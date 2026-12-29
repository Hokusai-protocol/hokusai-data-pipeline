import io
import json

import pytest

from scripts.arbiter import rework_scan_snapshot as snapshot


def entry(repo, side, identity):
    return {
        "repo": repo,
        "role": side,
        "id": identity,
        "names": [repo],
        "scans": {snapshot.WINDOW_KEY: {"status": "done", "corpus": "/data/corpus"}},
    }


def test_queue_split_excludes_preexisting_exclusions_and_rejects_aliases():
    train = entry("sample/train", "training", 1)
    held = entry("sample/holdout", "held_out", 2)
    excluded = entry("sample/excluded", "excluded", 3)
    queue = {"repos": [train, held, excluded]}
    assert {repo: side for repo, (side, _, _) in snapshot.select_scans(queue).items()} == {
        "sample/train": "training",
        "sample/holdout": "held_out",
    }
    train["names"].append("SAMPLE/HOLDOUT")
    with pytest.raises(ValueError, match="identities overlap"):
        snapshot.select_scans(queue)


def test_only_resolved_primary_prs_with_complete_text_pass():
    row = {
        "repo": "sample/repo",
        "pr_number": 1,
        "merge_sha": "commit",
        "primary": True,
        "bot": False,
        "dependency_bot": False,
        "outcomes": {"30": {"status": "resolved"}},
        "has_text": {"title": True, "body": True, "diff": True},
    }
    records = [
        row,
        {**row, "pr_number": 2, "bot": True},
        {**row, "pr_number": 3, "has_text": {"diff": False}},
        {**row, "pr_number": 4, "outcomes": {"30": {"status": "unresolved"}}},
    ]
    stream = io.StringIO("\n".join(map(json.dumps, records)))
    eligible, counts = snapshot.eligibility(stream, {"sample/repo": ("training", None)})
    assert eligible.to_records(index=False).tolist() == [("sample/repo", 1, "commit")]
    assert counts == {"measured": 4, "non_primary": 1, "missing_text": 1, "unresolved": 1}
