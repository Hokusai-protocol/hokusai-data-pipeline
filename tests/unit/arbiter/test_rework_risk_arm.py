# ruff: noqa: F811 - the corpus fixture is imported, then named as an argument
"""HOK-3028: arm 5, the outcome-trained model: its text views, sample, models and gate adapter."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest
import scipy.sparse as sp

from src.arbiter import baselines as bl
from src.arbiter import rework_risk_arm as rr
from src.arbiter import rework_text as rt
from src.arbiter.gate import ROLES, ArmContext
from src.arbiter.gate_arms import ARM_FACTORIES
from tests.unit.arbiter.test_jev_arm import corpus  # noqa: F401 - a fixture

FEATURES = ("feature.shape.loc_touched", "feature.shape.files_touched")


def _rows(c: dict[str, Any], numbers: tuple[int, ...] = (7,)) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "repo": c["repo"],
            "pr_number": list(numbers),
            "merge_sha": c["merge_sha"],
            "as_of": pd.Timestamp(c["as_of"]),
        }
    )


# --------------------------------------------------------------------------- text

STATE = {
    "change": {
        "title": "Bump y",
        "description": "Why.",
        "files": [{"path": "src/a.py", "kind": "source", "status": "modified"}],
        "diff": "=== src/a.py\n+y = one\n-y = zero\n context",
    }
}


def test_texts_split_the_shared_state_into_prose_paths_and_changed_lines():
    assert rt.texts(STATE) == {
        "prose": "Bump y\nWhy.",
        "paths": "src/a.py kind_source status_modified",
        "added": "y = one",
        "removed": "y = zero",
    }
    unknown = {"change": {"title": None, "description": None, "files": [], "diff": ""}}
    assert set(rt.texts(unknown).values()) == {"", "\n"}


def test_hashed_counts_are_fixed_and_keep_the_blocks_apart():
    matrix = rt.hashed([STATE, STATE])
    assert matrix.shape == (2, rt.WIDTH)
    assert (matrix[0] != matrix[1]).nnz == 0
    slices = rt.block_slices()
    # "bump", "why" and the pair "bump why"; "one" added; "zero" removed.
    assert matrix[0, slices["prose"]].sum() == 3
    assert matrix[0, slices["added"]].sum() == 1
    assert matrix[0, slices["removed"]].sum() == 1
    # src, a, py, kind_source, status_modified.
    assert matrix[0, slices["paths"]].sum() == 5


def test_rows_are_read_once_and_only_hashed_counts_are_stored(corpus, tmp_path, monkeypatch):
    cache_file = tmp_path / "cache" / "hashed.sqlite"
    kwargs = {"corpus_root": corpus["corpus_root"], "workers": 1}
    first, known = rt.hash_rows(_rows(corpus), cache=rt.TextCache(cache_file), **kwargs)
    assert known.tolist() == [True]
    assert first.shape == (1, rt.WIDTH)
    assert first[0, rt.block_slices()["prose"]].sum() > 0

    def fail(**_: Any) -> None:
        raise AssertionError("the state was built a second time")

    monkeypatch.setattr(rt.js, "state_for_row", fail)
    again, _ = rt.hash_rows(_rows(corpus), cache=rt.TextCache(cache_file), **kwargs)
    assert (first != again).nnz == 0
    assert b"Bumps y" not in cache_file.read_bytes()
    assert cache_file.stat().st_mode & 0o077 == 0


def test_a_row_without_a_state_is_marked_and_is_not_tried_again(corpus, tmp_path, monkeypatch):
    cache = rt.TextCache(tmp_path / "hashed.sqlite")
    kwargs = {"corpus_root": corpus["corpus_root"], "workers": 1}
    matrix, known = rt.hash_rows(_rows(corpus, (7, 8)), cache=cache, **kwargs)
    assert known.tolist() == [True, False]  # PR 8 is not in the frozen feature rows
    assert matrix[1].nnz == 0
    monkeypatch.setattr(rt.js, "base_shas", lambda *a, **k: pytest.fail("looked up again"))
    again, known = rt.hash_rows(_rows(corpus, (7, 8)), cache=cache, **kwargs)
    assert known.tolist() == [True, False]
    assert (matrix != again).nnz == 0


# --------------------------------------------------------------------------- sample


def _train(repos: int = 4, n: int = 600, rate: float = 0.05, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    total = repos * n
    label = (rng.random(total) < rate).astype(int)
    return pd.DataFrame(
        {
            "repo": np.repeat([f"acme/r{i}" for i in range(repos)], n),
            "pr_number": np.tile(np.arange(n), repos),
            "merge_sha": [f"{i:040x}" for i in range(total)],
            "as_of": pd.Timestamp("2025-06-01", tz="UTC"),
            FEATURES[0]: rng.lognormal(3, 1, total) * (1 + label),
            FEATURES[1]: rng.integers(1, 20, total).astype(float),
            "label": label,
            "sample_weight": 1.0,
        }
    )


def test_the_text_sample_is_every_positive_and_a_fixed_share_of_negatives():
    train = _train()
    sample = rr.text_sample(train)
    taken = train.iloc[sample]
    assert taken["label"].sum() == train["label"].sum()
    for _, group in taken.groupby("repo"):
        positives = int(group["label"].sum())
        assert (group["label"] == 0).sum() == rr.NEGATIVES_PER_POSITIVE * positives
    shuffled = train.sample(frac=1.0, random_state=1)
    again = shuffled.iloc[rr.text_sample(shuffled)]
    assert set(zip(again["repo"], again["pr_number"], strict=True)) == set(
        zip(taken["repo"], taken["pr_number"], strict=True)
    )


def test_sample_weights_restore_each_repos_negative_count():
    train = _train()
    sample = rr.text_sample(train)
    weight = rr.sample_weights(train, sample)
    taken = train.iloc[sample].assign(weight=weight)
    assert (taken.loc[taken["label"] == 1, "weight"] == 1.0).all()
    for repo, group in taken[taken["label"] == 0].groupby("repo"):
        expected = ((train["repo"] == repo) & (train["label"] == 0)).sum()
        assert group["weight"].sum() == pytest.approx(expected)


# --------------------------------------------------------------------------- the adapter


class _SignalArm(rr.ReworkRiskArm):
    """Arm 5 with hashed text that carries a second signal, in place of the corpus."""

    def __init__(self, signal: dict[tuple[str, int], bool], known: bool = True) -> None:
        super().__init__()
        self._signal = signal
        self._known = known

    def _text(self, rows: pd.DataFrame, context: Any) -> tuple[sp.csr_matrix, np.ndarray]:
        keys = list(zip(rows["repo"], rows["pr_number"], strict=True))
        # Every row says "change"; a row with the signal also says "risky" among its added lines.
        column = rt.block_slices()["added"].start
        matrix = sp.lil_matrix((len(rows), rt.WIDTH), dtype=np.float32)
        matrix[:, 0] = 1.0
        for i, key in enumerate(keys):
            if self._signal[key]:
                matrix[i, column] = 1.0
        return matrix.tocsr(), np.full(len(rows), self._known)


def _signal(frame: pd.DataFrame, labels: np.ndarray, seed: int) -> dict[tuple[str, int], bool]:
    """A word that appears in 70% of positives and 10% of negatives."""
    draw = np.random.default_rng(seed).random(len(frame))
    keys = zip(frame["repo"], frame["pr_number"], strict=True)
    return dict(zip(keys, (draw < np.where(labels == 1, 0.7, 0.1)).tolist(), strict=True))


def test_arm_5_is_registered_in_the_arm_5_role_with_a_frozen_version():
    arm = ARM_FACTORIES[rr.ARM_ID]()
    assert dict(arm.variants()) == {rr.VARIANT: "arm5"}
    assert "arm5" in ROLES
    assert arm.version == rr.ARM_VERSION == "rework-risk/0.1.0"


def test_the_feature_model_uses_arm_2s_settings():
    assert dict(rr.FEATURE_PARAMS) == bl.GBM_PARAMS


def test_the_frozen_hyperparameters_have_not_moved():
    # Changing anything that decides arm 5's score needs a new ARM_VERSION and a new hash here.
    assert rr.frozen_sha256() == "c3c5717c8ace8ae4e0971831b9a4dff004a3c57e09751eb22656ce930ce8d12e"


def test_arm_5_scores_every_row_and_uses_the_text():
    train = _train(seed=0)
    evaluation = _train(repos=1, n=1500, seed=5).assign(repo="acme/held-out")
    labels = evaluation.pop("label").to_numpy()
    evaluation = evaluation.drop(columns="sample_weight")
    signal = _signal(train, train["label"].to_numpy(), 1) | _signal(evaluation, labels, 2)
    context = ArmContext(feature_columns=FEATURES, categories={}, content_root="unused")

    arm = _SignalArm(signal)
    fitted = arm.fit(train, context)
    frame = arm.score(fitted, evaluation, context)[rr.VARIANT]

    assert list(frame.index) == list(evaluation.index)
    assert frame["score"].notna().all()
    assert frame["probability"].between(0, 1).all()
    # The probability is a monotone function of the score, so both rank the same way.
    assert (frame["score"].rank() == frame["probability"].rank()).all()
    assert fitted.calibrator.coef_[0][0] > 0
    features_only = fitted.features.predict_proba(evaluation[list(FEATURES)].to_numpy())[:, 1]
    assert bl.auc(labels, frame["score"].to_numpy()) > bl.auc(labels, features_only) + 0.05
    assert abs(frame["probability"].mean() - labels.mean()) < 0.03


def test_a_row_with_no_state_still_gets_a_score():
    train = _train(seed=0)
    signal = _signal(train, train["label"].to_numpy(), 1)
    context = ArmContext(feature_columns=FEATURES, categories={}, content_root="unused")
    arm = _SignalArm(signal)
    fitted = arm.fit(train, context)
    rows = train.drop(columns=["label", "sample_weight"]).head(5)
    frame = _SignalArm(signal, known=False).score(fitted, rows, context)[rr.VARIANT]
    assert frame["score"].notna().all()
    X = rows[list(FEATURES)].to_numpy()
    parts = fitted.components(X, sp.csr_matrix((5, rt.WIDTH), dtype=np.float32), np.zeros(5, bool))
    assert (parts[:, 1] == fitted.text.fallback).all()


def test_arm_5_needs_the_content_root_and_two_training_repos():
    train = _train(repos=1)
    context = ArmContext(feature_columns=FEATURES, categories={})
    with pytest.raises(ValueError, match="content-root"):
        rr.ReworkRiskArm().fit(train, context)
    with pytest.raises(ValueError, match="two repos"):
        _SignalArm(_signal(train, train["label"].to_numpy(), 1)).fit(train, context)
