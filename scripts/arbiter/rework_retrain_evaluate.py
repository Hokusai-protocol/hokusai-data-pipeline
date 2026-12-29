#!/usr/bin/env python3
"""Write the paired holdout evaluation receipt for a Rework Risk retrain."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.arbiter import rework_retrain
from src.arbiter import outcome_eval, outcome_scale
from src.arbiter.baselines import TOP_FRACTION

MODELS = ("incumbent", "candidate")
COHORTS = ("legacy", "new")


def digest(path: Path) -> str:
    """Return the digest of an immutable evaluation input."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_benchmark(
    path: Path, expected_digest: str, snapshot: Path, window: dict | None = None
) -> pd.DataFrame:
    """Validate the paired evaluation rows before loading model scores."""
    if digest(path) != expected_digest:
        raise ValueError("Benchmark digest differs from the pinned plan")
    keys = ["repo", "pr_number"]
    columns = ["id", *keys, "cohort", "label", "weight"]
    rows = pd.read_parquet(path, columns=columns).sort_values("id").set_index("id")
    if (
        rows.empty
        or not rows.index.is_unique
        or rows.duplicated(keys).any()
        or any(not isinstance(key, str) or not key for key in rows.index)
        or rows["repo"].isna().any()
        or not rows["cohort"].isin(COHORTS).all()
        or not rows["label"].isin((0, 1)).all()
        or not np.isfinite(rows["weight"]).all()
        or (rows["weight"] <= 0).any()
    ):
        raise ValueError("Invalid benchmark row identity, label, cohort, or sampling weight")
    if rows.groupby("repo")["cohort"].nunique().gt(1).any():
        raise ValueError("A held-out repository appears in more than one cohort")
    fields = [*keys, "label"]
    if window is not None:
        fields.append("as_of")
    verified = pd.read_parquet(snapshot / f"{rework_retrain.EVAL_VIEW}.parquet", columns=fields)
    if window is not None:
        verified = verified[
            (verified["as_of"] >= window["merged_from"])
            & (verified["as_of"] < window["merged_until"])
        ].drop(columns="as_of")
    matched = rows.merge(verified, on=[*keys, "label"], how="inner", validate="one_to_one")
    if len(matched) != len(rows):
        raise ValueError("Benchmark rows or labels differ from the verified holdout")
    return rows


def load_scores(folder: Path, plan: dict, role: str, ids: pd.Index) -> tuple[pd.Series, dict]:
    """Verify same-session, same-tier scoring for the exact pinned model and benchmark."""
    receipt_path = folder / "receipt.json"
    scores_path = folder / "scores.jsonl"
    receipt = rework_retrain.read_json(receipt_path)
    if (
        receipt["model"] != plan["models"][role]
        or receipt["benchmark_sha256"] != plan["benchmark_sha256"]
        or receipt["scoring_tier"] != plan["scoring_tier"]
        or receipt["scoring_session"] != plan["scoring_session"]
        or receipt["scores_sha256"] != digest(scores_path)
    ):
        raise ValueError(f"{role} score receipt differs from the pinned comparison")
    answers = {}
    with scores_path.open() as stream:
        for line in stream:
            row = json.loads(line)
            key = row["id"]
            if key in answers:
                raise ValueError(f"{role} scores contain a duplicate row")
            answers[key] = row["answer"]
    if set(answers) != set(ids):
        raise ValueError(f"{role} score IDs do not match the benchmark")
    scores = pd.Series(answers, dtype=float).reindex(ids)
    unscored = int((~np.isfinite(scores)).sum())
    if unscored:
        raise ValueError(f"{role} has {unscored} missing or non-finite scores")
    return scores, {"receipt_sha256": digest(receipt_path), **receipt}


def compare(rows: pd.DataFrame, resamples: int) -> dict:
    """Compute the frozen weighted metrics and a paired two-stage bootstrap."""
    eligible = outcome_scale.counted_repos(rows.assign(role=outcome_scale.EVAL))
    counted = rows[rows["repo"].isin(eligible)]
    result = {
        "rows": len(rows),
        "repos": int(rows["repo"].nunique()),
        "positives": int(rows["label"].sum()),
        "repos_counted_for_capture": len(eligible),
    }
    if not eligible:
        return result
    groups = outcome_eval.repo_scores(counted, MODELS)
    estimates = outcome_eval.captures(groups, MODELS, resamples=resamples)
    delta = {"candidate": 1.0, "incumbent": -1.0}
    models = {}
    prevalence = np.array([np.average(repo.y, weights=repo.w) for repo in groups])
    for name in MODELS:
        capture = estimates.per_repo[name]
        probability = np.exp(-np.logaddexp(0, -rows[name].to_numpy()))
        models[name] = {
            "top_decile_capture": float(capture.mean()),
            "precision_at_top_decile": float(np.mean(capture * prevalence / TOP_FRACTION)),
            "brier": float(np.average((probability - rows["label"]) ** 2, weights=rows["weight"])),
            "no_score_rate": 0.0,
        }
    return {
        **result,
        "models": models,
        "capture_gain_pp": 100 * estimates.point(delta),
        "capture_gain_ci95_pp": [100 * n for n in estimates.interval(delta)],
    }


def load_plan(path: Path, snapshot_id: str, receipt_hash: str) -> dict:
    """Require the frozen benchmark, scoring context, and pinned models."""
    plan = rework_retrain.read_json(path)
    if plan["snapshot_id"] != snapshot_id or plan["training_receipt_sha256"] != receipt_hash:
        raise ValueError("Training snapshot differs from the pinned evaluation plan")
    models = {role: plan["models"][role] for role in MODELS}
    for model in models.values():
        if not model["version"] or not re.fullmatch(r"[0-9a-f]{64}", model["artifact_sha256"]):
            raise ValueError("Evaluation requires pinned model versions and artifact digests")
    if models["incumbent"]["artifact_sha256"] == models["candidate"]["artifact_sha256"]:
        raise ValueError("Evaluation requires distinct model artifacts")
    if not all(plan[name] for name in ("benchmark_id", "scoring_tier", "scoring_session")):
        raise ValueError(
            "Evaluation requires a pinned benchmark, serving tier, and scoring session"
        )
    return plan


def benchmark_source(snapshot: Path, forward: Path | None, plan: dict) -> tuple[Path, dict]:
    """Optionally verify a separately pinned forward holdout, isolated by repository."""
    if forward is None:
        if "forward_snapshot" in plan:
            raise ValueError("The pinned forward benchmark snapshot was not supplied")
        return snapshot, {"kind": "holdout"}
    forward = forward.resolve()
    snapshot_id, _ = rework_retrain.snapshot(forward, verify_files=True)
    pinned = plan.get("forward_snapshot", {})
    if pinned != {"id": snapshot_id, "receipt_sha256": rework_retrain.receipt_digest(forward)}:
        raise ValueError("Forward benchmark snapshot differs from the pinned plan")
    source = rework_retrain.read_json(forward / "inputs-private.json")["plan"]
    completed = [datetime.fromisoformat(plan["training_completed_at"][role]) for role in MODELS]
    if any(value.utcoffset() is None for value in completed):
        raise ValueError("Training completion times must include a timezone")
    after = max(value.astimezone(timezone.utc) for value in completed)
    begins = datetime.fromisoformat(source["window"]["merged_from"]).replace(tzinfo=timezone.utc)
    if begins <= after:
        raise ValueError("Forward benchmark must start after both models completed training")
    train = pd.read_parquet(snapshot / f"{rework_retrain.TRAIN_VIEW}.parquet", columns=["repo"])
    held = pd.read_parquet(forward / f"{rework_retrain.EVAL_VIEW}.parquet", columns=["repo"])
    if set(train["repo"].str.casefold()) & set(held["repo"].str.casefold()):
        raise ValueError("Forward benchmark overlaps the candidate's training repositories")
    return forward, {**pinned, "kind": "forward_holdout", "window": source["window"]}


def evaluate(
    snapshot: Path,
    plan_path: Path,
    benchmark: Path,
    score_dirs: Mapping[str, Path],
    *,
    resamples: int = outcome_eval.RESAMPLES,
    forward: Path | None = None,
) -> dict:
    """Build a metadata-only record. Promotion still requires a forward evaluation."""
    snapshot = snapshot.resolve()
    snapshot_id, training_repos = rework_retrain.snapshot(snapshot, verify_files=True)
    receipt_hash = rework_retrain.receipt_digest(snapshot)
    plan = load_plan(plan_path, snapshot_id, receipt_hash)
    if resamples <= 0:
        raise ValueError("Evaluation requires positive bootstrap draws")
    source, source_info = benchmark_source(snapshot, forward, plan)
    rows = load_benchmark(benchmark, plan["benchmark_sha256"], source, source_info.get("window"))
    score_receipts = {}
    for role in MODELS:
        rows[role], score_receipts[role] = load_scores(score_dirs[role], plan, role, rows.index)
    scores_finished = [datetime.fromisoformat(r["completed_at"]) for r in score_receipts.values()]
    if any(value.utcoffset() is None for value in scores_finished):
        raise ValueError("Score completion times must include a timezone")
    completed = max(scores_finished).astimezone(timezone.utc)
    if completed > datetime.now(timezone.utc):
        raise ValueError("A score receipt is dated in the future")
    overall = compare(rows, resamples)
    if "capture_gain_pp" not in overall:
        raise ValueError("No repository has enough held-out positives to compare capture")
    costs = [plan["training_cost_usd"], *(r["cost_usd"] for r in score_receipts.values())]
    if any(not math.isfinite(cost) or cost < 0 for cost in costs):
        raise ValueError("Invalid training or scoring cost")
    cohorts = {name: compare(rows[rows["cohort"] == name], resamples) for name in COHORTS}
    return {
        "schema": rework_retrain.RESULT_SCHEMA,
        "snapshot_id": snapshot_id,
        "training_receipt_sha256": receipt_hash,
        "training": {
            "eligible_repos": training_repos,
            "eligible_reworked_prs": rework_retrain.read_json(
                snapshot / "training-verification.json"
            )["outputs"][rework_retrain.TRAIN_VIEW]["positive"],
        },
        "completed": completed.date().isoformat(),
        "plan_sha256": digest(plan_path),
        "benchmark_id": plan["benchmark_id"],
        "benchmark_sha256": plan["benchmark_sha256"],
        "benchmark_source": source_info,
        "scoring_tier": plan["scoring_tier"],
        "scoring_session": plan["scoring_session"],
        "models": {
            role: {key: plan["models"][role][key] for key in ("version", "artifact_sha256")}
            for role in MODELS
        },
        "score_receipts": {role: r["receipt_sha256"] for role, r in score_receipts.items()},
        "cost_usd": {"training": costs[0], "scoring": sum(costs[1:])},
        "bootstrap_resamples": resamples,
        "capture_gain_pp": overall["capture_gain_pp"],
        "holdout": overall,
        "cohorts": cohorts,
    }


def publish(path: Path, result: dict) -> None:
    """Publish the record atomically and make identical retries harmless."""
    payload = (json.dumps(result, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
        staged = Path(temporary) / path.name
        staged.write_bytes(payload)
        staged.chmod(0o600)
        try:
            path.hardlink_to(staged)
        except FileExistsError:
            if path.read_bytes() != payload:
                raise ValueError("Existing evaluation record differs") from None


def main() -> None:
    """Evaluate already-produced scores without making network calls."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "plan", "benchmark", "incumbent", "candidate", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--forward", type=Path)
    args = parser.parse_args()
    folders = {"incumbent": args.incumbent, "candidate": args.candidate}
    publish(
        args.out, evaluate(args.snapshot, args.plan, args.benchmark, folders, forward=args.forward)
    )


if __name__ == "__main__":
    main()
