#!/usr/bin/env python3
"""Record whether a retrained Rework Risk candidate is eligible for promotion."""

from __future__ import annotations

import argparse
import math
from pathlib import Path

from scripts.arbiter import rework_retrain as retrain
from scripts.arbiter import rework_retrain_evaluate as evaluation

CRITERIA = ("C1", "C2", "C3", "C4", "C5", "C6")


def read_comparison(path: Path, kind: str) -> dict:
    """Accept only versioned paired results for the requested benchmark type."""
    row = retrain.read_json(path)
    interval = row["holdout"]["capture_gain_ci95_pp"]
    if (
        row["schema"] != retrain.RESULT_SCHEMA
        or row["benchmark_source"]["kind"] != kind
        or len(interval) != 2
        or not -100 <= interval[0] <= interval[1] <= 100
        or not math.isfinite(row["capture_gain_pp"])
        or not -100 <= row["capture_gain_pp"] <= 100
    ):
        raise ValueError("Invalid paired result for the promotion decision")
    return row


def evidence(holdout: Path, forward: Path, calibration: Path) -> tuple[dict, str]:
    """Bind the candidate, forward comparison, and threshold to one immutable decision."""
    held = read_comparison(holdout, "holdout")
    later = read_comparison(forward, "forward_holdout")
    threshold = retrain.read_json(calibration)
    for key in ("snapshot_id", "training_receipt_sha256", "models", "scoring_tier"):
        if held[key] != later[key]:
            raise ValueError("Forward evidence refers to a different model comparison")
    if (
        held["benchmark_sha256"] == later["benchmark_sha256"]
        or threshold["model"] != held["models"]["candidate"]
        or threshold["snapshot_id"] != held["snapshot_id"]
        or threshold["scoring_tier"] != held["scoring_tier"]
        or threshold["fit_split"] != "training"
        or not 0 < threshold["probability"] < 1
    ):
        raise ValueError("Calibration or forward evidence differs from the pinned comparison")
    pinned = {
        "holdout": evaluation.digest(holdout),
        "forward": evaluation.digest(forward),
        "calibration": evaluation.digest(calibration),
    }
    if held["holdout"]["capture_gain_ci95_pp"][0] <= 0:
        verdict = "keep_incumbent_holdout"
    elif later["capture_gain_pp"] <= 0:
        verdict = "keep_incumbent_forward"
    elif not all(threshold["criteria"].get(rule) is True for rule in CRITERIA):
        verdict = "keep_incumbent_calibration"
    else:
        verdict = "eligible_for_owner_review"
    return {
        "schema": "rework-risk-promotion-decision/v1",
        "snapshot_id": held["snapshot_id"],
        "models": held["models"],
        "threshold": threshold["probability"],
        "evidence_sha256": pinned,
    }, verdict


def decide(holdout: Path, forward: Path, calibration: Path, approval: Path | None) -> dict:
    """Require explicit approval pinned to this exact set of passing evidence."""
    result, verdict = evidence(holdout, forward, calibration)
    if approval is not None and verdict == "eligible_for_owner_review":
        owner = retrain.read_json(approval)
        if (
            owner["approved"] is not True
            or owner["candidate"] != result["models"]["candidate"]
            or owner["evidence_sha256"] != result["evidence_sha256"]
        ):
            raise ValueError("Owner approval does not match this candidate and evidence")
        result["approval_sha256"] = evaluation.digest(approval)
        verdict = "owner_approved_for_promotion"
    return {**result, "decision": verdict}


def main() -> None:
    """Write an auditable decision without changing the served model."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("holdout", "forward", "calibration", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--approval", type=Path)
    args = parser.parse_args()
    evaluation.publish(
        args.out, decide(args.holdout, args.forward, args.calibration, args.approval)
    )


if __name__ == "__main__":
    main()
