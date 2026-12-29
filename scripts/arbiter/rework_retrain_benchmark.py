#!/usr/bin/env python3
"""Reconcile the first retrain's frozen holdout prompts with their verified labels."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.arbiter import rework_retrain as retrain
from scripts.arbiter import rework_retrain_evaluate as evaluate
from scripts.arbiter import rework_retrain_score as score
from src.arbiter import outcome_remote as remote
from src.arbiter import outcome_scale as scale


def legacy_sample(snapshot: Path) -> pd.DataFrame:
    """Recover the original benchmark ordering used by the frozen legacy bundle."""
    pinned = retrain.read_json(snapshot / "inputs-private.json")
    anchor_id = None
    if "windows" in pinned:
        anchor_id = pinned["windows"][0]["snapshot_id"]
        anchor = (snapshot / "corpus" / anchor_id).resolve().parent
        pinned = retrain.read_json(anchor / "inputs-private.json")
    imported = {
        item["repo"]
        for item in pinned["plan"]["repos"]
        if item["role"] == "held_out" and item["imported"]
    }
    held = pd.read_parquet(snapshot / f"{retrain.EVAL_VIEW}.parquet")
    if anchor_id is not None:
        held = held[held["corpus_window"] == anchor_id]
    sample = scale.sample(held[held["repo"].isin(imported)], scale.EVAL_NEGATIVES)
    order = [
        scale._hash("row", repo, int(number))
        for repo, number in zip(sample["repo"], sample["pr_number"], strict=True)
    ]
    return sample.assign(order=order).sort_values("order").drop(columns="order")


def benchmark(snapshot: Path, bundle: remote.Bundle) -> tuple[pd.DataFrame, dict[str, int]]:
    """Join both cohorts to bundle tokens and verify matching labels and sample weights."""
    retrain.snapshot(snapshot, verify_files=True)
    new = pd.read_parquet(bundle.folder / "new-heldout-private.parquet").assign(cohort="new")
    indices = bundle.part(bundle.manifest["runs"][0], "score")
    if any(
        not np.array_equal(bundle.part(run, "score"), indices) for run in bundle.manifest["runs"]
    ):
        raise ValueError("Training seeds have different held-out rows")
    legacy = legacy_sample(snapshot).assign(cohort="legacy")
    legacy_end = len(indices) - len(new)
    if legacy_end != len(legacy):
        raise ValueError("Frozen legacy benchmark count differs from the training bundle")
    legacy["id"] = bundle.ids[indices[:legacy_end]]
    combined = pd.concat([legacy, new], ignore_index=True)
    if (
        not np.array_equal(combined["id"], bundle.ids[indices])
        or not np.array_equal(combined["label"], bundle.labels[indices])
        or not np.allclose(combined["weight"], bundle.weights[indices], rtol=1e-6, atol=0)
    ):
        raise ValueError("Frozen benchmark IDs, labels or weights differ from the training bundle")
    columns = ["id", "repo", "pr_number", "cohort", "label", "weight"]
    return combined[columns], dict(zip(combined["id"], indices, strict=True))


def prepare(snapshot: Path, bundle: remote.Bundle, out: Path) -> dict:
    """Pin the private benchmark and report the model-independent scoring estimate."""
    rows, positions = benchmark(snapshot, bundle)
    with tempfile.TemporaryDirectory(dir=out.parent) as temporary:
        staged = Path(temporary) / "benchmark.parquet"
        rows.to_parquet(staged, index=False)
        staged.chmod(0o600)
        try:
            out.hardlink_to(staged)
        except FileExistsError:
            pd.testing.assert_frame_equal(pd.read_parquet(out), rows)
    dataset_digest = evaluate.digest(out)
    evaluate.load_benchmark(out, dataset_digest, snapshot)
    tokens = sum(len(bundle.prompt(i).tokens) for i in positions.values())
    return {
        "rows": len(positions),
        "benchmark_sha256": dataset_digest,
        "prompts_sha256": score.prompts_digest(bundle, positions),
        "estimated_usd_per_paid_sampler": (tokens * score.PREFILL + len(positions) * score.OUTPUT)
        / score.NANO_USD,
    }


def main() -> None:
    """Prepare the private scoring inputs without accessing Tinker."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "bundle", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    print(json.dumps(prepare(args.snapshot.resolve(), remote.Bundle(args.bundle), args.out)))  # noqa: T201


if __name__ == "__main__":
    main()
