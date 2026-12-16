"""Tests for the open-PR replay and the HOK-2824 criteria (no network, no corpus)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.arbiter import rework_open_replay as ro


def _stamp(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def _repo(line: list[tuple[str, str]]) -> ro.CorpusRepo:
    stamps = [_stamp(t) for t, _ in line]
    shas = [s for _, s in line]
    return ro.CorpusRepo(
        repo="owner/name",
        directory=Path("/nonexistent"),
        branch="main",
        records={},
        evidence={},
        index=None,  # type: ignore[arg-type]
        _line=shas,
        _position={s: i for i, s in enumerate(shas)},
        _reached=np.maximum.accumulate(np.array(stamps, dtype=np.int64)),
    )


# --------------------------------------------------------------------------- score times


def test_score_times_puts_both_points_after_creation_and_before_merge() -> None:
    times = ro.score_times("2026-05-01T00:00:00Z", "2026-05-03T00:00:00Z", "2026-05-02T12:00:00Z")
    assert times == {"pre_merge": "2026-05-02T23:59:59Z", "final_head": "2026-05-02T12:00:00Z"}


def test_score_times_clamps_a_head_committed_before_the_pr_opened() -> None:
    times = ro.score_times("2026-05-01T00:00:00Z", "2026-05-03T00:00:00Z", "2026-04-20T00:00:00Z")
    assert times["final_head"] == "2026-05-01T00:00:00Z"


def test_score_times_clamps_a_head_committed_at_the_merge() -> None:
    times = ro.score_times("2026-05-01T00:00:00Z", "2026-05-03T00:00:00Z", "2026-05-03T00:00:00Z")
    assert times["final_head"] == "2026-05-02T23:59:59Z"


def test_score_times_has_no_final_head_without_a_head_time() -> None:
    times = ro.score_times("2026-05-01T00:00:00Z", "2026-05-03T00:00:00Z", None)
    assert "final_head" not in times


# --------------------------------------------------------------------------- history tip


def test_tip_at_never_passes_the_commit_the_pr_merged_onto() -> None:
    # The PR's own merge commit (c) is written a moment before GitHub's merged_at.
    repo = _repo(
        [
            ("2026-05-01T00:00:00Z", "a"),
            ("2026-05-02T00:00:00Z", "b"),
            ("2026-05-02T23:59:58Z", "c"),
        ]
    )
    assert repo.tip_at("2026-05-02T23:59:59Z", base_sha="b") == "b"


def test_tip_at_uses_the_latest_time_reached_along_the_line() -> None:
    # c's committer time is older than b's: the line is not sorted by time.
    repo = _repo(
        [
            ("2026-05-01T00:00:00Z", "a"),
            ("2026-05-03T00:00:00Z", "b"),
            ("2026-05-02T00:00:00Z", "c"),
        ]
    )
    assert repo.tip_at("2026-05-02T12:00:00Z", base_sha="unknown") == "a"
    assert repo.tip_at("2026-05-04T00:00:00Z", base_sha="unknown") == "c"


def test_tip_at_before_the_first_commit_is_none() -> None:
    repo = _repo([("2026-05-01T00:00:00Z", "a")])
    assert repo.tip_at("2026-04-01T00:00:00Z", base_sha="a") is None


# --------------------------------------------------------------------------- GitHub


def test_head_commit_times_batches_aliases_and_tolerates_missing_prs() -> None:
    queries = []

    def run(query: str) -> dict:
        queries.append(query)
        return {
            "data": {
                "repository": {
                    "p1": {
                        "commits": {"nodes": [{"commit": {"oid": "h1", "committedDate": "t1"}}]}
                    },
                    "p2": None,
                }
            }
        }

    found = ro.head_commit_times("owner/name", [1, 2], run=run)
    assert found == {1: {"oid": "h1", "committed_at": "t1"}, 2: {"oid": None, "committed_at": None}}
    assert len(queries) == 1 and "p1: pullRequest(number: 1)" in queries[0]


# --------------------------------------------------------------------------- measurement


def test_at_threshold_weights_rows() -> None:
    y = np.array([1, 0, 0, 1])
    p = np.array([0.9, 0.8, 0.1, 0.1])
    w = np.array([1.0, 3.0, 4.0, 2.0])
    out = ro.at_threshold(y, p, 0.5, w)
    assert out["flag_rate"] == pytest.approx(0.4)
    assert out["capture"] == pytest.approx(1 / 3)
    assert out["precision"] == pytest.approx(0.25)
    assert out["base_rate"] == pytest.approx(0.3)


def test_equal_width_ece_is_zero_when_each_bin_matches_its_rate() -> None:
    y = np.array([1, 0, 0, 0, 1, 0])
    p = np.array([0.25, 0.25, 0.25, 0.25, 0.5, 0.5])
    assert ro.equal_width_ece(y, p) == pytest.approx(0.0)


def test_equal_width_ece_measures_the_gap() -> None:
    y = np.array([0, 0])
    p = np.array([0.3, 0.3])
    assert ro.equal_width_ece(y, p) == pytest.approx(0.3)


def test_calibration_slope_is_one_for_calibrated_probabilities() -> None:
    rng = np.random.default_rng(0)
    p = rng.uniform(0.01, 0.6, 200_000)
    y = (rng.uniform(size=p.size) < p).astype(int)
    assert ro.calibration_slope(y, p) == pytest.approx(1.0, abs=0.03)


def test_calibration_slope_is_below_one_for_overconfident_probabilities() -> None:
    rng = np.random.default_rng(0)
    true = rng.uniform(0.05, 0.5, 100_000)
    y = (rng.uniform(size=true.size) < true).astype(int)
    logit = np.log(true / (1 - true))
    stretched = 1 / (1 + np.exp(-2 * logit))
    assert ro.calibration_slope(y, stretched) == pytest.approx(0.5, abs=0.03)


def test_no_score_rates_separates_abstentions_from_errors() -> None:
    errors = pd.Series([None, None, ro.ABSTAIN_EMPTY_DIFF, ro.ERROR_NO_EVIDENCE])
    out = ro.no_score_rates(errors)
    assert out == {"rows": 4, "abstained": 0.25, "errors": 0.25, "no_score": 0.5}


def test_flag_agreement() -> None:
    out = ro.flag_agreement(np.array([0.1, 0.6, 0.6]), np.array([0.2, 0.4, 0.7]), 0.5)
    assert out["agreement"] == pytest.approx(2 / 3)
    assert out["median_abs_change"] == pytest.approx(0.1)


# --------------------------------------------------------------------------- the frozen rule


def _measured(**changes: float) -> ro.Measured:
    good = {
        "capture": 0.30,
        "capture_low": 0.22,
        "merge_capture": 0.31,
        "flag_rate": 0.10,
        "precision": 0.10,
        "base_rate": 0.03,
        "predicted_over_observed": 1.0,
        "ece": 0.01,
        "no_score": 0.005,
        "errors": 0.001,
        "agreement": 0.95,
    }
    return ro.Measured(**{**good, **changes})


def test_all_criteria_pass_is_go() -> None:
    passed = ro.criteria(_measured())
    assert all(passed.values())
    assert ro.decision(passed) == ro.GO


@pytest.mark.parametrize(
    ("changes", "failed"),
    [
        ({"capture": 0.25}, "C1"),  # 6 pp below merge
        ({"capture_low": 0.15}, "C1"),  # bound must be above, not at, 15%
        ({"flag_rate": 0.21}, "C2"),
        ({"precision": 0.059}, "C3"),
        ({"predicted_over_observed": 1.51}, "C4"),
        ({"ece": 0.021}, "C4"),
        ({"no_score": 0.021}, "C5"),
        ({"errors": 0.011}, "C5"),
        ({"agreement": 0.89}, "C6"),
    ],
)
def test_each_criterion_fails_past_its_bound(changes: dict, failed: str) -> None:
    passed = ro.criteria(_measured(**changes))
    assert [c for c, ok in passed.items() if not ok] == [failed]


@pytest.mark.parametrize(
    ("failed", "expected"),
    [
        ("C1", ro.NO_GO),
        ("C5", ro.NO_GO),
        ("C6", ro.NO_GO),
        ("C2", ro.GO_WITHOUT_FLAGS),
        ("C3", ro.GO_WITHOUT_FLAGS),
        ("C4", ro.GO_WITHOUT_FLAGS),
    ],
)
def test_decision_rule(failed: str, expected: str) -> None:
    passed = {f"C{i}": True for i in range(1, 7)}
    passed[failed] = False
    assert ro.decision(passed) == expected


def test_july_marks_provisional_only_more_than_ten_points_below() -> None:
    assert ro.provisional(0.18, 0.29)
    assert not ro.provisional(0.20, 0.29)
    assert not ro.provisional(None, 0.29)
