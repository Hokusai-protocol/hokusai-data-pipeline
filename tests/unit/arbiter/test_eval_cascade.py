"""The cascade escalates the top share of each repo by weight and ranks it first (HOK-3028)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from scripts.arbiter import eval_cascade as ec


def _frame() -> pd.DataFrame:
    rng = np.random.default_rng(0)
    n = 400
    label = (rng.random(n) < 0.3).astype(float)
    frame = pd.DataFrame(
        {
            "repo": np.repeat(["a", "b"], n // 2),
            "label": label,
            # Positives stand for themselves; a sampled negative stands for many PRs.
            "weight": np.where(label == 1, 1.0, 40.0),
            "score.frontier": rng.normal(size=n) + 2 * label,
            "score.glm": rng.normal(size=n) + label,
        }
    )
    for name in ("frontier", "glm"):
        frame[f"probability.{name}"] = 1 / (1 + np.exp(-frame[f"score.{name}"]))
    return frame


def test_escalated_set_is_the_top_share_of_each_repos_weight() -> None:
    frame = _frame()
    sent = ec.escalated(frame, "glm", 0.25)
    for _, g in frame.groupby("repo"):
        inside = sent[g.index]
        share = g["weight"][inside].sum() / g["weight"].sum()
        # At most one row past the line.
        assert 0.25 <= share < 0.25 + g["weight"].max() / g["weight"].sum()
        assert g["score.glm"][inside].min() > g["score.glm"][~inside].max()
    assert not ec.escalated(frame, "glm", 0.0).any()
    assert ec.escalated(frame, "glm", 1.0).all()


def test_no_escalation_is_the_first_stage_and_full_escalation_is_the_frontier_reader() -> None:
    frame = _frame()
    alone = ec.cascade(frame, "glm", 0.0, 0)
    full = ec.cascade(frame, "glm", 1.0, 0)
    assert full["capture"] == full["frontier_capture"]
    assert full["cascade_minus_frontier"] == 0.0
    assert full["first_stage_recall_macro"] == 1.0
    assert alone["capture"] < full["capture"]
    assert alone["escalated_held_out_rows"] == 0
    assert not alone["viable"]  # no interval, no verdict


def test_cost_is_first_stage_plus_share_times_frontier() -> None:
    row = ec.cascade(_frame(), "glm", 0.4, 0)
    assert row["usd_per_pr"]["batch"] == 0.00044 + 0.4 * 0.016
