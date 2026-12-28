"""HOK-3617: open agent rework dataset builder."""

from __future__ import annotations

import gzip
import json

import pandas as pd

from src.arbiter import agent_dataset as ds


def _export_row(
    repo,
    pr,
    agent=None,
    bot=False,
    dep=False,
    rework=False,
    resolved=True,
    merged="2026-05-02T10:00:00Z",
    agents=None,
    reason=None,
):
    status = "resolved" if resolved else "unresolved"
    return {
        "repo": repo,
        "pr_number": pr,
        "merge_sha": "a" * 40,
        "base_sha": "b" * 40,
        "merged_at": merged,
        "primary": not bot,
        "dependency_bot": dep,
        "bot": bot,
        "has_text": {"title": True, "body": True, "diff": True},
        "attribution": {
            "version": "2.0.0",
            "agent": agent,
            "agents": agents or ([agent] if agent else []),
            "unknownReason": None if agent else (reason or "no_named_signal"),
            "model": None,
            "signals": ["branch_prefix"] if agent else [],
            "modelSignals": [],
            "confidence": "medium" if agent else None,
        },
        "outcomes": {str(h): {"corrective": rework, "status": status} for h in (14, 30, 60)},
    }


def _build(tmp_path, rows, shapes=None):
    export = tmp_path / "export.jsonl"
    export.write_text("".join(json.dumps(r) + "\n" for r in rows))
    loaded = ds.load_rows(export)
    shapes = (
        shapes
        if shapes is not None
        else pd.DataFrame({"repo": loaded["repo"], "pr": loaded["pr"], "loc_touched": 60})
    )
    return ds.build_prs(loaded, shapes, {"o/r": "Rust"}, ("2026-04-01", "2026-08-01"))


def test_published_columns_carry_no_shas_or_text(tmp_path):
    prs = _build(tmp_path, [_export_row("o/r", 1, agent="codex")])
    assert list(prs.columns) == ds.PR_COLUMNS
    for forbidden in ("merge_sha", "base_sha", "title", "body", "diff", "author"):
        assert forbidden not in prs.columns
    row = prs.iloc[0]
    assert row["language"] == "Rust"
    assert row["size_bucket"] == "m"
    assert row["author_is_bot"] == "false"


def test_eligibility_matches_the_method_population(tmp_path):
    prs = _build(
        tmp_path,
        [
            _export_row("o/r", 1, agent="codex"),  # eligible
            _export_row("o/r", 2),  # unmarked human: eligible
            _export_row("o/r", 3, bot=True),  # unmarked bot: not
            _export_row("o/r", 4, agent="github-copilot", bot=True),  # agent bot: eligible
            _export_row("o/r", 5, dep=True),  # dependency bot: not
            _export_row("o/r", 6, resolved=False),  # unresolved: not
            _export_row("o/r", 7, merged="2026-08-03T00:00:00Z"),  # out of window: not
        ],
    )
    assert prs.set_index("pr_number")["eligible_30"].to_dict() == {
        1: "true",
        2: "true",
        3: "false",
        4: "true",
        5: "false",
        6: "false",
        7: "false",
    }
    assert prs.set_index("pr_number").loc[6, "rework_30"] == ""


def test_agent_month_suppresses_small_cells_and_carries_pooled_ratio(tmp_path):
    rows = [_export_row("o/r", i, agent="codex", rework=i < 3) for i in range(300)]
    rows += [_export_row("o/r", 1000 + i, agent="jules") for i in range(10)]
    rows += [_export_row("o/r", 2000 + i) for i in range(50)]
    prs = _build(tmp_path, rows)
    result = {
        "horizons": {
            "30": {
                "agents": {
                    "codex": {"ratio": 0.8, "ratio_ci": [0.7, 0.9], "leaderboard_eligible": True},
                    "jules": {"ratio": 0.9, "ratio_ci": [0.3, 1.1], "leaderboard_eligible": False},
                }
            }
        }
    }
    am = ds.build_agent_month(prs, result).set_index(["agent", "month"])
    assert am.loc[("codex", "2026-05"), "raw_rate_30"] == 0.01
    assert am.loc[("jules", "2026-05"), "raw_rate_30"] == ""
    assert am.loc[("jules", "2026-05"), "eligible_prs"] == 10
    assert am.loc[("codex", "all"), "ratio_30"] == 0.8
    assert am.loc[("jules", "all"), "leaderboard_eligible"] == "false"
    assert am.loc[("unmarked", "all"), "ratio_30"] == ""


def test_release_is_byte_reproducible(tmp_path):
    prs = _build(tmp_path, [_export_row("o/r", 1, agent="codex")])
    am = pd.DataFrame([{"agent": "codex", "month": "all"}])
    m1 = ds.write_release(tmp_path / "a", prs, am, {"release": "t"})
    m2 = ds.write_release(tmp_path / "b", prs, am, {"release": "t"})
    assert m1["files"] == m2["files"]
    text = gzip.decompress((tmp_path / "a" / "prs.csv.gz").read_bytes()).decode()
    assert text.splitlines()[0] == ",".join(ds.PR_COLUMNS)


def test_several_agents_are_listed_and_an_editor_mark_joins_no_group(tmp_path):
    prs = _build(
        tmp_path,
        [
            _export_row("o/r", 1, agent="multiple", agents=["claude-code", "cursor"]),
            _export_row("o/r", 2, reason="unreliable_marker"),
            _export_row("o/r", 3),
        ],
    )
    by_pr = prs.set_index("pr_number")
    assert by_pr.loc[1, "agents"] == "claude-code;cursor"
    assert by_pr.loc[2, "unknown_reason"] == "unreliable_marker"
    assert by_pr.loc[2, "eligible_30"] == "true"
    stats = {"multiple": {"ratio": 1.2, "ratio_ci": [1.0, 1.3], "leaderboard_eligible": False}}
    am = ds.build_agent_month(prs, {"horizons": {"30": {"agents": stats}}})
    totals = am[am["month"] == "all"].set_index("agent")["eligible_prs"].to_dict()
    assert totals == {"multiple": 1, "unmarked": 1}
