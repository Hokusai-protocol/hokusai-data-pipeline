#!/usr/bin/env python3
# ruff: noqa: T201, C901 - a CLI prints its result; main reads best as one sequence
"""Evaluate Rework Risk arm 5 on development repos (HOK-3028).

Usage:
  export HOKUSAI_SCAN_CMD="node /path/to/hokusai-scan.mjs"
  python scripts/arbiter/eval_arm5_dev.py \
    --public-out docs/arbiter/hok-3028-arm-5-dev-results.json

Development repos only. Folds follow pre-registration §4: each development repo
is held out in turn, and inside the fold the arms are fitted on the other
repos' rows whose 30-day label window closed by ``--eval-from``, then scored on
the held-out repo's rows merged from that day to ``--eval-until``. That is the
gate's own training rule with one repo standing in for the slice.

Arms 1-2 and arm 5 run through their gate adapters, so what is measured here is
the frozen code. Metrics are the gate's (``src.arbiter.gate``,
``src.arbiter.baselines``). Dependency-bot PRs are left out, as in the gate.

Output holds pooled numbers and per-repo distributions, never repo names.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.arbiter import baselines as bl  # noqa: E402
from src.arbiter import gate  # noqa: E402
from src.arbiter import jev_questions as jq  # noqa: E402
from src.arbiter import rework_risk_arm as rr  # noqa: E402
from src.arbiter import rework_text as rt  # noqa: E402
from src.arbiter.feature_audit import print_manifest  # noqa: E402
from src.arbiter.gate_arms import BaselineArms  # noqa: E402
from src.arbiter.jev_arm import is_current  # noqa: E402
from src.arbiter.rework_dataset import (  # noqa: E402
    DEFAULT_PROVENANCE_WEIGHTS,
    _repo_dirs,
    audit_feature_columns,
    load_dataset,
    load_repo_rows,
    read_slice,
)

CORPUS = "~/hokusai-data/arbiter-corpus"
SLICE = "~/.hokusai-private/hok-3028-slice.json"
JEV_DATASET = "~/hokusai-data/arbiter-datasets/rr-time-2026-02-01-h30-cr020"
JEV_SEED = 20261114  # scripts/arbiter/run_jev_arm.py
ARM2 = "jit_gbm"
ARM5 = rr.VARIANT
TEXT_ONLY = "rework_risk.text_only"
ARM4 = "jev_steelman"


def development_rows(corpus: Path, slice_file: Path, cache: Path | None) -> pd.DataFrame:
    """Return every development row, joined as the gate runner joins its rows."""
    if cache is not None and cache.exists():
        return pd.read_parquet(cache)
    sealed, _ = read_slice(slice_file)
    repos = sorted(r for r in _repo_dirs(corpus) if r not in sealed)
    columns, _ = audit_feature_columns(None)
    content = [e["name"] for e in print_manifest()["entries"] if e["kind"] == "content_sha256"]
    rows = load_repo_rows(
        repos,
        features_root=corpus,
        labels_root=corpus,
        target_definition=gate.GATE_TARGET_DEFINITION,
        horizon_days=gate.PRIMARY_HORIZON,
        columns=(*columns, *content, gate.DEPENDENCY_BOT_COLUMN),
        weights=dict(DEFAULT_PROVENANCE_WEIGHTS),
    ).rows
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        rows.to_parquet(cache, index=False)
        cache.chmod(0o600)
    return rows


def jev_scores(
    rows: pd.DataFrame, cache: Path, dataset: Path, slice_file: Path, n: int
) -> np.ndarray:
    """Return arm 4's steelman composite for the rows of its random development sample, else NaN."""
    composite: dict[tuple[str, int], float] = {}
    with open(cache) as f:
        for line in f:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if is_current(record) and "answers" in record:
                key = (record["repo"], int(record["pr_number"]))
                composite[key] = jq.composite(record["answers"])
    sampled = load_dataset(dataset, slice_file=slice_file).rows
    sampled = sampled[sampled["feature.author.is_bot"] != True]  # noqa: E712 - None means unknown
    sampled = sampled.sample(frac=1.0, random_state=JEV_SEED).head(n)
    in_sample = set(zip(sampled["repo"], sampled["pr_number"].astype(int), strict=True))
    out = np.full(len(rows), np.nan)
    code = [jq.code_risk(r) for r in rows[list(jq.CODE_TERMS)].to_dict("records")]
    for i, key in enumerate(zip(rows["repo"], rows["pr_number"].astype(int), strict=True)):
        if key in in_sample and key in composite:
            out[i] = (1 - jq.CODE_WEIGHT) * composite[key] + jq.CODE_WEIGHT * code[i]
    return out


def _dist(values: list[float | None]) -> dict[str, Any]:
    kept = [v for v in values if v is not None]
    q = np.percentile(kept, [0, 25, 50, 75, 100])
    return {"repos": len(kept), **dict(zip(("min", "p25", "median", "p75", "max"), map(float, q)))}


def compare(
    repo: np.ndarray,
    y: np.ndarray,
    variants: list[gate.VariantScores],
    *,
    resamples: int,
    seed: int,
    calibrated: tuple[str, ...],
) -> dict[str, Any]:
    """Macro and pooled metrics per variant, and arm 5 minus each other variant, paired."""
    if len(y) == 0 or y.sum() == 0:
        return {"rows": int(len(y)), "positives": 0}
    points = gate.point_metrics(repo, y, variants)
    reps = gate.paired_bootstrap(
        repo, y, variants, resamples=resamples, seed=seed, calibrated=calibrated
    )
    arms: dict[str, Any] = {}
    for v in variants:
        m = points[v.variant]
        arms[v.variant] = {
            "macro_top_decile_capture": m["macro"]["top_decile_capture"],
            "macro_average_precision": m["macro"]["average_precision"],
            "pooled_top_decile_capture": m["pooled"]["top_decile_capture"],
            "pooled_auc": bl.auc(y, v.score),
            "per_repo_top_decile_capture": _dist(
                list(m["per_repo"]["top_decile_capture"].values())
            ),
        }
        if v.probability is not None:
            arms[v.variant].update(
                macro_brier=m["macro"]["brier"],
                macro_ece=m["macro"]["ece"],
                per_repo_brier=_dist(list(m["per_repo"]["brier"].values())),
                per_repo_ece=_dist(list(m["per_repo"]["ece"].values())),
            )
    paired: dict[str, Any] = {}
    mine = points[ARM5]["per_repo"]["top_decile_capture"]
    for v in variants:
        if v.variant == ARM5:
            continue
        theirs = points[v.variant]["per_repo"]["top_decile_capture"]
        both = [r for r in mine if mine[r] is not None and theirs[r] is not None]
        entry: dict[str, Any] = {
            "difference": points[ARM5]["macro"]["top_decile_capture"]
            - points[v.variant]["macro"]["top_decile_capture"],
            "ci95": gate._ci(reps.capture[ARM5] - reps.capture[v.variant]),
            "repos_arm5_higher": sum(mine[r] > theirs[r] for r in both),
            "repos": len(both),
            "per_repo_difference": _dist([mine[r] - theirs[r] for r in both]),
        }
        if v.variant in calibrated:
            entry["brier_difference_ci95"] = gate._ci(reps.brier[ARM5] - reps.brier[v.variant])
            entry["ece_difference_ci95"] = gate._ci(reps.ece[ARM5] - reps.ece[v.variant])
        paired[f"arm5_minus_{v.variant}"] = entry
    return {
        "rows": int(len(y)),
        "positives": int(y.sum()),
        "repos": len(set(repo)),
        "arms": arms,
        "paired": paired,
    }


def _round(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, dict):
        return {k: _round(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_round(v) for v in value]
    return value


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--corpus-root", default=CORPUS)
    p.add_argument("--slice", default=SLICE, help="sealed slice file (read, never echoed)")
    p.add_argument("--eval-from", default="2026-02-01")
    p.add_argument("--eval-until", default="2026-08-01")
    p.add_argument("--rows-cache", type=Path, help="private parquet of the joined rows")
    p.add_argument("--jev-cache", type=Path, help="arm 4's private development answers")
    p.add_argument("--jev-dataset", default=JEV_DATASET)
    p.add_argument("--jev-n", type=int, default=40_000)
    p.add_argument("--resamples", type=int, default=2000)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--public-out", type=Path)
    args = p.parse_args(argv)

    corpus = Path(args.corpus_root).expanduser()
    slice_file = Path(args.slice).expanduser()
    rows = development_rows(corpus, slice_file, args.rows_cache).reset_index(drop=True)
    manifest = print_manifest()["entries"]
    columns = tuple(c for c in rows.columns if c.startswith("feature.") and ".content." not in c)
    content = tuple(c for c in rows.columns if c.startswith("feature.content."))
    context = gate.ArmContext(
        feature_columns=columns,
        categories={
            e["name"]: e["categories"]
            for e in manifest
            if e["kind"] == "category" and "categories" in e
        },
        content_columns=content,
        content_root=corpus,
        seed=args.seed,
    )
    start = pd.Timestamp(args.eval_from, tz="UTC")
    end = pd.Timestamp(args.eval_until, tz="UTC")
    trainable = (rows["as_of"] + pd.Timedelta(days=gate.PRIMARY_HORIZON) <= start).to_numpy()
    in_eval = ((rows["as_of"] >= start) & (rows["as_of"] < end)).to_numpy()
    repo = rows["repo"].to_numpy()
    y = rows["label"].to_numpy(dtype=float)
    jev = None
    if args.jev_cache:
        jev = jev_scores(
            rows,
            args.jev_cache.expanduser(),
            Path(args.jev_dataset).expanduser(),
            slice_file,
            args.jev_n,
        )

    names = [*BaselineArms._ROLES, ARM5, TEXT_ONLY]
    score = {name: np.full(len(rows), np.nan) for name in names}
    probability = {name: np.full(len(rows), np.nan) for name in (ARM2, "jit_lr", ARM5, ARM4)}
    score[ARM4] = np.full(len(rows), np.nan) if jev is None else jev
    calibrators = []
    for held_out in sorted(set(repo)):
        train_ix = np.flatnonzero(trainable & (repo != held_out))
        eval_ix = np.flatnonzero(in_eval & (repo == held_out))
        train = gate.arm_frame(rows.iloc[train_ix], columns, content)
        train["label"] = rows["label"].to_numpy()[train_ix]
        train["sample_weight"] = rows["sample_weight"].to_numpy()[train_ix]
        evaluation = gate.arm_frame(rows.iloc[eval_ix], columns, content)

        baselines = BaselineArms()
        for name, frame in baselines.score(
            baselines.fit(train, context), evaluation, context
        ).items():
            score[name][eval_ix] = frame["score"].to_numpy()
            if name in probability:
                probability[name][eval_ix] = frame["probability"].to_numpy()

        arm = rr.ReworkRiskArm()
        fitted = arm.fit(train, context)
        frame = arm.score(fitted, evaluation, context)[ARM5]
        score[ARM5][eval_ix] = frame["score"].to_numpy()
        probability[ARM5][eval_ix] = frame["probability"].to_numpy()
        score[TEXT_ONLY][eval_ix] = fitted.text.logit(*arm._text(evaluation, context))
        calibrators.append(
            [float(fitted.calibrator.coef_[0][0]), float(fitted.calibrator.intercept_[0])]
        )

        if jev is not None:
            # Arm 4's steelman rule: isotonic calibration fitted on the training rows only.
            fit_ix = train_ix[~np.isnan(jev[train_ix])]
            scored = eval_ix[~np.isnan(jev[eval_ix])]
            isotonic = IsotonicRegression(y_min=0, y_max=1, out_of_bounds="clip")
            isotonic.fit(jev[fit_ix], y[fit_ix])
            probability[ARM4][scored] = isotonic.predict(jev[scored])
        print(f"fold {len(calibrators)} done", file=sys.stderr, flush=True)

    primary = ~rows[gate.DEPENDENCY_BOT_COLUMN].fillna(False).astype(bool).to_numpy()

    def variants(mask: np.ndarray, which: list[str]) -> list[gate.VariantScores]:
        return [
            gate.VariantScores(
                name,
                "arm5" if name == ARM5 else "other",
                "dev",
                "dev",
                score[name][mask],
                probability[name][mask] if name in probability else None,
            )
            for name in which
        ]

    def run(mask: np.ndarray, which: list[str], calibrated: tuple[str, ...]) -> dict[str, Any]:
        return compare(
            repo[mask],
            y[mask],
            variants(mask, which),
            resamples=args.resamples,
            seed=args.seed,
            calibrated=calibrated,
        )

    keep = in_eval & primary
    result: dict[str, Any] = {
        "issue": "HOK-3028",
        "arm_id": rr.ARM_ID,
        "arm_version": rr.ARM_VERSION,
        "frozen_sha256": rr.frozen_sha256(),
        "text": rt.frozen_identity(),
        "target": {
            "definition_version": gate.GATE_TARGET_DEFINITION,
            "horizon_days": gate.PRIMARY_HORIZON,
        },
        "folds": {
            "rule": "leave one development repo out; train on the others' rows with "
            "as_of + horizon <= eval_from; evaluate the held-out repo in [eval_from, eval_until)",
            "eval_from": args.eval_from,
            "eval_until": args.eval_until,
            "development_repos": len(set(repo)),
        },
        "chance_top_decile_capture": bl.TOP_FRACTION,
        "bootstrap": {"resamples": args.resamples, "seed": args.seed},
        "calibrator": {
            "order": ["slope", "intercept"],
            "median_over_folds": np.median(np.array(calibrators), axis=0).tolist(),
            "min_slope_over_folds": float(np.min(np.array(calibrators)[:, 0])),
        },
        "all": run(keep, names, (ARM2, "jit_lr", ARM5)),
        "by_encoder_training_cutoff": {
            "pretrained_encoder": None,
            "note": "The frozen arm has no pretrained part: its text input is a fixed hash of "
            "word counts, so no merge can be inside a training cutoff and there is nothing to "
            "split. The encoder that was tried and dropped is recorded in hok-3028-arm-5.md.",
        },
    }
    if jev is not None:
        overlap = keep & ~np.isnan(score[ARM4])
        result["arm4_sample"] = {
            "note": "rows of arm 4's random development sample that fall in the evaluation period",
            **run(overlap, [ARM4, ARM2, ARM5], (ARM4, ARM2, ARM5)),
        }
    result = _round(result)
    if args.public_out:
        args.public_out.parent.mkdir(parents=True, exist_ok=True)
        args.public_out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
