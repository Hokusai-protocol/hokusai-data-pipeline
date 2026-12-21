from datetime import date

import pandas as pd
import pytest

from scripts.arbiter import rework_monthly_snapshot as monthly
from scripts.arbiter import rework_retrain
from scripts.arbiter.rework_retrain_evaluate import digest


def test_maturity_matches_scan_queue():
    windows = monthly.mature_windows({"config": {}}, date(2026, 12, 21))
    assert [window["merged_until"] for window in windows] == [
        "2026-08-01",
        "2026-09-01",
        "2026-10-01",
    ]
    assert windows[-1]["as_of"] == "2026-12-01"
    assert (
        monthly.mature_windows({"config": {}}, date(2027, 1, 1))[-1]["merged_until"] == "2026-11-01"
    )


def shard(root, name, train, held):
    out = root / name
    (out / "corpus").mkdir(parents=True)
    views = {}
    for view, rows in [(rework_retrain.TRAIN_VIEW, train), (rework_retrain.EVAL_VIEW, held)]:
        file = out / f"{view}.parquet"
        pd.DataFrame(rows, columns=["repo", "pr_number", "label"]).to_parquet(file)
        views[view] = {"repos": 1, "sha256": digest(file)}
    rework_retrain.write_state(
        out / "training-verification.json",
        {
            "snapshot_id": name,
            "validator_passed": True,
            "holdout_disjointness_verified": True,
            "outputs": views,
        },
    )
    return out


def test_monthly_union_uses_earliest_pr_and_refuses_cross_window_holdout_leakage(tmp_path):
    old = shard(tmp_path, "old", [("sample/train", 1, 1)], [("sample/held", 1, 0)])
    new = shard(
        tmp_path, "new", [("sample/train", 1, 0), ("sample/train", 2, 0)], [("sample/held", 2, 1)]
    )
    work = tmp_path / "work"
    work.mkdir()
    views, inputs = monthly.merge_shards([old, new], work)
    assert list(views[rework_retrain.TRAIN_VIEW]["label"]) == [1, 0]
    assert list(views[rework_retrain.TRAIN_VIEW]["corpus_window"]) == ["old", "new"]
    assert [item["snapshot_id"] for item in inputs] == ["old", "new"]
    mixed = shard(tmp_path, "mixed", [("SAMPLE/HELD", 3, 0)], [("sample/held", 2, 1)])
    failed = tmp_path / "failed"
    failed.mkdir()
    with pytest.raises(ValueError, match="changed sides"):
        monthly.merge_shards([old, mixed], failed)
