import json
from datetime import datetime, timezone

import pandas as pd
import pytest

from scripts.arbiter import rework_retrain
from scripts.arbiter import rework_retrain_evaluate as paired


def json_file(path, value):
    path.write_text(json.dumps(value))
    return path


@pytest.fixture
def inputs(tmp_path):
    rows = pd.DataFrame(
        [
            {
                "id": f"{cohort}-{i}",
                "repo": f"private/{cohort}",
                "pr_number": i + 1,
                "cohort": cohort,
                "label": int(i < 10),
                "weight": 1.0,
            }
            for cohort in ("legacy", "new")
            for i in range(50)
        ]
    )
    benchmark = tmp_path / "benchmark.parquet"
    rows.to_parquet(benchmark)
    snapshot = tmp_path / "candidate-snapshot"
    snapshot.mkdir()
    outputs = {}
    for view in (rework_retrain.TRAIN_VIEW, rework_retrain.EVAL_VIEW):
        path = snapshot / f"{view}.parquet"
        frame = rows if view == rework_retrain.EVAL_VIEW else rows.assign(repo="private/training")
        frame.to_parquet(path)
        outputs[view] = {"repos": 1, "positive": 20, "sha256": paired.digest(path)}
    json_file(
        snapshot / "training-verification.json",
        {
            "snapshot_id": snapshot.name,
            "validator_passed": True,
            "holdout_disjointness_verified": True,
            "outputs": outputs,
        },
    )
    plan = {
        "snapshot_id": snapshot.name,
        "training_receipt_sha256": rework_retrain.receipt_digest(snapshot),
        "benchmark_id": "holdout-v1",
        "benchmark_sha256": paired.digest(benchmark),
        "scoring_tier": "serving",
        "scoring_session": "session-v1",
        "models": {
            "incumbent": {"version": "prior", "artifact_sha256": "a" * 64},
            "candidate": {"version": "new", "artifact_sha256": "b" * 64},
        },
        "training_cost_usd": 0,
    }
    scores = {}
    for role in paired.MODELS:
        folder = scores[role] = tmp_path / role
        folder.mkdir()
        values = rows.label if role == "candidate" else 1 - rows.label
        records = [
            json.dumps({"id": key, "answer": 3 if value else -3})
            for key, value in zip(rows.id, values)
        ]
        (folder / "scores.jsonl").write_text("\n".join(reversed(records)))
        json_file(
            folder / "receipt.json",
            {
                "model": plan["models"][role],
                "benchmark_sha256": plan["benchmark_sha256"],
                "scoring_tier": plan["scoring_tier"],
                "scoring_session": plan["scoring_session"],
                "scores_sha256": paired.digest(folder / "scores.jsonl"),
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "cost_usd": 1,
            },
        )
    return snapshot, json_file(tmp_path / "plan.json", plan), benchmark, scores


def test_paired_result_is_private_and_consumable_by_trigger(inputs, tmp_path):
    snapshot, plan, benchmark, folders = inputs
    result = paired.evaluate(*inputs, resamples=100)
    assert result["capture_gain_pp"] == pytest.approx(50)
    assert result["holdout"]["capture_gain_ci95_pp"][0] > 0
    assert result["holdout"]["models"]["candidate"]["precision_at_top_decile"] == pytest.approx(1)
    assert result["cohorts"]["new"]["repos_counted_for_capture"] == 1
    assert result["cost_usd"] == {"training": 0, "scoring": 2}
    assert "private/" not in json.dumps(result)
    output = tmp_path / "result.json"
    paired.publish(output, result)
    paired.publish(output, paired.evaluate(snapshot, plan, benchmark, folders, resamples=100))
    assert output.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="differs"):
        paired.publish(output, {**result, "capture_gain_pp": 1})
    state = {"completed": "2026-01-01", "consecutive_flat": 1}
    assert (
        rework_retrain.finish(
            state,
            snapshot.name,
            281,
            rework_retrain.receipt_digest(snapshot),
            result,
        )["consecutive_flat"]
        == 0
    )
    with pytest.raises(ValueError, match="Invalid training result"):
        rework_retrain.finish(state, snapshot.name, 281, "wrong", result)


def test_rejects_tier_session_and_row_mismatch(inputs):
    _, _, _, folders = inputs
    folder = folders["incumbent"]
    path = folder / "receipt.json"
    receipt = rework_retrain.read_json(path)
    for field in ("scoring_tier", "scoring_session"):
        json_file(path, {**receipt, field: "wrong"})
        with pytest.raises(ValueError, match="differs from the pinned comparison"):
            paired.evaluate(*inputs, resamples=10)
    score_file = folder / "scores.jsonl"
    records = score_file.read_text().splitlines()
    score_file.write_text("\n".join(records[1:]))
    json_file(path, {**receipt, "scores_sha256": paired.digest(score_file)})
    with pytest.raises(ValueError, match="IDs do not match"):
        paired.evaluate(*inputs, resamples=10)


def test_frozen_benchmark_must_come_from_the_holdout(inputs):
    snapshot, _, benchmark, _ = inputs
    rows = pd.read_parquet(benchmark)
    rows.loc[0, "repo"] = "private/training"
    rows.to_parquet(benchmark)
    with pytest.raises(ValueError, match="verified holdout"):
        paired.load_benchmark(benchmark, paired.digest(benchmark), snapshot)
