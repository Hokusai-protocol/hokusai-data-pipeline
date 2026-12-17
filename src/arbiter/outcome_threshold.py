"""Flag threshold for the fine-tuned Rework Risk model (HOK-3659).

The plan is ``docs/arbiter/hok-3659-flag-threshold-plan.md``; every choice in it is fixed here.

The model is HOK-3625's pooled model: the mean log-odds of its three seeds. It trained on
every positive of HOK-3612's training repos and on a hashed 2.5% of their negatives, so only
the other negatives give scores it was not fitted on. They are 98% of all PRs, so their 90th
percentile is the score that about a tenth of all PRs reach.

Nothing here prints a repo or a PR.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd

from src.arbiter import outcome_scale as osc
from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.rework_threshold import weighted_quantile

MODEL = "hok-3625-pooled-mean-of-3"
SEEDS = osc.SEEDS
ROWS = 2_000
QUANTILE = 0.9
MAX_WITHOUT_TEXT = 0.02
REPLICATES = 1_000
SEED = 3659


def _order(repos: Sequence[str], numbers: Sequence[int]) -> np.ndarray:
    return np.array(
        [
            int(hashlib.sha256(f"hok-3659\x00{r}\x00{int(n)}".encode()).hexdigest()[:13], 16)
            for r, n in zip(repos, numbers, strict=True)
        ]
    )


def unseen_negatives(train: pd.DataFrame) -> pd.DataFrame:
    """Return the training view's PRs that the model was never trained or validated on."""
    order = v2.sample_order(train["repo"], train["pr_number"])
    keep = (train["label"].to_numpy() == 0) & (order >= osc.TRAIN_NEGATIVES)
    return train[keep].reset_index(drop=True)


def threshold_sample(train: pd.DataFrame, rows: int = ROWS) -> pd.DataFrame:
    """Return ``rows`` unseen negatives, chosen by identity hash alone."""
    unseen = unseen_negatives(train)
    chosen = np.argsort(_order(unseen["repo"], unseen["pr_number"]), kind="stable")[:rows]
    return unseen.iloc[chosen][osc.COLUMNS].reset_index(drop=True)


def probability(log_odds: np.ndarray) -> np.ndarray:
    """Return the served probability from one column of log-odds per seed."""
    log_odds = np.asarray(log_odds, dtype=float)
    if log_odds.ndim != 2 or log_odds.shape[1] != len(SEEDS) or not np.isfinite(log_odds).all():
        raise ValueError("Every row needs a finite score from every seed")
    return 1 / (1 + np.exp(-log_odds.mean(axis=1)))


def estimate(repos: Sequence[str], p: np.ndarray) -> dict[str, Any]:
    """Return the threshold, with a 95% interval from resampling whole repos."""
    p = np.asarray(p, dtype=float)
    codes, names = pd.factorize(np.asarray(repos))
    rng = np.random.default_rng(SEED)
    draws = []
    for _ in range(REPLICATES):
        times = np.bincount(rng.integers(0, len(names), len(names)), minlength=len(names))
        weights = times[codes].astype(float)
        if weights.sum() > 0:
            draws.append(weighted_quantile(p, weights, QUANTILE))
    return {
        "probability": weighted_quantile(p, np.ones(len(p)), QUANTILE),
        "quantile": QUANTILE,
        "interval_95": [float(x) for x in np.percentile(draws, [2.5, 97.5])],
        "bootstrap": {"unit": "repository", "replicates": REPLICATES, "seed": SEED},
        "rows": int(len(p)),
        "repositories": int(len(names)),
    }
