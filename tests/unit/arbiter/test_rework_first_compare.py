import json

import pandas as pd

from scripts.arbiter import rework_first_compare as comparison
from scripts.arbiter import rework_retrain


def test_selection_filters_scan_boundary_drift_and_existing_prs(tmp_path):
    def shard(name, start, end, rows):
        path = tmp_path / name
        path.mkdir()
        (path / "inputs-private.json").write_text(
            json.dumps(
                {
                    "plan": {"window": {"merged_from": start, "merged_until": end}},
                }
            )
        )
        frame = pd.DataFrame(rows, columns=["repo", "pr_number", "as_of", "label"])
        frame["as_of"] = pd.to_datetime(frame["as_of"], utc=True)
        frame["merge_sha"] = "test"
        frame["sample_weight"] = 1.0
        frame.to_parquet(path / f"{rework_retrain.TRAIN_VIEW}.parquet")
        return path

    base = shard("base", "2026-04-01", "2026-08-01", [("example/train", 1, "2026-07-10", 1)])
    selection = shard(
        "selection",
        "2026-08-01",
        "2026-09-01",
        [
            ("example/train", 1, "2026-08-02", 1),
            ("example/train", 2, "2026-07-31", 1),
            ("example/train", 3, "2026-08-04", 1),
            ("example/train", 4, "2026-09-01", 1),
            ("example/unseen", 1, "2026-08-06", 1),
        ],
    )
    assert comparison.selection_rows(base, selection)["pr_number"].tolist() == [3]
