#!/usr/bin/env python3
# ruff: noqa: S603 - a fixed systemctl command reads a constant list of services
"""Export aggregate retraining health and completion signals to CloudWatch."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from scripts.arbiter import rework_retrain as retrain

WATCHED = (
    "rework-first-training.service",
    "rework-first-resume.service",
    "rework-first-comparison.service",
    "rework-snapshot-monthly.service",
    "rework-retrain.service",
)


def failed_units() -> list[str]:
    """Check systemd failure state without exporting logs or input data."""
    failed = []
    for unit in WATCHED:
        result = subprocess.run(
            ["/usr/bin/systemctl", "is-failed", "--quiet", unit],
            check=False,
            capture_output=True,
        )
        if result.returncode == 0:
            failed.append(unit)
    return failed


def completed_runs(root: Path) -> set[str]:
    """Recognize only finished holdout results written by the paired evaluator."""
    receipts = set()
    for pattern in ("*/result.json", "first-*/comparison/result.json"):
        for path in (root / "runs").glob(pattern):
            value = retrain.read_json(path)
            if (
                value.get("schema") == retrain.RESULT_SCHEMA
                and value.get("benchmark_source", {}).get("kind") == "holdout"
            ):
                receipts.add(value["snapshot_id"])
    return receipts


def main() -> None:
    """Publish alarm inputs and advance the completion watermark only on success."""
    import boto3

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    root = parser.parse_args().root
    state = root / "state.json"
    watermark = root / "notification-state.json"
    previous = set(retrain.read_json(watermark)["completed"]) if watermark.exists() else set()
    completed = completed_runs(root)
    failures = failed_units()
    paused = state.exists() and retrain.read_json(state)["consecutive_flat"] >= 2
    ready = bool(completed - previous)
    boto3.client("cloudwatch").put_metric_data(
        Namespace="Hokusai/ReworkScan",
        MetricData=[
            {"MetricName": "RetrainNeedsAttention", "Value": int(bool(failures) or paused)},
            {"MetricName": "RetrainComparisonReady", "Value": int(ready)},
        ],
    )
    retrain.write_state(watermark, {"completed": sorted(previous | completed)})
    print(json.dumps({"failed_units": failures, "paused": paused, "comparison_ready": ready}))  # noqa: T201


if __name__ == "__main__":
    main()
