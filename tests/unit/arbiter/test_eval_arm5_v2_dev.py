"""HOK-3028: arm 4 on v2's held-out development rows, the bookkeeping around it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.arbiter import eval_arm5_v2_dev as ev
from src.arbiter import jev_questions as jq
from src.arbiter import jev_state as js
from src.arbiter.jev_client import cost_usd
from tests.unit.arbiter.test_jev_arm import answers

VERSIONS = {"question_set_version": jq.QUESTION_SET_VERSION, "state_version": js.STATE_VERSION}


def _write(path: Path, records: list[dict[str, Any]], tail: str = "") -> None:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n" + tail)


def _answer(number: int, tokens: int = 1000) -> dict[str, Any]:
    return {
        "repo": "org/r",
        "pr_number": number,
        **VERSIONS,
        "usage": {"input_tokens": tokens},
        "answers": answers(True),
    }


def _error(number: int, reason: str) -> dict[str, Any]:
    return {"repo": "org/r", "pr_number": number, **VERSIONS, "error": reason}


def test_spend_counts_every_answer_in_the_cache_and_skips_a_cut_line(tmp_path):
    cache = tmp_path / "heldout.jsonl"
    assert ev.jev_spend(cache) == 0.0
    _write(cache, [_answer(1, 1000), _answer(2, 3000), _error(3, "state_unavailable")], '{"repo"')
    assert ev.jev_spend(cache) == pytest.approx(cost_usd(4000))


def test_arm_4_counts_say_where_each_evaluated_row_was_settled(tmp_path):
    calibration, heldout = tmp_path / "dev.jsonl", tmp_path / "heldout.jsonl"
    _write(calibration, [_answer(1), _answer(99)])
    _write(heldout, [_answer(2, 2000), _error(3, "state_unavailable"), _answer(98)])
    keys = [("org/r", n) for n in (1, 2, 3, 4)]

    counts = ev.arm4_counts(keys, calibration, heldout, 2.0)

    assert counts["evaluated_rows"] == 4
    assert counts["answered_before_this_run"] == 1
    assert counts["asked"] == 2
    assert counts["asked_and_answered"] == 1
    assert counts["asked_and_unscorable"] == {"state_unavailable": 1}
    assert counts["never_settled"] == 1
    assert counts["on_median_composite"] == 2  # the unscorable row and the one never settled
    assert counts["usd_spent"] == pytest.approx(cost_usd(3000), abs=1e-4)
    assert counts["usd_cap"] == 2.0


def test_pooled_output_drops_every_per_repo_distribution():
    summary = {
        "repos": 12,
        "arms": {"a": {"macro_top_decile_capture": 0.4, "per_repo_top_decile_capture": {"min": 0}}},
        "paired": {"x": {"difference": 0.1, "repos_arm5_higher": 7, "per_repo_difference": {}}},
    }
    assert ev._pooled(summary) == {
        "repos": 12,
        "arms": {"a": {"macro_top_decile_capture": 0.4}},
        "paired": {"x": {"difference": 0.1, "repos_arm5_higher": 7}},
    }
