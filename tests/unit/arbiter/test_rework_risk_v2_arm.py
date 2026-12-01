# ruff: noqa: F811 - the corpus fixture is imported, then named as an argument
"""HOK-3028: arm 5 version 0.2.0, outcome training on a frontier model's reading."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts.arbiter.eval_arm5_v2_dev import fast_capture
from scripts.arbiter.eval_llm_dev import capture
from src.arbiter import jev_state as js
from src.arbiter import llm_arm as la
from src.arbiter import rework_risk_arm as rr
from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.gate import REHEARSAL_VERSION, ROLES, ArmContext
from src.arbiter.gate_arms import ARM_FACTORIES
from tests.unit.arbiter.test_jev_arm import corpus  # noqa: F401 - a fixture
from tests.unit.arbiter.test_llm_arm import FakeClient, _row, raw_answers

FEATURES = ("feature.shape.loc_touched", "feature.shape.files_touched")


def _train(n: int = 600, seed: int = 0) -> pd.DataFrame:
    """Three repos; a row's risk grows with its first feature."""
    rng = np.random.default_rng(seed)
    loc = rng.normal(size=n)
    frame = pd.DataFrame(
        {
            "repo": [f"org/r{i % 3}" for i in range(n)],
            "pr_number": np.arange(n),
            "merge_sha": "0" * 40,
            "as_of": pd.Timestamp("2026-01-01", tz="UTC"),
            FEATURES[0]: loc,
            FEATURES[1]: rng.normal(size=n),
            la.BOT_COLUMN: False,
            "label": (rng.random(n) < 1 / (1 + np.exp(-(loc - 1)))).astype(int),
            "sample_weight": 1.0,
        }
    )
    return frame


def _write_answers(path: Path, rows: pd.DataFrame, risky: np.ndarray) -> None:
    """Cache one answer per row, as ``llm_arm.score_row`` records it."""
    with open(path, "w") as f:
        for (_, row), bad in zip(rows.iterrows(), risky, strict=True):
            record = {
                "repo": row["repo"],
                "pr_number": int(row["pr_number"]),
                "arm_version": la.ARM_VERSION,
                "state_version": js.STATE_VERSION,
                "usage": {"input_tokens": 1000, "output_tokens": 100},
                "answers": raw_answers(risky=bool(bad), percent=40.0 if bad else 2.0),
            }
            f.write(json.dumps(record) + "\n")


def _context() -> ArmContext:
    return ArmContext(feature_columns=FEATURES, categories={}, content_root=Path("/unused"))


# --------------------------------------------------------------------------- the model's outputs


def test_an_answer_becomes_one_fixed_row_of_numbers():
    risky, safe = v2.llm_features(raw_answers(True, 40.0)), v2.llm_features(raw_answers(False, 2.0))
    assert tuple(risky) == tuple(safe) == v2.LLM_COLUMNS
    assert risky["llm.logit"] == pytest.approx(np.log(0.4 / 0.6))
    assert risky["llm.composite"] > safe["llm.composite"]
    assert risky["llm.change_type=reland"] == 1.0 and safe["llm.change_type=reland"] == 0.0
    # A stated 0% is kept finite.
    assert np.isfinite(v2.llm_features(raw_answers(False, 0.0))["llm.logit"])


def test_cached_answers_are_read_and_an_answer_wins_over_an_error(tmp_path):
    rows = _train(4)
    cache, other = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    _write_answers(cache, rows.iloc[:2], np.array([True, False]))
    error = {"repo": "org/r0", "pr_number": 0, "error": "state_unavailable"}
    stale = {"repo": "org/r1", "pr_number": 1, "answers": raw_answers(True), "arm_version": "old"}
    versions = {"arm_version": la.ARM_VERSION, "state_version": js.STATE_VERSION}
    lines = [{**error, **versions}, {**error, **versions, "pr_number": 3}, stale]
    other.write_text("\n".join(json.dumps(x) for x in lines) + "\n{cut short")
    found = v2.read_answers([other, cache, tmp_path / "missing.jsonl"])
    assert set(found) == {("org/r0", 0), ("org/r1", 1), ("org/r0", 3)}
    assert found[("org/r0", 0)] is not None and found[("org/r0", 3)] is None
    assert v2.spent_usd(cache) == pytest.approx(
        2 * la.cost_usd({"input_tokens": 1000, "output_tokens": 100})
    )


# --------------------------------------------------------------------------- training sample


def test_the_sample_is_every_positive_and_a_fixed_share_of_negatives_by_identity():
    train = _train(4000)
    train.loc[:99, la.BOT_COLUMN] = True
    sample = v2.training_sample(train)
    chosen = train.iloc[sample]
    assert not chosen[la.BOT_COLUMN].any()
    humans = train[~train[la.BOT_COLUMN]]
    assert chosen["label"].sum() == humans["label"].sum()
    share = (chosen["label"] == 0).sum() / (humans["label"] == 0).sum()
    assert 0.5 * v2.NEGATIVE_FRACTION < share < 2 * v2.NEGATIVE_FRACTION
    # A row is in or out by its identity: a subset of the rows keeps the same choices.
    part = train.iloc[::2]
    assert set(part.iloc[v2.training_sample(part)]["pr_number"]) == set(chosen["pr_number"]) & set(
        part["pr_number"]
    )


def test_sample_weights_restore_each_repos_negative_count():
    train = _train(4000)
    sample = v2.training_sample(train)
    weights = v2.sample_weights(train, sample)
    chosen = train.iloc[sample]
    for repo, group in train.groupby("repo"):
        mine = (chosen["repo"] == repo).to_numpy()
        negatives = mine & (chosen["label"] == 0).to_numpy()
        assert weights[negatives].sum() == pytest.approx((group["label"] == 0).sum())
        assert (weights[mine & ~negatives] == 1.0).all()


# --------------------------------------------------------------------------- asking the model


def test_the_reader_asks_once_under_one_cap_and_never_when_offline(corpus, tmp_path):
    rows = pd.DataFrame([_row(corpus)])
    FakeClient.calls = 0
    offline = v2.Reader(cache=tmp_path / "c.jsonl", max_usd=None, offline=True)
    L, known = offline.read(rows, corpus["corpus_root"])
    assert known.tolist() == [False] and np.isnan(L).all() and FakeClient.calls == 0

    with pytest.raises(ValueError, match=v2.MAX_USD_VARIABLE):
        v2.Reader(cache=tmp_path / "c.jsonl", max_usd=None).read(rows, corpus["corpus_root"])
    broke = v2.Reader(cache=tmp_path / "c.jsonl", max_usd=0.0, client_factory=FakeClient)
    with pytest.raises(RuntimeError, match="stopped early"):
        broke.read(rows, corpus["corpus_root"])

    reader = v2.Reader(cache=tmp_path / "c.jsonl", max_usd=1.0, client_factory=FakeClient)
    L, known = reader.read(rows, corpus["corpus_root"])
    assert known.tolist() == [True] and FakeClient.calls == 1
    assert L[0, 0] == pytest.approx(np.log(0.05 / 0.95))
    assert reader.spent == pytest.approx(v2.spent_usd(tmp_path / "c.jsonl")) and reader.spent > 0
    # A second read, and a reader that only reuses this cache, ask nothing.
    reader.read(rows, corpus["corpus_root"])
    reuse = v2.Reader(cache=tmp_path / "d.jsonl", reuse=[tmp_path / "c.jsonl"], max_usd=0.0)
    assert reuse.read(rows, corpus["corpus_root"])[1].tolist() == [True]
    assert FakeClient.calls == 1


# --------------------------------------------------------------------------- the arm


@pytest.mark.parametrize("family", ["logistic", "boosted"])
def test_the_arm_learns_from_the_models_answers_and_scores_every_row(tmp_path, family):
    train = _train(8000)  # about 120 sampled negatives, enough for the boosted leaves
    rows = _train(300, seed=1).drop(columns=["label", "sample_weight"])
    truth = _train(300, seed=1)["label"].to_numpy()
    cache = tmp_path / "answers.jsonl"
    # The "model" reads the outcome perfectly on training rows and on the first 200 scored rows.
    both = pd.concat([train, rows.assign(pr_number=rows["pr_number"] + 10_000).iloc[:200]])
    _write_answers(cache, both, np.r_[train["label"].to_numpy() == 1, truth[:200] == 1])
    rows["pr_number"] += 10_000
    config = v2.Config(family=family)
    arm = v2.ReworkRiskV2Arm(v2.Reader(cache=cache, max_usd=None, offline=True), config)
    fitted = arm.fit(train, _context())
    frame = arm.score(fitted, rows, _context())[v2.VARIANT]
    assert frame.index.equals(rows.index)
    assert np.isfinite(frame["score"]).all()
    assert frame["probability"].between(0, 1).all()
    answered = frame.iloc[:200]
    assert (
        answered["probability"][truth[:200] == 1].min()
        > answered["probability"][truth[:200] == 0].max()
    )
    # Rows with no answer fall back to the feature model: still ranked by the risky feature.
    rest = frame.iloc[200:]
    assert np.corrcoef(rest["score"], rows[FEATURES[0]].iloc[200:])[0, 1] > 0.5


def test_offline_the_arm_is_rehearsal_only_and_online_it_needs_a_cap(tmp_path, monkeypatch):
    monkeypatch.setenv(v2.CACHE_VARIABLE, str(tmp_path / "c.jsonl"))
    monkeypatch.setenv(v2.REUSE_VARIABLE, "")
    monkeypatch.delenv(v2.MAX_USD_VARIABLE, raising=False)
    monkeypatch.delenv(v2.OFFLINE_VARIABLE, raising=False)
    arm = v2.ReworkRiskV2Arm()
    assert arm.version == v2.ARM_VERSION == "rework-risk/0.2.0"
    with pytest.raises(ValueError, match=v2.MAX_USD_VARIABLE):
        arm.fit(_train(), _context())
    monkeypatch.setenv(v2.OFFLINE_VARIABLE, "1")
    # The runner refuses this version on the sealed slice (gate.score_once).
    assert v2.ReworkRiskV2Arm().version == REHEARSAL_VERSION == v2.OFFLINE_VERSION


def test_both_versions_are_registered_in_the_arm_5_role():
    arm = ARM_FACTORIES[v2.ARM_ID]()
    assert isinstance(arm, v2.ReworkRiskV2Arm)
    assert dict(arm.variants()) == {v2.VARIANT: "arm5"} and "arm5" in ROLES
    assert ARM_FACTORIES[rr.ARM_ID] is rr.ReworkRiskArm and rr.ARM_VERSION == "rework-risk/0.1.0"
    assert arm.expected_cost_usd(1000) == pytest.approx(1000 * arm.expected_usd_per_row)


def test_the_bootstrap_capture_equals_the_reference_capture():
    rng = np.random.default_rng(0)
    for _ in range(50):
        n = int(rng.integers(5, 200))
        y = (rng.random(n) < 0.2).astype(float)
        score = np.round(rng.random(n), int(rng.integers(1, 4)))  # ties included
        w = rng.choice([1.0, 7.5, 40.0], n)
        a, b = fast_capture(y, score, w), capture(y, score, w)
        assert (a is None and b is None) or a == pytest.approx(b)


def test_the_frozen_arm_has_not_changed():
    # Any change to the stacker, the sample, the feature model or arm 3's request needs a new
    # version. The frozen stacker reads the feature model's score and the stated probability.
    assert v2.FROZEN.identity() == {
        "family": "logistic",
        "inputs": ["feature_logit", "llm_logit"],
        "params": {"C": 1.0, "max_iter": 2000},
    }
    assert v2.frozen_sha256() == "f2830f71ba6d5ece63e274a41aae7d04e669323412a056c8ce24853e63156f6a"
