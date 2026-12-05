"""Development-only, leave-repository-out threshold for Rework Risk 0.2.0."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.gate import ArmContext


def weighted_quantile(values: np.ndarray, weights: np.ndarray, quantile: float) -> float:
    """Return the inverse weighted empirical CDF, with stable handling of ties."""
    values = np.asarray(values, dtype=float)
    weights = np.asarray(weights, dtype=float)
    if (
        len(values) == 0
        or len(values) != len(weights)
        or not 0 <= quantile <= 1
        or not np.isfinite(values).all()
        or not np.isfinite(weights).all()
        or (weights < 0).any()
        or weights.sum() <= 0
    ):
        raise ValueError("Invalid weighted quantile inputs")
    order = np.argsort(values, kind="stable")
    index = np.searchsorted(np.cumsum(weights[order]), quantile * weights.sum(), side="left")
    return float(values[order[min(index, len(order) - 1)]])


def estimate_threshold(
    rows: pd.DataFrame,
    context: ArmContext,
    reader: v2.Reader,
    *,
    bootstrap_replicates: int = 1000,
    seed: int = 3549,
) -> dict[str, Any]:
    """Fit each fold without its held-out repo and estimate a population quantile.

    This deliberately uses only the frozen training sample and only cached answers;
    missing answers are an error, not silently substituted fallback predictions.
    The interval resamples repositories, preserving each repo's sampled rows and weights.
    """
    if not reader.offline:
        raise ValueError("Threshold estimation must use an offline reader")
    if bootstrap_replicates < 1:
        raise ValueError("bootstrap_replicates must be positive")
    rows = rows.reset_index(drop=True)
    sample = v2.training_sample(rows)
    selected = rows.iloc[sample]
    weights = v2.sample_weights(rows, sample)
    repos = selected["repo"].to_numpy()
    groups = np.unique(repos)
    if len(groups) < 3:
        raise ValueError("At least three sampled repositories are needed for out-of-fold fitting")
    _, known = reader.read(selected, context.content_root)
    if not known.all():
        raise ValueError("Training sample has missing or unanswerable cached readings")
    probabilities = np.empty(len(selected), dtype=float)
    arm = v2.ReworkRiskV2Arm(reader)
    for repo in groups:
        held = repos == repo
        train = rows.loc[rows["repo"] != repo]
        fitted = arm.fit(train, context)
        probabilities[held] = arm.score(fitted, selected.iloc[np.flatnonzero(held)], context)[
            v2.VARIANT
        ]["probability"].to_numpy()
    point = weighted_quantile(probabilities, weights, 0.9)
    rng = np.random.default_rng(seed)
    boot = []
    for _ in range(bootstrap_replicates):
        draw = rng.integers(0, len(groups), size=len(groups))
        counts = np.bincount(draw, minlength=len(groups))
        multiplicity = counts[np.searchsorted(groups, repos)]
        boot.append(weighted_quantile(probabilities, weights * multiplicity, 0.9))
    return {
        "probability": point,
        "method": "weighted inverse empirical cdf of leave-repository-out probabilities",
        "sample": "all eligible positives and 2.5% of eligible negatives, weighted by repository",
        "sample_rows": int(len(selected)),
        "population_rows": int(len(rows)),
        "repositories": int(len(groups)),
        "bootstrap": {
            "unit": "repository",
            "replicates": bootstrap_replicates,
            "seed": seed,
            "interval_95": [float(x) for x in np.percentile(boot, [2.5, 97.5])],
        },
    }
