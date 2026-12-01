# ruff: noqa: ANN101, ANN102, N806 - self and cls need no annotation; X is the usual matrix name
"""Rework Risk arm 5: the outcome-trained model (HOK-3028).

Arm 5 reads what arm 4 (Jev) reads, the ``feature.*`` columns and the PR's
title, description and diff as at merge, and differs from it in one way: it is
trained on outcome labels.

Three fitted parts, all on the gate's training rows (development repos only):

* **Feature model**: gradient boosting on the ``feature.*`` columns, on every
  training row. Same inputs and hyperparameters as arm 2's JIT GBM.
* **Text model**: logistic regression on hashed word counts of the merge-time
  state (``rework_text``). Building states is the slow step, so it is fitted on
  every training positive and a fixed number of negatives per positive from
  each repo, weighted so the sample stands for all rows.
* **Calibrator**: the ranking score is the plain mean of the two models'
  log-odds. A one-input logistic regression turns it into a probability. Its
  inputs for the training rows are cross-fitted by repo, so each row is scored
  by models that never saw its repo, which is how the arm is used on the
  evaluation slice. Nothing is calibrated on evaluation rows.

Every hyperparameter below is fixed. They were chosen on development repos
only, by leave-repo-out folds with a time split (pre-registration §4); see
``docs/arbiter/hok-3028-arm-5.md``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import scipy.sparse as sp
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.feature_extraction.text import TfidfTransformer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold
from sklearn.preprocessing import normalize

from src.arbiter import rework_text as rt
from src.arbiter.baselines import _numeric

ARM_ID = "hok-3028-rework-risk"
ARM_VERSION = "rework-risk/0.1.0"
VARIANT = "rework_risk"

# The feature model: arm 2's JIT GBM settings, copied so that a change there cannot move arm 5.
FEATURE_PARAMS: Mapping[str, Any] = {
    "max_iter": 300,
    "learning_rate": 0.05,
    "early_stopping": True,
    "validation_fraction": 0.1,
    "random_state": 0,
}
TEXT_PARAMS: Mapping[str, Any] = {"C": 0.3, "max_iter": 300, "solver": "liblinear"}
TFIDF_PARAMS: Mapping[str, Any] = {"sublinear_tf": True}
CALIBRATOR_PARAMS: Mapping[str, Any] = {"C": 1.0, "max_iter": 2000}
NEGATIVES_PER_POSITIVE = 5
SAMPLE_SEED = 20261130
CROSS_FIT_FOLDS = 4
LOGIT_CLIP = 1e-6


def frozen_sha256() -> str:
    """Hash everything that decides arm 5's score. Pinned in the tests."""
    content = {
        "arm_version": ARM_VERSION,
        "feature_params": dict(FEATURE_PARAMS),
        "text_params": dict(TEXT_PARAMS),
        "tfidf_params": dict(TFIDF_PARAMS),
        "calibrator_params": dict(CALIBRATOR_PARAMS),
        "negatives_per_positive": NEGATIVES_PER_POSITIVE,
        "sample_seed": SAMPLE_SEED,
        "cross_fit_folds": CROSS_FIT_FOLDS,
        "text": rt.frozen_identity(),
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


# --------------------------------------------------------------------------- training sample


def text_sample(train: pd.DataFrame) -> np.ndarray:
    """Return the positions of the training rows whose text is read.

    Every positive, and ``NEGATIVES_PER_POSITIVE`` negatives per positive in each
    repo. Negatives are taken in the order of ``sha256(seed, repo, pr_number)``,
    so the sample depends only on the seed and the rows' identity.
    """
    label = train["label"].to_numpy()
    order = np.array(
        [
            hashlib.sha256(f"{SAMPLE_SEED}\x00{repo}\x00{int(number)}".encode()).hexdigest()
            for repo, number in zip(train["repo"], train["pr_number"], strict=True)
        ]
    )
    keep = label == 1
    repo = train["repo"].to_numpy()
    for name in np.unique(repo):
        negatives = np.flatnonzero((repo == name) & (label == 0))
        quota = NEGATIVES_PER_POSITIVE * int(((repo == name) & (label == 1)).sum())
        keep[negatives[np.argsort(order[negatives], kind="stable")[:quota]]] = True
    return np.flatnonzero(keep)


def sample_weights(train: pd.DataFrame, sample: np.ndarray) -> np.ndarray:
    """Return weights under which the sampled negatives stand for all of their repo's negatives."""
    label = train["label"].to_numpy()
    repo = train["repo"].to_numpy()
    weight = train["sample_weight"].to_numpy(dtype=float)[sample]
    chosen = np.zeros(len(train), dtype=bool)
    chosen[sample] = True
    for name in np.unique(repo[sample]):
        negatives = (repo == name) & (label == 0)
        taken = negatives & chosen
        if taken.any():
            weight[taken[sample]] *= negatives.sum() / taken.sum()
    return weight


# --------------------------------------------------------------------------- the three models


def _logit(p: np.ndarray) -> np.ndarray:
    p = np.clip(p, LOGIT_CLIP, 1 - LOGIT_CLIP)
    return np.log(p / (1 - p))


def _fit_features(X: np.ndarray, y: np.ndarray, w: np.ndarray) -> HistGradientBoostingClassifier:
    return HistGradientBoostingClassifier(**FEATURE_PARAMS).fit(X, y, sample_weight=w)


def _text_matrix(H: sp.csr_matrix, tfidf: Mapping[str, TfidfTransformer]) -> sp.csr_matrix:
    """Weight each block's counts, scale each block's row to unit length, and join the blocks."""
    slices = rt.block_slices()
    blocks = [normalize(tfidf[name].transform(H[:, slices[name]])) for name in rt.BLOCKS]
    return sp.hstack(blocks, format="csr")


@dataclass
class TextModel:
    """Hashed word counts into logistic regression. A row with no state gets ``fallback``."""

    tfidf: Mapping[str, TfidfTransformer]
    model: LogisticRegression
    fallback: float

    @classmethod
    def fit(cls, H: sp.csr_matrix, known: np.ndarray, y: np.ndarray, w: np.ndarray) -> TextModel:
        H, y, w = H[known], y[known], w[known]
        slices = rt.block_slices()
        tfidf = {
            name: TfidfTransformer(**TFIDF_PARAMS).fit(H[:, slices[name]]) for name in rt.BLOCKS
        }
        matrix = _text_matrix(H, tfidf)
        model = LogisticRegression(**TEXT_PARAMS).fit(matrix, y, sample_weight=w)
        # The weighted median of the training scores, as arm 4 does for rows it cannot score.
        scores = model.decision_function(matrix)
        order = np.argsort(scores)
        cumulative = np.cumsum(w[order])
        fallback = float(scores[order][np.searchsorted(cumulative, cumulative[-1] / 2)])
        return cls(tfidf, model, fallback)

    def logit(self, H: sp.csr_matrix, known: np.ndarray) -> np.ndarray:
        out = np.full(H.shape[0], self.fallback)
        if known.any():
            out[known] = self.model.decision_function(_text_matrix(H[known], self.tfidf))
        return out


@dataclass
class Fitted:
    """Arm 5 after ``fit``: the two models, the calibrator and the columns they read."""

    columns: tuple[str, ...]
    features: HistGradientBoostingClassifier
    text: TextModel
    calibrator: LogisticRegression

    def components(self, X: np.ndarray, H: sp.csr_matrix, known: np.ndarray) -> np.ndarray:
        """Return the two log-odds whose mean is the score: feature model, text model."""
        return np.column_stack(
            [_logit(self.features.predict_proba(X)[:, 1]), self.text.logit(H, known)]
        )


def fit_models(
    X: np.ndarray,
    y: np.ndarray,
    w: np.ndarray,
    repo: np.ndarray,
    sample: np.ndarray,
    H: sp.csr_matrix,
    known: np.ndarray,
    sample_w: np.ndarray,
    columns: tuple[str, ...] = (),
) -> Fitted:
    """Fit the feature model, the text model and the cross-fitted calibrator.

    ``X``, ``y``, ``w`` and ``repo`` cover every training row. ``sample`` holds
    the positions of the rows with hashed text ``H`` (``known`` where a state
    exists) and weights ``sample_w``.
    """
    groups = repo[sample]
    folds = min(CROSS_FIT_FOLDS, len(np.unique(groups)))
    if folds < 2:
        raise ValueError("Arm 5 needs training rows from at least two repos")
    held = np.zeros((len(sample), 2))
    for fit_part, held_part in GroupKFold(n_splits=folds).split(sample, groups=groups):
        held_repos = np.unique(groups[held_part])
        rest = ~np.isin(repo, held_repos)
        features = _fit_features(X[rest], y[rest], w[rest])
        text = TextModel.fit(H[fit_part], known[fit_part], y[sample][fit_part], sample_w[fit_part])
        held[held_part, 0] = _logit(features.predict_proba(X[sample][held_part])[:, 1])
        held[held_part, 1] = text.logit(H[held_part], known[held_part])
    calibrator = LogisticRegression(**CALIBRATOR_PARAMS).fit(
        held.mean(axis=1, keepdims=True), y[sample], sample_weight=sample_w
    )
    return Fitted(
        columns=columns,
        features=_fit_features(X, y, w),
        text=TextModel.fit(H, known, y[sample], sample_w),
        calibrator=calibrator,
    )


# --------------------------------------------------------------------------- the gate


class ReworkRiskArm:
    """Gate adapter for arm 5.

    Needs the runner's ``--content-root`` (the corpus root: clones, the private
    evidence capture and the frozen feature rows). Hashed text is kept in
    ``HOK3028_ARM5_CACHE``, so a run that stops is resumed by running the gate
    again.
    """

    arm_id = ARM_ID
    version = ARM_VERSION

    def __init__(self, cache: rt.TextCache | None = None) -> None:
        self._cache = cache

    def variants(self) -> Mapping[str, str]:
        """Return the one variant, in the arm-5 role."""
        return {VARIANT: "arm5"}

    def _text(self, rows: pd.DataFrame, context: Any) -> tuple[sp.csr_matrix, np.ndarray]:
        if context.content_root is None:
            raise ValueError(f"{ARM_ID} needs --content-root")
        return rt.hash_rows(rows, corpus_root=Path(context.content_root), cache=self._cache)

    def fit(self, train: pd.DataFrame, context: Any) -> Fitted:
        """Fit on the gate's training rows. Only the sampled rows' text is read."""
        columns = tuple(context.feature_columns)
        X = _numeric(train[list(columns)], context.categories).to_numpy()
        sample = text_sample(train)
        H, known = self._text(train.iloc[sample], context)
        return fit_models(
            X,
            train["label"].to_numpy(),
            train["sample_weight"].to_numpy(dtype=float),
            train["repo"].to_numpy(),
            sample,
            H,
            known,
            sample_weights(train, sample),
            columns,
        )

    def score(self, fitted: Fitted, rows: pd.DataFrame, context: Any) -> Mapping[str, pd.DataFrame]:
        """Score every row. ``score`` is the mean log-odds; ``probability`` is it calibrated."""
        X = _numeric(rows[list(fitted.columns)], context.categories).to_numpy()
        H, known = self._text(rows, context)
        score = fitted.components(X, H, known).mean(axis=1)
        probability = fitted.calibrator.predict_proba(score[:, None])[:, 1]
        frame = pd.DataFrame({"score": score, "probability": probability}, index=rows.index)
        return {VARIANT: frame}
