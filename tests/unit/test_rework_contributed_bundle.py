"""Contributed PRs join a training bundle as training rows only (HOK-3646)."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from scripts.arbiter import rework_expand_bundle as expand
from scripts.arbiter import rework_first_train as first


def row(digest="d" * 64, **changes):
    return {
        "schema": "rework-contribution/v1",
        "label_definition": "cr-0.2.0",
        "contribution_id": "0123456789abcdef0123456789abcdef",
        "label": 1,
        "weight": 1.0,
        "state": {"change": {}},
        "repo_digest": digest,
        **changes,
    }


OLD = SimpleNamespace(
    manifest={"yes": 1, "no": 2},
    labels=np.zeros(1, np.int64),
    weights=np.zeros(1, np.float64),
)
RENDERER = SimpleNamespace(question=lambda state: SimpleNamespace(yes=1, no=2, tokens=np.arange(3)))


def read(tmp_path, *rows, held_out=frozenset()):
    path = tmp_path / "c.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return expand.contributions(path, RENDERER, set(held_out), OLD)


def test_rows_keep_their_label_and_weight(tmp_path):
    ids, prompts, labels, weights = read(tmp_path, row(), row(label=0, weight=40.0))
    assert len(ids[0]) == 20 and len(prompts) == 2
    assert labels.tolist() == [1, 0] and weights.tolist() == [1.0, 40.0]
    # The next model's manifest needs these, so that it can say it was trained on the repo.
    assert json.loads((tmp_path / "contributed-repos.json").read_text()) == ["d" * 64]


def test_a_held_out_repo_stops_the_run(tmp_path):
    with pytest.raises(ValueError, match="held-out"):
        read(tmp_path, row(), held_out={"d" * 64})


def test_another_label_definition_stops_the_run(tmp_path):
    with pytest.raises(ValueError, match="format"):
        read(tmp_path, row(label_definition="cr-0.1.0"))


def test_without_a_bucket_the_run_uses_public_repos_only(tmp_path, monkeypatch):
    monkeypatch.delenv("REWORK_TRAINING_BUCKET", raising=False)
    assert first.fetch_contributed(tmp_path, "snapshot") is None
