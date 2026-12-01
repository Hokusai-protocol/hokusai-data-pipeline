# ruff: noqa: ANN101, ANN102, N806 - self and cls need no annotation; X is the usual matrix name
"""Rework Risk arm 5, version 0.2.0: outcome training on a frontier model's reading (HOK-3028).

Version 0.1.0 (``rework_risk_arm``) reads the merge-time text as hashed word
counts. This version reads it through arm 3's frontier chat model instead: the
same redaction, the same ``jev-state`` construction, the same prompt and the
same model (``llm_arm``). The model's stated probability becomes an input, next
to the frozen ``feature.*`` columns, of a model fitted on outcome labels. Its 14
answers were tried as inputs too and are not used by the frozen stacker.

Fitted parts, all on the gate's training rows (development repos only):

* **Feature model**: arm 2's gradient boosting on the ``feature.*`` columns, on
  every training row.
* **Stacker**: a logistic regression on the feature model's log-odds and the
  log-odds of the stated probability, fitted on a sample of the training rows, because every sampled
  row costs one model request: every positive and a fixed random share of the
  negatives, weighted back to the population. Its ``feature.*`` input for those
  rows is cross-fitted by repo, so it is fitted on what it will see at scoring.
* **Fallback**: a one-input logistic regression on the feature model's log-odds,
  for a row the frontier model could not answer.

Scoring needs one model request for every row not yet in a cache. Spend is
capped by ``HOK3028_V2_MAX_USD``; when the cap stops a run the arm raises
instead of returning part of the rows, and a rerun resumes from the cache.

Requests hold raw PR text, so nothing here logs or stores them. The cache holds
the model's answers and names repos: keep it outside git.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold

from src.arbiter import jev_questions as jq
from src.arbiter import llm_arm as la
from src.arbiter import llm_batch
from src.arbiter.baselines import _numeric

ARM_ID = "hok-3028-rework-risk-v2"
ARM_VERSION = "rework-risk/0.2.0"
VARIANT = "rework_risk_v2"
# gate.REHEARSAL_VERSION, copied: gate_arms imports this module, and gate must not depend on it.
OFFLINE_VERSION = "rehearsal-only"

MAX_USD_VARIABLE = "HOK3028_V2_MAX_USD"
CACHE_VARIABLE = "HOK3028_V2_CACHE"
REUSE_VARIABLE = "HOK3028_V2_REUSE"
OFFLINE_VARIABLE = "HOK3028_V2_OFFLINE"
BATCH_VARIABLE = "HOK3028_V2_BATCH"
DEFAULT_CACHE = "~/.hokusai-private/hok-3028-arm5-v2/llm-scores.jsonl"
# Arm 3's caches hold answers to the same request, so they are read and never written.
DEFAULT_REUSE = (
    "~/.hokusai-private/hok-3027/dev-scores.jsonl",
    "~/.hokusai-private/hok-3027/gate-scores.jsonl",
)

# The stacker's training sample: every positive, and the negatives whose hash falls below this
# share. The hash is arm 3's (same seed), so the rows arm 3 answered on development are reused.
NEGATIVE_FRACTION = 0.025
SAMPLE_SEED = la.SAMPLE_SEED

# The feature model: arm 2's JIT GBM settings, copied so that a change there cannot move arm 5.
FEATURE_PARAMS: Mapping[str, Any] = {
    "max_iter": 300,
    "learning_rate": 0.05,
    "early_stopping": True,
    "validation_fraction": 0.1,
    "random_state": 0,
}
CROSS_FIT_FOLDS = 4
PROBABILITY_CLIP = 5e-4
LOGIT_CLIP = 1e-6


@dataclass(frozen=True)
class Config:
    """What the stacker is and what it reads. The frozen arm uses :data:`FROZEN`."""

    family: str = "logistic"  # "logistic" or "boosted"
    inputs: tuple[str, ...] = ("feature_logit", "llm_logit", "llm_composite", "llm_answers")
    logistic: Mapping[str, Any] = field(default_factory=lambda: {"C": 1.0, "max_iter": 2000})
    boosted: Mapping[str, Any] = field(
        default_factory=lambda: {
            "max_iter": 200,
            "learning_rate": 0.05,
            "max_leaf_nodes": 8,
            "min_samples_leaf": 40,
            "early_stopping": False,
            "random_state": 0,
        }
    )

    def identity(self) -> dict[str, Any]:
        """Return the settings that decide the score."""
        own = self.logistic if self.family == "logistic" else self.boosted
        return {"family": self.family, "inputs": list(self.inputs), "params": dict(own)}


# Frozen 2026-11-30. Selected on macro top-decile capture over leave-repo-out development
# folds with a time split, among six stackers in two families (docs/arbiter/hok-3028-arm-5-v2.md).
# The stacker reads the feature model's log-odds and the log-odds of the frontier model's
# stated probability. The 14 answers are still requested, because the request is arm 3's and
# is not changed, but the frozen stacker does not read them: they added nothing.
FROZEN = Config(family="logistic", inputs=("feature_logit", "llm_logit"))


def frozen_sha256() -> str:
    """Hash everything that decides arm 5's score. Pinned in the tests."""
    content = {
        "arm_version": ARM_VERSION,
        "frontier_model_sha256": la.frozen_sha256(),
        "feature_params": dict(FEATURE_PARAMS),
        "stacker": FROZEN.identity(),
        "negative_fraction": NEGATIVE_FRACTION,
        "sample_seed": SAMPLE_SEED,
        "cross_fit_folds": CROSS_FIT_FOLDS,
        "probability_clip": PROBABILITY_CLIP,
        "llm_columns": list(LLM_COLUMNS),
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


# --------------------------------------------------------------------------- the model's outputs


def _logit(p: np.ndarray | float, clip: float = LOGIT_CLIP) -> np.ndarray:
    p = np.clip(p, clip, 1 - clip)
    return np.log(p / (1 - p))


def llm_features(raw: Mapping[str, Any]) -> dict[str, float]:
    """One answer as numbers: the stated probability's log-odds, the composite, the 14 answers.

    A yes/no question gives its probability, a level question its level scaled
    to [0, 1], and a choice one 0/1 column per option.
    """
    s = la.scores(raw)
    out = {
        "llm.logit": float(_logit(s["probability"], PROBABILITY_CLIP)),
        "llm.composite": s["composite"],
    }
    for name, question in jq.QUESTIONS.items():
        value = raw[name]
        if question["type"] == "noul":
            out[f"llm.{name}"] = la._percent(value, name)
        elif question["type"] == "score":
            out[f"llm.{name}"] = float(value) / (len(question["criteria"]) - 1)
        else:
            for option in question["criteria"]:
                out[f"llm.{name}={option}"] = float(value == option)
    return out


def _llm_columns() -> tuple[str, ...]:
    columns = ["llm.logit", "llm.composite"]
    for name, question in jq.QUESTIONS.items():
        if question["type"] == "choice":
            columns += [f"llm.{name}={option}" for option in question["criteria"]]
        else:
            columns.append(f"llm.{name}")
    return tuple(columns)


LLM_COLUMNS = _llm_columns()
_INPUT_COLUMNS = {
    "llm_logit": (0,),
    "llm_composite": (1,),
    "llm_answers": tuple(range(2, len(LLM_COLUMNS))),
}


def read_answers(caches: Sequence[Path]) -> dict[tuple[str, int], np.ndarray | None]:
    """Return each cached row's features, or None for a row recorded as unanswerable.

    An answer wins over an error for the same row, whichever cache holds it.
    """
    found: dict[tuple[str, int], np.ndarray | None] = {}
    for cache in caches:
        if not cache.exists():
            continue
        with open(cache) as f:
            for line in f:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a line cut short by a crash
                if not la.is_current(record):
                    continue
                key = (record["repo"], int(record["pr_number"]))
                if "answers" in record:
                    features = llm_features(record["answers"])
                    found[key] = np.array([features[c] for c in LLM_COLUMNS])
                elif "error" in record:
                    found.setdefault(key, None)
    return found


def spent_usd(cache: Path) -> float:
    """Return what every request recorded in ``cache`` cost, answered or not."""
    total = 0.0
    if cache.exists():
        with open(cache) as f:
            for line in f:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                total += llm_batch.cost_usd(record)  # batch records are billed at half
    return total


class Reader:
    """Gets the frontier model's answers for rows: from the caches, else by asking, under a cap.

    ``max_usd`` covers every request this reader makes, across ``fit`` and
    ``score``. Offline, nothing is asked and uncached rows come back unknown.
    """

    def __init__(
        self,
        *,
        cache: Path,
        reuse: Sequence[Path] = (),
        max_usd: float | None,
        offline: bool = False,
        batch: bool = False,
        client_factory: Callable[[], Any] = la.LlmClient,
    ) -> None:
        self.cache = cache
        self.reuse = tuple(reuse)
        self.max_usd = max_usd
        self.offline = offline
        self.batch = batch
        self.client_factory = client_factory
        self.spent = 0.0

    def read(self, rows: pd.DataFrame, corpus_root: Path) -> tuple[np.ndarray, np.ndarray]:
        """Return the rows' features (NaN where unknown) and which rows have an answer."""
        keys = list(zip(rows["repo"], rows["pr_number"].astype(int), strict=True))
        found = read_answers([*self.reuse, self.cache])
        missing = np.array([key not in found for key in keys], dtype=bool)
        if missing.any() and not self.offline:
            if self.max_usd is None:
                raise ValueError(f"Set {MAX_USD_VARIABLE}: the most this arm may spend on requests")
            ask = llm_batch.run if self.batch else la.run
            stats = ask(
                rows[missing],
                corpus_root=corpus_root,
                cache=self.cache,
                max_usd=max(self.max_usd - self.spent, 0.0),
                client_factory=self.client_factory,
            )
            self.spent += stats["usd"]
            settled = stats["scored"] + stats["unscorable"]
            if stats["stopped"] or settled < stats["to_score"]:
                # Part of the rows is not the arm's answer. The cache keeps what is done.
                raise RuntimeError(f"{ARM_ID} stopped early ({stats['stopped']}); run it again")
            found = read_answers([*self.reuse, self.cache])
        L = np.full((len(rows), len(LLM_COLUMNS)), np.nan)
        known = np.zeros(len(rows), dtype=bool)
        for i, key in enumerate(keys):
            features = found.get(key)
            if features is not None:
                L[i] = features
                known[i] = True
        return L, known


# --------------------------------------------------------------------------- training sample


def sample_order(repo: Sequence[str], pr_number: Sequence[int]) -> np.ndarray:
    """Return each row's place in [0, 1) in arm 3's hash order (``llm_arm.sample_rows``)."""
    return np.array(
        [
            int(hashlib.sha256(f"{SAMPLE_SEED}\x00{r}\x00{int(n)}".encode()).hexdigest()[:13], 16)
            / 16**13
            for r, n in zip(repo, pr_number, strict=True)
        ]
    )


def training_sample(train: pd.DataFrame) -> np.ndarray:
    """Return the positions of the training rows the frontier model reads.

    Every positive, and the negatives whose hash order is below
    ``NEGATIVE_FRACTION``. A row is in or out by its identity alone, so a
    larger or later training set never drops a row that was already answered.
    Dependency-bot PRs are left out, as in arm 3: they are outside the primary
    analysis.
    """
    keep = (train["label"].to_numpy() == 1) | (
        sample_order(train["repo"], train["pr_number"]) < NEGATIVE_FRACTION
    )
    if la.BOT_COLUMN in train:
        keep &= (train[la.BOT_COLUMN] != True).to_numpy()  # noqa: E712 - None means unknown
    return np.flatnonzero(keep)


def sample_weights(train: pd.DataFrame, sample: np.ndarray) -> np.ndarray:
    """Return weights under which the sampled negatives stand for all of their repo's negatives."""
    label = train["label"].to_numpy()
    repo = train["repo"].to_numpy()
    eligible = np.ones(len(train), dtype=bool)
    if la.BOT_COLUMN in train:
        eligible = (train[la.BOT_COLUMN] != True).to_numpy()  # noqa: E712
    weight = train["sample_weight"].to_numpy(dtype=float)[sample]
    chosen = np.zeros(len(train), dtype=bool)
    chosen[sample] = True
    for name in np.unique(repo[sample]):
        negatives = (repo == name) & (label == 0) & eligible
        taken = negatives & chosen
        if taken.any():
            weight[taken[sample]] *= negatives.sum() / taken.sum()
    return weight


# --------------------------------------------------------------------------- the fitted parts


def _fit_features(X: np.ndarray, y: np.ndarray, w: np.ndarray) -> HistGradientBoostingClassifier:
    return HistGradientBoostingClassifier(**FEATURE_PARAMS).fit(X, y, sample_weight=w)


@dataclass
class Logistic:
    """A weighted logistic regression on standardized columns."""

    mean: np.ndarray
    std: np.ndarray
    model: LogisticRegression

    @classmethod
    def fit(
        cls, X: np.ndarray, y: np.ndarray, w: np.ndarray, params: Mapping[str, Any]
    ) -> Logistic:
        mean, std = X.mean(axis=0), X.std(axis=0)
        std = np.where(std > 0, std, 1.0)
        model = LogisticRegression(**params).fit((X - mean) / std, y, sample_weight=w / w.mean())
        return cls(mean, std, model)

    def log_odds(self, X: np.ndarray) -> np.ndarray:
        return self.model.decision_function((X - self.mean) / self.std)


@dataclass
class Boosted:
    """Gradient boosting, then a one-input logistic regression fitted on held-out predictions."""

    model: HistGradientBoostingClassifier
    calibrator: Logistic

    @classmethod
    def fit(
        cls,
        X: np.ndarray,
        y: np.ndarray,
        w: np.ndarray,
        groups: np.ndarray,
        params: Mapping[str, Any],
    ) -> Boosted:
        held = np.zeros(len(y))
        folds = GroupKFold(n_splits=min(CROSS_FIT_FOLDS, len(np.unique(groups))))
        for fit_part, held_part in folds.split(X, groups=groups):
            part = HistGradientBoostingClassifier(**params).fit(
                X[fit_part], y[fit_part], sample_weight=w[fit_part]
            )
            held[held_part] = _logit(part.predict_proba(X[held_part])[:, 1])
        calibrator = Logistic.fit(held[:, None], y, w, {"C": 1.0, "max_iter": 2000})
        return cls(HistGradientBoostingClassifier(**params).fit(X, y, sample_weight=w), calibrator)

    def log_odds(self, X: np.ndarray) -> np.ndarray:
        return self.calibrator.log_odds(_logit(self.model.predict_proba(X)[:, 1])[:, None])


def design(config: Config, feature_logit: np.ndarray, X: np.ndarray, L: np.ndarray) -> np.ndarray:
    """Return the stacker's input columns for rows with an answer."""
    parts = []
    for name in config.inputs:
        if name == "feature_logit":
            parts.append(feature_logit[:, None])
        elif name == "features":
            parts.append(X)
        else:
            parts.append(L[:, _INPUT_COLUMNS[name]])
    return np.column_stack(parts)


@dataclass
class Fitted:
    """Arm 5 v2 after ``fit``."""

    columns: tuple[str, ...]
    config: Config
    features: HistGradientBoostingClassifier
    stacker: Logistic | Boosted
    fallback: Logistic

    def log_odds(self, X: np.ndarray, L: np.ndarray, known: np.ndarray) -> np.ndarray:
        """Return every row's log-odds: the stacker's, or the fallback's where no answer exists."""
        feature_logit = _logit(self.features.predict_proba(X)[:, 1])
        out = self.fallback.log_odds(feature_logit[:, None])
        if known.any():
            out[known] = self.stacker.log_odds(
                design(self.config, feature_logit[known], X[known], L[known])
            )
        return out


def cross_fit_feature_logit(
    X: np.ndarray, y: np.ndarray, w: np.ndarray, repo: np.ndarray, sample: np.ndarray
) -> np.ndarray:
    """Return the feature model's log-odds for the sampled rows, from models blind to their repo."""
    groups = repo[sample]
    folds = min(CROSS_FIT_FOLDS, len(np.unique(groups)))
    if folds < 2:
        raise ValueError("Arm 5 needs training rows from at least two repos")
    held = np.zeros(len(sample))
    for _, held_part in GroupKFold(n_splits=folds).split(sample, groups=groups):
        rest = ~np.isin(repo, np.unique(groups[held_part]))
        model = _fit_features(X[rest], y[rest], w[rest])
        held[held_part] = _logit(model.predict_proba(X[sample[held_part]])[:, 1])
    return held


def fit_stacker(
    config: Config,
    feature_logit: np.ndarray,
    X: np.ndarray,
    L: np.ndarray,
    y: np.ndarray,
    w: np.ndarray,
    groups: np.ndarray,
) -> Logistic | Boosted:
    """Fit the stacker on sampled rows that have an answer."""
    D = design(config, feature_logit, X, L)
    if config.family == "logistic":
        return Logistic.fit(D, y, w, config.logistic)
    if config.family == "boosted":
        return Boosted.fit(D, y, w, groups, config.boosted)
    raise ValueError(f"Unknown stacker family {config.family!r}")


# --------------------------------------------------------------------------- the gate


def _paths(value: str) -> tuple[Path, ...]:
    return tuple(Path(p).expanduser() for p in value.split(os.pathsep) if p)


class ReworkRiskV2Arm:
    """Gate adapter for arm 5, version 0.2.0.

    Needs the runner's ``--content-root`` (the corpus root), ``ANTHROPIC_API_KEY``
    and ``HOK3028_V2_MAX_USD``: there is no default spend. Answers go to
    ``HOK3028_V2_CACHE``; arm 3's caches (``HOK3028_V2_REUSE``) are read first.

    ``HOK3028_V2_BATCH=1`` asks through the Message Batches API: the same request at
    half the price, answered within a day instead of at once.

    ``HOK3028_V2_OFFLINE=1`` makes no request: a row with no cached answer gets
    the fallback. That is for rehearsing the plumbing only, so the arm then
    reports the rehearsal-only version, which the runner refuses on the sealed
    slice.
    """

    arm_id = ARM_ID
    # USD per row not yet cached, at list price: the mean over 6,431 random development
    # negatives, weighted with positives (0.049 each) at a 2% base rate. With
    # HOK3028_V2_BATCH=1 the price is half of this.
    expected_usd_per_row = 0.031

    def __init__(self, reader: Reader | None = None, config: Config = FROZEN) -> None:
        self._reader = reader
        self._config = config

    @property
    def version(self) -> str:
        """Return the frozen version, or the rehearsal-only one when no request may be made."""
        return OFFLINE_VERSION if self._offline() else ARM_VERSION

    def _offline(self) -> bool:
        if self._reader is not None:
            return self._reader.offline
        return os.environ.get(OFFLINE_VARIABLE, "") not in ("", "0")

    def variants(self) -> Mapping[str, str]:
        """Return the one variant, in the arm-5 role."""
        return {VARIANT: "arm5"}

    def expected_cost_usd(self, uncached_rows: int) -> float:
        """Return the expected spend for ``uncached_rows`` requests."""
        return self.expected_usd_per_row * uncached_rows

    def _read(self, rows: pd.DataFrame, context: Any) -> tuple[np.ndarray, np.ndarray]:
        if context.content_root is None:
            raise ValueError(f"{ARM_ID} needs --content-root")
        if self._reader is None:
            offline = self._offline()
            if not offline and MAX_USD_VARIABLE not in os.environ:
                raise ValueError(f"Set {MAX_USD_VARIABLE}: the most this arm may spend on requests")
            reuse = os.environ.get(REUSE_VARIABLE, os.pathsep.join(DEFAULT_REUSE))
            self._reader = Reader(
                cache=Path(os.environ.get(CACHE_VARIABLE, DEFAULT_CACHE)).expanduser(),
                reuse=_paths(reuse),
                max_usd=None if offline else float(os.environ[MAX_USD_VARIABLE]),
                offline=offline,
                batch=os.environ.get(BATCH_VARIABLE, "") not in ("", "0"),
            )
        return self._reader.read(rows, Path(context.content_root))

    def fit(self, train: pd.DataFrame, context: Any) -> Fitted:
        """Fit on the gate's training rows. Only the sampled rows are read by the model."""
        columns = tuple(context.feature_columns)
        X = _numeric(train[list(columns)], context.categories).to_numpy()
        y = train["label"].to_numpy()
        w = train["sample_weight"].to_numpy(dtype=float)
        repo = train["repo"].to_numpy()
        sample = training_sample(train)
        L, known = self._read(train.iloc[sample], context)
        feature_logit = cross_fit_feature_logit(X, y, w, repo, sample)
        sample_w = sample_weights(train, sample)
        ys = y[sample]
        stacker = fit_stacker(
            self._config,
            feature_logit[known],
            X[sample][known],
            L[known],
            ys[known],
            sample_w[known],
            repo[sample][known],
        )
        fallback = Logistic.fit(feature_logit[:, None], ys, sample_w, {"C": 1.0, "max_iter": 2000})
        return Fitted(columns, self._config, _fit_features(X, y, w), stacker, fallback)

    def score(self, fitted: Fitted, rows: pd.DataFrame, context: Any) -> Mapping[str, pd.DataFrame]:
        """Score every row. ``score`` is the log-odds; ``probability`` is its logistic."""
        X = _numeric(rows[list(fitted.columns)], context.categories).to_numpy()
        L, known = self._read(rows, context)
        score = fitted.log_odds(X, L, known)
        frame = pd.DataFrame(
            {"score": score, "probability": 1 / (1 + np.exp(-score))}, index=rows.index
        )
        return {VARIANT: frame}
