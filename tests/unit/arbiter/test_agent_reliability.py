"""HOK-3613: agent reliability method statistics."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.arbiter import agent_reliability as ar


def _rows(repo, group, n, rework, size="m", bot=False):
    return [
        {
            "repo": repo,
            "group": group,
            "agent": group if group != "unmarked" else "unmarked",
            "bot": bot,
            "size": size,
            "resolved_30": True,
            "rework_30": i < rework,
        }
        for i in range(n)
    ]


def test_wilson_matches_known_interval():
    lo, hi = ar.wilson(0, 20)
    assert lo == 0.0
    assert hi == pytest.approx(0.1611, abs=1e-3)


def test_dersimonian_laird_equals_fixed_when_homogeneous():
    log_rr = np.log(np.array([1.5, 1.5, 1.5]))
    var = np.array([0.1, 0.2, 0.3])
    assert ar.dersimonian_laird(log_rr, var) == pytest.approx(np.log(1.5))


def test_random_effects_stops_one_large_repo_setting_the_ratio():
    # One huge repo at ratio 3, nine small repos at ratio 1.
    o = np.array([300.0] + [10.0] * 9)
    e = np.array([100.0] + [10.0] * 9)
    fixed = o.sum() / e.sum()
    pooled = ar.pooled_ratio(o, e)
    assert fixed > 2.0
    assert pooled < fixed


def test_expected_rework_uses_same_repo_and_stratum():
    rows = (
        _rows("a/x", "unmarked", 200, 20, size="l")
        + _rows("a/x", "unmarked", 200, 0, size="s")
        + _rows("b/y", "unmarked", 200, 2, size="l")
    )
    df = pd.DataFrame(rows)
    e = ar.expected_rework(df, 30, ["size"])
    rate_ax_l = e[(df.repo == "a/x") & (df["size"] == "l")].iloc[0]
    rate_ax_s = e[(df.repo == "a/x") & (df["size"] == "s")].iloc[0]
    rate_by_l = e[(df.repo == "b/y") & (df["size"] == "l")].iloc[0]
    assert rate_ax_l > rate_ax_s
    assert rate_ax_l > rate_by_l
    assert rate_ax_l == pytest.approx(0.1, abs=0.01)  # 200 PRs dominate 20 pseudo-PRs


def test_agent_in_hard_repo_is_not_penalised_after_adjustment():
    # The agent works only in the repo with 10% rework and matches it there.
    rows = (
        _rows("hard/r", "unmarked", 1000, 100)
        + _rows("easy/r", "unmarked", 1000, 10)
        + _rows("hard/r", "agent-x", 500, 50)
    )
    df = pd.DataFrame(rows)
    rt = ar.repo_table(df, 30, ["size"])
    s = ar.agent_stats(rt.table, rt.comparison_rate, "agent-x")
    assert s["raw_rate"] == pytest.approx(0.10)
    assert s["ratio"] == pytest.approx(1.0, abs=0.02)
    assert s["adjusted_rate"] == pytest.approx(rt.comparison_rate, rel=0.02)


def test_unmarked_bots_are_left_out_of_the_comparison():
    rows = _rows("a/x", "unmarked", 100, 1) + _rows("a/x", "excluded_bot", 100, 50, bot=True)
    rt = ar.repo_table(pd.DataFrame(rows), 30, [])
    assert rt.comparison_rate == pytest.approx(0.01)
    assert "excluded_bot" not in set(rt.table["group"])


def test_leaderboard_rule_needs_prs_events_and_repos():
    ok = {"n": 2000, "rework": 40, "repos": 12}
    assert ar.leaderboard_eligible(ok)
    assert not ar.leaderboard_eligible({**ok, "rework": 22})
    assert not ar.leaderboard_eligible({**ok, "repos": 9})
    assert not ar.leaderboard_eligible({**ok, "n": 999})


def test_overlap_chaining_merges_clearly_different_agents():
    stats = {
        "low": {"ratio": 0.6, "ratio_ci": [0.5, 0.7]},
        "wide": {"ratio": 0.9, "ratio_ci": [0.3, 1.5]},
        "high": {"ratio": 1.2, "ratio_ci": [1.1, 1.3]},
    }
    assert ar.tie_groups(stats) == [["low", "wide", "high"]]


def test_tied_with_reads_pairwise_separation():
    pw = {"a/b": {"separated": True}, "a/c": {"separated": False}, "b/c": {"separated": False}}
    assert ar.tied_with(pw, ["a", "b", "c"]) == {"a": ["c"], "b": ["c"], "c": ["a", "b"]}


def test_size_buckets_are_fixed_edges():
    loc = pd.Series([0, 9, 10, 49, 50, 199, 200, 999, 1000, np.nan])
    assert list(ar.size_bucket(loc)) == ["xs", "xs", "s", "s", "m", "m", "l", "l", "xl", "unknown"]


def test_groups_keep_unclear_prs_out_and_never_rank_multiple():
    n = 1200
    rows = [
        {
            "repo": f"o/r{i % 12}",
            "pr": i,
            "merged_at": "2026-05-02T10:00:00Z",
            "dependency_bot": False,
            "bot": False,
            "agent": agent,
            "unreliable_marker": unreliable,
            "signals": "",
            **{f"resolved_{h}": True for h in ar.HORIZONS},
            **{f"rework_{h}": i % 20 == 0 for h in ar.HORIZONS},
        }
        for offset, agent, unreliable in (
            (0, "multiple", False),
            (n, "codex", False),
            (2 * n, "unmarked", False),
            (3 * n, "unmarked", True),
        )
        for i in range(offset, offset + n)
    ]
    export = pd.DataFrame(rows)
    shapes = pd.DataFrame(
        {
            "repo": export["repo"],
            "pr": export["pr"],
            "loc_touched": 60,
            "files_touched": 1,
            "tests_changed": False,
            "file_fix_commits_90d": 0,
        }
    )
    df = ar.prepare(export, shapes, ("2026-04-01", "2026-08-01"))
    assert df["group"].value_counts().to_dict() == {
        "multiple": n,
        "codex": n,
        "unmarked": n,
        ar.EXCLUDED_MARKER: n,
    }
    result = ar.analyse(df, b=20)
    agents = result["horizons"]["30"]["agents"]
    assert set(agents) == {"multiple", "codex", "unmarked"}
    assert agents["codex"]["leaderboard_eligible"] is True
    assert agents["multiple"]["leaderboard_eligible"] is False
    assert result["coverage"]["excluded_unreliable_marker_prs"] == n
