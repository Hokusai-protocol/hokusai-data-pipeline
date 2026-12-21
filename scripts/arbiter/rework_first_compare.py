#!/usr/bin/env python3
"""Select a trained candidate and execute its authorized serving-tier comparison."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.arbiter import rework_expand_bundle as expand
from scripts.arbiter import rework_retrain as retrain
from scripts.arbiter import rework_retrain_benchmark as benchmarks
from scripts.arbiter import rework_retrain_evaluate as evaluate
from scripts.arbiter import rework_retrain_score as scoring
from src.arbiter import outcome_model
from src.arbiter import outcome_remote as remote
from src.arbiter import outcome_scale as scale


def completed_seeds(bundle: remote.Bundle) -> dict[int, dict]:
    """Read only complete training runs with kept weights."""
    found = {}
    for model in bundle.manifest["runs"]:
        events = remote.read_jsonl(bundle.folder / "results" / f"log-{model['name']}.jsonl")
        if not any(event.get("done") for event in events):
            return {}
        kept = [event["kept"] for event in events if "kept" in event]
        if len(kept) != 1:
            raise ValueError("A completed candidate is missing its unique kept weights receipt")
        found[model["seed"]] = {"name": model["name"], **kept[0]}
    return found


def training_end(snapshot: Path) -> str:
    """Return the latest date that was eligible to enter the frozen training bundle."""
    plan = retrain.read_json(snapshot / "inputs-private.json")
    if "windows" not in plan:
        return plan["plan"]["window"]["merged_until"]
    last = plan["windows"][-1]["snapshot_id"]
    shard = (snapshot / "corpus" / last).resolve().parent
    return retrain.read_json(shard / "inputs-private.json")["plan"]["window"]["merged_until"]


def validation_window(latest: Path, after: str) -> Path | None:
    """Find the first verified mature window whose PRs were outside training."""
    if not latest.exists():
        return None
    verified = latest.resolve()
    merged = retrain.read_json(verified / "inputs-private.json")
    for item in merged["windows"]:
        shard = (verified / "corpus" / item["snapshot_id"]).resolve().parent
        plan = retrain.read_json(shard / "inputs-private.json")["plan"]
        if plan["window"]["merged_from"] >= after:
            retrain.snapshot(shard, verify_files=True)
            if retrain.receipt_digest(shard) != item["receipt_sha256"]:
                raise ValueError("Selection shard differs from the monthly release")
            return shard
    return None


def selection_rows(snapshot: Path, selection: Path) -> pd.DataFrame:
    """Use mature later PRs only from the pinned training repositories."""
    columns = ["repo", "pr_number", "merge_sha", "as_of", "label", "sample_weight"]
    train = pd.read_parquet(snapshot / f"{retrain.TRAIN_VIEW}.parquet", columns=columns)
    late = pd.read_parquet(selection / f"{retrain.TRAIN_VIEW}.parquet", columns=columns)
    window = retrain.read_json(selection / "inputs-private.json")["plan"]["window"]
    start = max(training_end(snapshot), window["merged_from"])
    late = late[(late["as_of"] >= start) & (late["as_of"] < window["merged_until"])]
    eligible = scale.without(late[late["repo"].isin(train["repo"])], train)
    if eligible.empty or not eligible["label"].any():
        raise ValueError("No usable disjoint selection set from the training repositories")
    return scale.sample(eligible, scale.TRAIN_NEGATIVES)


def seed_loss(
    file: Path, backend: remote.TinkerBackend, sampler: str, prompts: list, rows: pd.DataFrame
) -> float:
    """Resume this seed's free scores and compute weighted loss on the common set."""
    cached = {item["index"]: item["answer"] for item in remote.read_jsonl(file)}
    pending = [i for i in range(len(prompts)) if i not in cached]
    for start in range(0, len(pending), remote.BATCH):
        indices = pending[start : start + remote.BATCH]
        answers = backend.logits([prompts[i] for i in indices], sampler)
        if any(not math.isfinite(a) for a in answers):
            raise ValueError("A free validation sampler returned an invalid score")
        records = [{"index": i, "answer": a} for i, a in zip(indices, answers, strict=True)]
        remote.append_jsonl(file, records)
        cached.update({r["index"]: r["answer"] for r in records})
    return remote.validation_loss(
        np.array([cached[i] for i in range(len(prompts))]),
        rows["label"].to_numpy(),
        rows["weight"].to_numpy(),
    )


def select(bundle: remote.Bundle, snapshot: Path, selection: Path, seeds: dict, out: Path) -> dict:
    """Select a candidate before opening any paid held-out comparisons."""
    selected = out / "selection.json"
    if selected.exists():
        return retrain.read_json(selected)
    evaluate.publish(
        out / "selection-inputs.json",
        {
            "training_snapshot": snapshot.name,
            "selection_snapshot": str(selection),
            "selection_receipt_sha256": retrain.receipt_digest(selection),
            "seeds": {str(seed): value["files"] for seed, value in seeds.items()},
        },
    )
    rows = selection_rows(snapshot, selection)
    cache = out / "selection-states.jsonl"
    if outcome_model.build_states(rows, selection / "corpus", cache, workers=2):
        raise ValueError("Some frozen selection examples could not reconstruct merge-time state")
    tokens = expand.render(cache, rows, bundle)
    prompts = [remote.Prompt(row, bundle.manifest["yes"], bundle.manifest["no"]) for row in tokens]
    backend = remote.TinkerBackend()
    try:
        losses = {
            str(seed): seed_loss(
                out / f"selection-s{seed}.jsonl", backend, r["sampler"], prompts, rows
            )
            for seed, r in seeds.items()
        }
    finally:
        with contextlib.suppress(Exception):
            backend.close()
    winner = min(seeds, key=lambda seed: (losses[str(seed)], seed))
    result = {"seed": winner, "rows": len(rows), "weighted_validation_loss": losses}
    evaluate.publish(selected, result)
    return result


def paid_candidate(bundle: remote.Bundle, seed: dict, snapshot_id: str, out: Path) -> Path:
    """Upload checksum-verified selected weights and preserve the upload across retries."""
    import tinker

    manifest = out / "candidate.json"
    if manifest.exists():
        return manifest
    weights = bundle.folder / "results" / "weights" / seed["name"]
    remote.check_weights(weights, seed["files"])
    checkpoint = out / "paid-checkpoint.json"
    with tinker.ServiceClient(user_metadata={"issue": "HOK-3724"}, max_retries=0) as service:
        if not checkpoint.exists():
            rest = service.create_rest_client()
            config = tinker.types.LoraConfig(rank=remote.LORA_RANK)
            upload = rest.external_weights_upload_start(scoring.PAID_MODEL, config).result()
            for name, target in upload.urls.items():
                if name not in seed["files"]:
                    raise ValueError("Paid upload requested an unverified weights file")
                target.upload(str(weights / name))
            done = rest.external_weights_upload_finish(upload.upload_id).result()
            evaluate.publish(checkpoint, {"path": getattr(done, "tinker_path", None) or done.path})
        client = service.create_training_client_from_state(retrain.read_json(checkpoint)["path"])
        client = client.result() if hasattr(client, "result") else client
        sampler = client.save_weights_for_sampler(
            name=f"rework-risk-{snapshot_id}-candidate"
        ).result()
        evaluate.publish(
            manifest,
            {
                "model_version": f"rework-risk/{snapshot_id}/{seed['name']}",
                "base_model": scoring.PAID_MODEL,
                "samplers": [sampler.path],
                "weight_files": seed["files"],
            },
        )
    return manifest


def compare(args: argparse.Namespace) -> str:
    """Wait for independent dependencies, then execute one authorized comparison."""
    out = args.run / "comparison"
    if (out / "result.json").exists():
        evaluate.publish(args.run / "result.json", retrain.read_json(out / "result.json"))
        return "comparison_completed"
    bundle = remote.Bundle(args.run / "bundle")
    seeds = completed_seeds(bundle)
    snapshot = args.snapshot.resolve()
    selection_input = out / "selection-data.json"
    if selection_input.exists():
        frozen_selection = retrain.read_json(selection_input)
        selection = Path(frozen_selection["selection_snapshot"])
        if retrain.receipt_digest(selection) != frozen_selection["selection_receipt_sha256"]:
            raise ValueError("The frozen selection snapshot changed")
    else:
        selection = validation_window(args.monthly, training_end(snapshot))
    if selection is None:
        return "waiting_for_mature_selection_snapshot" if seeds else "waiting_for_training"
    snapshot_id, _ = retrain.snapshot(snapshot, verify_files=True)
    out.mkdir(mode=0o700, exist_ok=True)
    evaluate.publish(
        selection_input,
        {
            "training_snapshot": snapshot_id,
            "selection_snapshot": str(selection),
            "selection_receipt_sha256": retrain.receipt_digest(selection),
        },
    )
    if not seeds:
        marker = out / "selection-prepared.json"
        if not marker.exists():
            rows = selection_rows(snapshot, selection)
            missing = outcome_model.build_states(
                rows, selection / "corpus", out / "selection-states.jsonl", workers=2
            )
            if missing:
                raise ValueError(
                    "Some frozen selection examples could not reconstruct merge-time state"
                )
            evaluate.publish(marker, {"rows": len(rows)})
        return "selection_prepared_waiting_for_training"
    benchmark = out / "benchmark.parquet"
    frozen = benchmarks.prepare(snapshot, bundle, benchmark)
    incumbent_samplers = retrain.read_json(args.incumbent)["samplers"]
    if (
        Decimal(str(frozen["estimated_usd_per_paid_sampler"])) * (1 + len(incumbent_samplers))
        > args.cap
    ):
        raise remote.SpendCapError("The full comparison does not fit the approved budget")
    import boto3

    secret = boto3.client("secretsmanager").get_secret_value(
        SecretId=os.environ["REWORK_TINKER_SECRET_ID"]
    )["SecretString"]
    os.environ["TINKER_API_KEY"] = secret
    selected = select(bundle, snapshot, selection, seeds, out)
    candidate = paid_candidate(bundle, seeds[selected["seed"]], snapshot_id, out)
    artifacts = {"incumbent": args.incumbent, "candidate": candidate}
    plan = out / "paid-plan.json"
    evaluate.publish(
        plan,
        {
            "snapshot_id": snapshot_id,
            "training_receipt_sha256": retrain.receipt_digest(snapshot),
            "benchmark_id": f"{snapshot_id}/retrain-holdout",
            "benchmark_sha256": frozen["benchmark_sha256"],
            "prompts_sha256": frozen["prompts_sha256"],
            "scoring_tier": scoring.PAID_TIER,
            "scoring_session": f"{snapshot_id}/paired-paid-comparison",
            "training_cost_usd": 0,
            "models": {
                role: {
                    "version": retrain.read_json(path)["model_version"],
                    "artifact_sha256": evaluate.digest(path),
                }
                for role, path in artifacts.items()
            },
        },
    )
    command = [
        sys.executable,
        "-m",
        "scripts.arbiter.rework_retrain_score",
        "--snapshot",
        str(snapshot),
        "--plan",
        str(plan),
        "--benchmark",
        str(benchmark),
        "--bundle",
        str(bundle.folder),
        "--incumbent",
        str(args.incumbent),
        "--candidate",
        str(candidate),
        "--out",
        str(out),
        "--cap",
        str(args.cap),
    ]
    subprocess.run(command, check=True)  # noqa: S603 - pinned local comparison command
    evaluate.publish(args.run / "result.json", retrain.read_json(out / "result.json"))
    return "comparison_completed"


def main() -> None:
    """Advance the first comparison once, without promoting a candidate."""
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("run", "snapshot", "monthly"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--incumbent", type=Path)
    parser.add_argument("--cap", type=Decimal)
    parser.add_argument("--approval", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    if args.approval:
        if args.incumbent or args.cap is not None:
            parser.error("Choose an approval file or explicit comparison parameters")
        approval = retrain.read_json(args.approval)
        if approval["snapshot_id"] != args.snapshot.resolve().name:
            parser.error("Approval is for a different training snapshot")
        args.incumbent = Path(approval["incumbent_manifest"])
        if evaluate.digest(args.incumbent) != approval["incumbent_manifest_sha256"]:
            parser.error("Approval does not match the pinned incumbent manifest")
        args.cap = Decimal(str(approval["cap_usd"]))
    if args.incumbent is None or args.cap is None or not args.cap.is_finite() or args.cap <= 0:
        parser.error("The paid comparison requires a finite positive approval")
    with (args.run / "first-comparison.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(json.dumps({"status": compare(args)}), flush=True)  # noqa: T201 - aggregate status


if __name__ == "__main__":
    main()
