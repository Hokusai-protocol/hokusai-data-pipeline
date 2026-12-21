import hashlib
import json
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from scripts.arbiter import rework_retrain as retrain


def make_snapshot(root, snapshot_id, repos):
    directory = root / snapshot_id
    directory.mkdir()
    outputs = {}
    for view in (retrain.TRAIN_VIEW, retrain.EVAL_VIEW):
        (directory / f"{view}.parquet").write_bytes(view.encode())
        outputs[view] = {"repos": repos, "sha256": hashlib.sha256(view.encode()).hexdigest()}
    (directory / "training-verification.json").write_text(
        json.dumps(
            {
                "snapshot_id": snapshot_id,
                "validator_passed": True,
                "holdout_disjointness_verified": True,
                "outputs": outputs,
            }
        )
    )
    return directory


def test_thresholds_use_integer_growth_and_calendar_months():
    completed = date(2026, 1, 31)
    assert not retrain.due(187, 280, completed, date(2026, 4, 29))
    assert retrain.due(187, 281, completed, date(2026, 2, 1))
    assert retrain.due(187, 187, completed, date(2026, 4, 30))


def test_interruption_retries_pinned_snapshot_then_pauses(tmp_path, monkeypatch):
    original = make_snapshot(tmp_path, "candidate", 281)
    newer = make_snapshot(tmp_path, "newer", 350)
    retrain.write_state(
        tmp_path / "state.json",
        {
            "snapshot_id": "baseline",
            "completed": "2026-12-15",
            "training_repos": 187,
            "consecutive_flat": 1,
        },
    )
    launches = []

    def launch(args, *, check):
        launches.append(args)
        assert check and args[-2:] == ["--tier", "free"]
        if len(launches) == 1:
            raise subprocess.CalledProcessError(1, args)
        run_dir = Path(args[args.index("--run-dir") + 1])
        (run_dir / "result.json").write_text(
            json.dumps(
                {
                    "schema": retrain.RESULT_SCHEMA,
                    "benchmark_source": {"kind": "holdout"},
                    "snapshot_id": "candidate",
                    "training_receipt_sha256": retrain.receipt_digest(original),
                    "completed": datetime.now(timezone.utc).date().isoformat(),
                    "capture_gain_pp": 0.49,
                }
            )
        )

    monkeypatch.setattr(retrain.subprocess, "run", launch)
    launcher = tmp_path / "launcher"
    with pytest.raises(subprocess.CalledProcessError):
        retrain.dispatch(tmp_path, original, launcher, date(2026, 12, 21))
    assert retrain.dispatch(tmp_path, newer, launcher, date(2026, 12, 21)) == (
        "paused_after_two_flat_runs"
    )
    assert launches[0] == launches[1]
    assert launches[0][2] == str(original.resolve())
    assert retrain.dispatch(tmp_path, newer, launcher, date(2026, 12, 21)) == (
        "paused_after_two_flat_runs"
    )
    assert len(launches) == 2


def test_digest_failure_prevents_dispatch(tmp_path):
    latest = make_snapshot(tmp_path, "candidate", 281)
    retrain.write_state(
        tmp_path / "state.json",
        {
            "snapshot_id": "baseline",
            "completed": "2026-12-15",
            "training_repos": 187,
            "consecutive_flat": 0,
        },
    )
    (latest / "primary-train.parquet").write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        retrain.dispatch(tmp_path, latest, tmp_path / "launcher", date(2026, 12, 21))
    assert "pending" not in retrain.read_json(tmp_path / "state.json")


def test_three_month_trigger_requires_a_new_snapshot(tmp_path):
    latest = make_snapshot(tmp_path, "baseline", 187)
    retrain.write_state(
        tmp_path / "state.json",
        {
            "snapshot_id": "baseline",
            "completed": "2026-09-15",
            "training_repos": 187,
            "consecutive_flat": 0,
        },
    )
    assert retrain.dispatch(tmp_path, latest, tmp_path / "launcher", date(2026, 12, 21)) == (
        "waiting_for_new_snapshot"
    )


def test_recurring_bootstrap_waits_for_verified_first_comparison(tmp_path):
    first = make_snapshot(tmp_path, "first", 496)
    result = tmp_path / "first-result.json"
    assert not retrain.bootstrap(tmp_path, first, result)
    retrain.write_state(
        result,
        {
            "schema": retrain.RESULT_SCHEMA,
            "benchmark_source": {"kind": "holdout"},
            "snapshot_id": first.name,
            "training_receipt_sha256": retrain.receipt_digest(first),
            "completed": datetime.now(timezone.utc).date().isoformat(),
            "capture_gain_pp": 0.49,
        },
    )
    assert retrain.bootstrap(tmp_path, first, result)
    state = retrain.read_json(tmp_path / "state.json")
    assert state["training_repos"] == 496
    assert state["consecutive_flat"] == 1
    assert retrain.bootstrap(tmp_path, first, result)
    assert retrain.read_json(tmp_path / "state.json") == state


def test_free_training_remains_pending_without_evaluation(tmp_path, monkeypatch):
    latest = make_snapshot(tmp_path, "candidate", 281)
    retrain.write_state(
        tmp_path / "state.json",
        {
            "snapshot_id": "old",
            "completed": "2026-12-15",
            "training_repos": 187,
            "consecutive_flat": 0,
        },
    )
    monkeypatch.setattr(retrain.subprocess, "run", lambda *args, **kw: None)
    assert retrain.dispatch(tmp_path, latest, tmp_path / "launcher", date(2026, 12, 21)) == (
        "awaiting_evaluation"
    )
    assert retrain.read_json(tmp_path / "state.json")["pending"]["snapshot_id"] == "candidate"
