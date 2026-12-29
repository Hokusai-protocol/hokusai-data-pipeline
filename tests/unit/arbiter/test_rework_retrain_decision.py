import json

import pytest

from scripts.arbiter import rework_retrain as retrain
from scripts.arbiter import rework_retrain_decision as decision


def write(path, value):
    path.write_text(json.dumps(value))
    return path


def test_candidate_needs_passing_forward_calibration_and_bound_approval(tmp_path):
    shared = {
        "schema": retrain.RESULT_SCHEMA,
        "snapshot_id": "candidate",
        "training_receipt_sha256": "snapshot-digest",
        "scoring_tier": "paid",
        "models": {"incumbent": {"version": "old"}, "candidate": {"version": "new"}},
        "capture_gain_pp": 2,
        "holdout": {"capture_gain_ci95_pp": [1, 3]},
    }
    holdout = write(
        tmp_path / "holdout",
        {
            **shared,
            "benchmark_source": {"kind": "holdout"},
            "benchmark_sha256": "old-window",
        },
    )
    forward_data = {
        **shared,
        "benchmark_source": {"kind": "forward_holdout"},
        "benchmark_sha256": "later-window",
    }
    forward = write(tmp_path / "forward", forward_data)
    calibration = write(
        tmp_path / "calibration",
        {
            "model": shared["models"]["candidate"],
            "snapshot_id": "candidate",
            "scoring_tier": "paid",
            "fit_split": "training",
            "probability": 0.04,
            "criteria": dict.fromkeys(decision.CRITERIA, True),
        },
    )
    pending = decision.decide(holdout, forward, calibration, None)
    assert pending["decision"] == "eligible_for_owner_review"
    approval = write(
        tmp_path / "approval",
        {
            "approved": True,
            "candidate": shared["models"]["candidate"],
            "evidence_sha256": pending["evidence_sha256"],
        },
    )
    assert decision.decide(holdout, forward, calibration, approval)["decision"] == (
        "owner_approved_for_promotion"
    )
    write(forward, {**forward_data, "capture_gain_pp": 1})
    with pytest.raises(ValueError, match="approval does not match"):
        decision.decide(holdout, forward, calibration, approval)
    write(forward, {**forward_data, "capture_gain_pp": -1})
    assert decision.decide(holdout, forward, calibration, approval)["decision"] == (
        "keep_incumbent_forward"
    )
