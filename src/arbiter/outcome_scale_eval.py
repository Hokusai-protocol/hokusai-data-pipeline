"""Evaluation of the 200-repo outcome-model run (HOK-3625) on one held-out set.

The metric, weights and bootstrap are HOK-3555's (``outcome_eval``): macro top-decile capture
with each sampled row weighted back to its repo's population, and the gate's two-stage
bootstrap. What differs is the design. Every model is scored on the same held-out rows, so
nothing is cross-fitted except the secondary stack, which is fitted leave-one-repo-out across
the held-out repos. A repo counts toward capture only with at least 10 sampled positives.

The rules are the plan's (``docs/arbiter/hok-3625-outcome-model-200-repo-plan.md``). Nothing
here names a repo in its output.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

from src.arbiter import outcome_eval as oe
from src.arbiter import outcome_scale as osc
from src.arbiter import rework_risk_v2_arm as v2

CLASSICAL, FRONTIER, STACKED_V2 = oe.CLASSICAL, oe.FRONTIER, oe.STACKED_V2
BASE = osc.BASE
STACK = "stack.100"
# The gap to the frontier reader counts as closed when its interval's upper bound is under this.
REACH_MARGIN = 0.03
# HOK-3555's gain per doubling of training repos: point and 95% interval (its result file).
HOK_3555_PER_DOUBLING = (0.04155166295769232, (0.028602852161368538, 0.05627950216137058))


def trained(percent: int, seed: int) -> str:
    """Name the main curve's score at one size and seed."""
    return f"outcome.{percent}.{seed}"


def pooled(seed: int) -> str:
    """Name the pooled model's score for one seed."""
    return f"pooled.{seed}"


def mean_of(names: Sequence[str]) -> dict[str, float]:
    """Return weights for the mean capture over ``names``."""
    return {n: 1.0 / len(names) for n in names}


def size(percent: int) -> dict[str, float]:
    """Return weights for a size's capture, averaged over seeds."""
    return mean_of([trained(percent, s) for s in osc.SEEDS])


def pooled_mean() -> dict[str, float]:
    """Return weights for the pooled model's capture, averaged over seeds."""
    return mean_of([pooled(s) for s in osc.SEEDS])


# --------------------------------------------------------------------------- existing models


def frozen_v2_log_odds(
    artifact: Mapping[str, Any], X: np.ndarray, answers: np.ndarray, known: np.ndarray
) -> np.ndarray:
    """Score rows with the frozen ``rework-risk/0.2.0``: its stacker where a reading exists."""
    return artifact["fitted"].log_odds(X, answers, known)


def mean_logit(scores: pd.DataFrame, names: Sequence[str]) -> np.ndarray:
    """Return the mean over seeds of the trained models' log-odds."""
    return np.mean([scores[n].to_numpy(float) for n in names], axis=0)


def stack_leave_one_repo_out(
    scores: pd.DataFrame, answers: np.ndarray, known: np.ndarray
) -> np.ndarray:
    """Return the secondary stack's log-odds, each repo's from a fit on the other repos.

    The stack is 0.2.0's stacker with the 100% models' mean log-odds as a third input. Rows
    without a frontier reading fall back to the classical and trained inputs alone.
    """
    repo = scores["repo"].to_numpy()
    y, w = scores["label"].to_numpy(), scores["weight"].to_numpy(float)
    ours = mean_logit(scores, [trained(100, s) for s in osc.SEEDS])
    full = np.column_stack([scores[CLASSICAL].to_numpy(float), answers[:, 0], ours])
    short = full[:, [0, 2]]
    out = np.full(len(scores), np.nan)
    params = v2.FROZEN.logistic
    for name in np.unique(repo):
        fit, held = repo != name, repo == name
        stack = v2.Logistic.fit(full[fit & known], y[fit & known], w[fit & known], params)
        fallback = v2.Logistic.fit(short[fit], y[fit], w[fit], params)
        out[held] = fallback.log_odds(short[held])
        ready = held & known
        if ready.any():
            out[ready] = stack.log_odds(full[ready])
    return out


# --------------------------------------------------------------------------- the report


def reach(interval: Sequence[float]) -> str:
    """Return whether the frontier reader minus a model leaves a gap, by the plan's rule."""
    if interval[1] < REACH_MARGIN:
        return "REACHES"
    if interval[0] > 0:
        return "BEHIND"
    return "UNCLEAR"


def report(
    scores: pd.DataFrame,
    others: Sequence[str],
    *,
    repos_trained: Mapping[int, int],
    resamples: int = oe.RESAMPLES,
) -> dict[str, Any]:
    """Return the plan's numbers and outcomes. Pooled numbers only, never a repo.

    ``scores`` has ``repo``, ``label``, ``weight`` and one column per score, for the counted
    repos only. ``repos_trained`` is the number of training repos at each size.
    """
    names = [c for c in scores if c.startswith(("outcome.", "pooled.", "stack."))]
    names += [BASE, *others]
    repos = oe.repo_scores(scores, names)
    c = oe.captures(repos, names, resamples=resamples)
    only_repos = oe.captures(repos, names, resamples=resamples, within=False)

    def entry(weights: Mapping[str, float]) -> dict[str, Any]:
        return {
            "points": c.point(weights),
            "ci95": c.interval(weights),
            "ci95_repos_only": only_repos.interval(weights),
        }

    doublings = float(np.log2(repos_trained[100] / repos_trained[25]))
    rise = oe.minus(size(100), size(25))
    gain = entry(rise)
    facts = {
        "gain": gain["points"],
        "interval": gain["ci95"],
        "full": c.point(size(100)),
        "half": c.point(size(50)),
        "classical": c.point({CLASSICAL: 1.0}),
    }
    per_doubling = {n: v / doublings for n, v in rise.items()}
    # HOK-3555's slope enters as a normal draw with its own interval's spread.
    point, (low, high) = HOK_3555_PER_DOUBLING
    earlier = np.random.default_rng(oe.SEED).normal(point, (high - low) / 3.92, resamples)
    ours = sum(v * c.draws[n] for n, v in per_doubling.items())
    versus = [float(v) for v in np.nanpercentile(ours - earlier, [2.5, 97.5])]

    gaps = {
        "trained_100": entry(oe.minus({FRONTIER: 1.0}, size(100))),
        "pooled": entry(oe.minus({FRONTIER: 1.0}, pooled_mean())),
    }
    minus_base = {
        "trained_100": entry(oe.minus(size(100), {BASE: 1.0})),
        "pooled": entry(oe.minus(pooled_mean(), {BASE: 1.0})),
    }
    result: dict[str, Any] = {
        "rows": int(len(scores)),
        "positives": int(scores["label"].sum()),
        "repos": len(repos),
        "repos_trained_by_size": {str(k): int(v) for k, v in repos_trained.items()},
        "curve": {
            "sizes": {
                str(p): {
                    **entry(size(p)),
                    "by_seed": [c.point({trained(p, s): 1.0}) for s in osc.SEEDS],
                }
                for p in osc.PERCENTS
            },
            "gain_100_minus_25": gain,
            "gain_by_seed": [
                c.point({trained(100, s): 1.0, trained(25, s): -1.0}) for s in osc.SEEDS
            ],
            "per_doubling": entry(per_doubling),
            "per_doubling_minus_hok_3555": {
                "points": c.point(per_doubling) - point,
                "ci95": versus,
                "consistent": versus[0] <= 0 <= versus[1],
            },
        },
        "outcome": oe.outcome(**facts),
        "outcome_under_the_issue_rule": oe.outcome(**facts, issue_rule=True),
        "pooled": {
            **entry(pooled_mean()),
            "by_seed": [c.point({pooled(s): 1.0}) for s in osc.SEEDS],
            "minus_trained_100": entry(oe.minus(pooled_mean(), size(100))),
        },
        "frontier_minus": {k: {**v, "verdict": reach(v["ci95"])} for k, v in gaps.items()},
        "minus_base_model": minus_base,
        "attributed_to_outcome_training": minus_base["trained_100"]["ci95"][0] > 0,
        "existing_models": {n: entry({n: 1.0}) for n in [BASE, *others]},
    }
    if STACK in scores:
        stack = entry(oe.minus({STACK: 1.0}, {FRONTIER: 1.0}))
        result["stack_minus_frontier_reader"] = {**stack, "adds": stack["ci95"][0] > 0}
    return result
