"""HOK-3659: the fine-tuned model's flag threshold (synthetic data, no network, no corpus)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from scripts.arbiter import outcome_threshold as cli
from src.arbiter import outcome_scale as osc
from src.arbiter import outcome_threshold as ot
from src.arbiter.outcome_remote import Prompt


def _view(n: int = 4000) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "repo": [f"org/r{i % 20}" for i in range(n)],
            "pr_number": np.arange(n),
            "merge_sha": "0" * 40,
            "as_of": pd.Timestamp("2026-05-01", tz="UTC"),
            "label": (np.arange(n) % 50 == 0).astype(int),
            "sample_weight": 1.0,
        }
    )


def test_no_threshold_row_was_trained_on():
    view = _view()
    trained = osc.sample(view, osc.TRAIN_NEGATIVES)
    unseen = ot.unseen_negatives(view)
    assert len(trained) + len(unseen) == len(view)
    assert not set(trained["pr_number"]) & set(unseen["pr_number"])
    assert unseen["label"].sum() == 0


def test_the_sample_depends_on_identity_only():
    view = _view()
    a = ot.threshold_sample(view, 100)
    b = ot.threshold_sample(view.sample(frac=1, random_state=3), 100)
    assert a["pr_number"].tolist() == b["pr_number"].tolist()
    assert len(a) == 100


def test_probability_is_the_mean_log_odds_and_needs_every_seed():
    np.testing.assert_allclose(ot.probability([[-1.0, 0.0, 1.0]]), [0.5])
    with pytest.raises(ValueError, match="every seed"):
        ot.probability([[0.0, np.nan, 0.0]])
    with pytest.raises(ValueError, match="every seed"):
        ot.probability([[0.0, 0.0]])


def test_a_tenth_of_rows_reach_the_threshold():
    rng = np.random.default_rng(0)
    p = rng.random(5000)
    found = ot.estimate([f"r{i % 40}" for i in range(5000)], p)
    assert (p >= found["probability"]).mean() == pytest.approx(0.1, abs=0.001)
    low, high = found["interval_95"]
    assert low < found["probability"] < high


class FakeSampler:
    def __init__(self):
        self.sent = 0

    def __call__(self, prompts):
        self.sent += len(prompts)
        return [float(p.tokens.sum()) for p in prompts]


def _prompts(n: int) -> list[Prompt]:
    return [Prompt(np.full(1000, i, dtype=np.uint32), 32, 33) for i in range(n)]


def test_scores_are_cached_and_identical_prompts_are_sent_once(tmp_path):
    fake = FakeSampler()
    prompts = _prompts(3)
    first = cli.scores(prompts + prompts[:1], 0, fake, tmp_path, cap_usd=1.0)
    assert fake.sent == 3 and first[0] == first[3]
    assert cli.scores(prompts, 0, fake, tmp_path, cap_usd=1.0) == first[:3]
    assert fake.sent == 3
    cli.scores(prompts, 1, fake, tmp_path, cap_usd=1.0)  # another seed is another score
    cli.scores(prompts, 0, fake, tmp_path, cap_usd=1.0, again=True)
    assert fake.sent == 9


def test_a_request_past_the_cap_is_not_sent(tmp_path):
    fake = FakeSampler()
    with pytest.raises(SystemExit, match="cap"):
        cli.scores(_prompts(10), 0, fake, tmp_path, cap_usd=0.0001)
    assert fake.sent == 0
