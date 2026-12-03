# ruff: noqa: ANN101 - self needs no annotation
"""Evaluation of the outcome-trained text model (HOK-3555): capture, intervals, outcome rule.

The metric is the gate's macro top-decile capture. The rows are a sample (every
positive, a hashed share of the negatives), so each row is weighted back to its
repo's population, as in ``eval_arm5_v2_dev``. Intervals are the gate's two-stage
bootstrap: repos with replacement, then PRs within each drawn repo.

Nothing here names a repo in its output.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from src.arbiter import llm_arm as la
from src.arbiter import outcome_model as om
from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.baselines import TOP_FRACTION

RESAMPLES = 10_000
SEED = 0

# The outcome rule. RISING is the issue's. The evaluation rows cannot rule out a 3-point gain, so
# the plan (docs/arbiter/outcome-model-learning-curve-plan.md) proposes another FLAT rule: the
# interval must exclude a 5-point gain. The verdict under the issue's own rule is reported too.
RISING_GAIN = 0.03
FLAT_EXCLUDES = 0.05
ISSUE_FLAT_GAIN = 0.01


class RepoScores:
    """One repo's labels, weights and scores, sorted once so that resampling needs no sort."""

    def __init__(self, y: np.ndarray, w: np.ndarray, scores: Mapping[str, np.ndarray]) -> None:
        self.n = len(y)
        self.y = np.asarray(y, dtype=float)
        self.w = np.asarray(w, dtype=float)
        self._sorted = {}
        for name, score in scores.items():
            score = np.asarray(score, dtype=float)
            if np.isnan(score).any():
                raise ValueError(f"{name} has unscored rows")
            order = np.argsort(-score, kind="stable")
            ranked = score[order]
            starts = np.flatnonzero(np.r_[True, ranked[1:] != ranked[:-1]])
            self._sorted[name] = (order, starts)

    def capture(self, name: str, counts: np.ndarray | None = None) -> float | None:
        """Weighted share of positives in the top decile; tied rows share the cut.

        ``counts`` is how often each row was drawn. None when no positive was drawn.
        """
        w = self.w if counts is None else self.w * counts
        caught = w * self.y
        positives = caught.sum()
        if positives == 0:
            return None
        order, starts = self._sorted[name]
        mass = np.add.reduceat(w[order], starts)
        gain = np.add.reduceat(caught[order], starts)
        room = TOP_FRACTION * mass.sum() - (np.cumsum(mass) - mass)
        share = np.clip(np.divide(room, mass, out=np.zeros_like(mass), where=mass > 0), 0, 1)
        return float((share * gain).sum() / positives)


@dataclass(frozen=True)
class Captures:
    """Macro capture per score: the point value, per repo, and one value per resample."""

    per_repo: dict[str, np.ndarray]
    draws: dict[str, np.ndarray]

    def point(self, weights: Mapping[str, float]) -> float:
        """Return a weighted sum of macro captures, such as one score minus another."""
        return float(sum(c * self.per_repo[n].mean() for n, c in weights.items()))

    def interval(self, weights: Mapping[str, float]) -> list[float]:
        """Return the 95% percentile interval of the same weighted sum."""
        values = sum(c * self.draws[n] for n, c in weights.items())
        return [float(v) for v in np.nanpercentile(values, [2.5, 97.5])]

    def standard_error(self, weights: Mapping[str, float]) -> float:
        """Return the bootstrap standard error of the same weighted sum."""
        return float(np.nanstd(sum(c * self.draws[n] for n, c in weights.items())))


def captures(
    repos: Sequence[RepoScores],
    names: Sequence[str],
    *,
    resamples: int = RESAMPLES,
    seed: int = SEED,
    within: bool = True,
) -> Captures:
    """Bootstrap every score on the same draws. ``within=False`` resamples repos only."""
    per_repo = {n: np.array([r.capture(n) for r in repos], dtype=float) for n in names}
    if any(np.isnan(v).any() for v in per_repo.values()):
        raise ValueError("A repo has no positives")
    rng = np.random.default_rng(seed)
    draws = {n: np.full(resamples, np.nan) for n in names}
    for b in range(resamples):
        drawn = rng.integers(0, len(repos), len(repos))
        if not within:
            for n in names:
                draws[n][b] = per_repo[n][drawn].mean()
            continue
        got: dict[str, list[float]] = {n: [] for n in names}
        for j in drawn:
            repo = repos[j]
            counts = np.bincount(rng.integers(0, repo.n, repo.n), minlength=repo.n)
            if (counts * repo.y).sum() == 0:
                continue  # the gate's rule: a drawn repo with no positives is left out
            for n in names:
                got[n].append(repo.capture(n, counts))
        for n in names:
            draws[n][b] = np.mean(got[n]) if got[n] else np.nan
    return Captures(per_repo, draws)


def outcome(
    *,
    gain: float,
    interval: Sequence[float],
    full: float,
    half: float,
    classical: float,
    issue_rule: bool = False,
) -> str:
    """Apply the outcome rule. ``full`` and ``half`` are capture at 100% and 50% of the repos."""
    if full <= classical:
        return "FLAT"  # the floor: the model is not learning from text
    if gain >= RISING_GAIN and interval[0] > 0 and full > half:
        return "RISING"
    if issue_rule:
        flat = gain < ISSUE_FLAT_GAIN or interval[1] < RISING_GAIN
    else:
        flat = interval[1] < FLAT_EXCLUDES
    return "FLAT" if flat else "UNCLEAR"


# --------------------------------------------------------------------------- existing models

CLASSICAL = "classical"
FRONTIER = "frontier_reader"
STACKED_V2 = "rework_risk_0_2_0"


def own(percent: int, seed: int) -> str:
    """Name the trained model's score at one data size and seed."""
    return f"outcome.{percent}.{seed}"


def stacked(percent: int, seed: int) -> str:
    """Name the stack of the frontier reading and the trained model's score."""
    return f"stack.{percent}.{seed}"


def stated_score(answers: np.ndarray, known: np.ndarray) -> np.ndarray:
    """Return a reader's ranking score: its stated probability. Unanswered rows rank last."""
    score = 1 / (1 + np.exp(-answers[:, 0])) + la.TIE_BREAK * answers[:, 1]
    return np.where(known, score, -1.0)


def fitted_scores(
    sample: pd.DataFrame,
    features: np.ndarray,
    rows: pd.DataFrame,
    answers: np.ndarray,
    known: np.ndarray,
) -> pd.DataFrame:
    """Score every sampled row with the classical model, 0.2.0's recipe and the new stacks.

    Everything is fitted on the repos outside a row's fold. ``features`` and ``rows`` cover
    all primary rows; ``answers`` and ``known`` are the frontier reader's, for ``sample``.
    A stack adds the trained model's log-odds as a third input. For its training rows those
    are out-of-fold too, so it is fitted on what it sees when it scores.
    """
    new = [c for c in sample.columns if c.startswith("outcome.")]
    out = pd.DataFrame(index=sample.index)
    y, w = rows["label"].to_numpy(), rows["sample_weight"].to_numpy(dtype=float)
    repo = rows["repo"].to_numpy()
    fold_of = repo_folds(sample)
    row_fold = np.array([fold_of[r] for r in repo])
    for fold in sorted(set(fold_of.values())):
        train = np.flatnonzero(row_fold != fold)
        fit_ix = np.flatnonzero((sample["fold"] != fold).to_numpy())
        eval_ix = np.flatnonzero((sample["fold"] == fold).to_numpy())
        place = np.searchsorted(train, sample["position"].to_numpy()[fit_ix])
        X, yt, wt, rt = features[train], y[train], w[train], repo[train]  # noqa: N806
        fit_logit = v2.cross_fit_feature_logit(X, yt, wt, rt, place)
        model = v2._fit_features(X, yt, wt)
        held = features[sample["position"].to_numpy()[eval_ix]]
        eval_logit = v2._logit(model.predict_proba(held)[:, 1])
        out.loc[sample.index[eval_ix], CLASSICAL] = eval_logit

        labels = sample["label"].to_numpy()[fit_ix]
        weights = sample["weight"].to_numpy()[fit_ix]
        params = v2.FROZEN.logistic
        fallback = v2.Logistic.fit(fit_logit[:, None], labels, weights, params)
        ok, ready = known[fit_ix], known[eval_ix]
        for name, extra in [(STACKED_V2, None), *((c.replace("outcome", "stack"), c) for c in new)]:
            columns = [] if extra is None else [sample[extra].to_numpy()]
            fit_inputs = [fit_logit, answers[fit_ix, 0], *(c[fit_ix] for c in columns)]
            eval_inputs = [eval_logit, answers[eval_ix, 0], *(c[eval_ix] for c in columns)]
            stack = v2.Logistic.fit(
                np.column_stack(fit_inputs)[ok], labels[ok], weights[ok], params
            )
            score = fallback.log_odds(eval_logit[:, None])
            score[ready] = stack.log_odds(np.column_stack(eval_inputs)[ready])
            out.loc[sample.index[eval_ix], name] = score
    return out


def repo_folds(sample: pd.DataFrame) -> dict[str, int]:
    """Return each repo's fold."""
    return dict(zip(sample["repo"], sample["fold"], strict=True))


# --------------------------------------------------------------------------- the report


def mean_of(names: Sequence[str], sign: float = 1.0) -> dict[str, float]:
    """Return weights that average the named scores' captures."""
    return {n: sign / len(names) for n in names}


def report(scores: pd.DataFrame, others: Sequence[str], resamples: int = RESAMPLES) -> dict:
    """Return the plan's tables and outcome: pooled numbers only, never a repo.

    ``scores`` has ``repo``, ``label``, ``weight`` and one column per score.
    """
    names = [c for c in scores if c.startswith(("outcome.", "stack."))] + list(others)
    repos = [
        RepoScores(g["label"], g["weight"], {n: g[n] for n in names})
        for _, g in scores.groupby("repo")
    ]
    c = captures(repos, names, resamples=resamples)
    only_repos = captures(repos, names, resamples=resamples, within=False)

    def entry(weights: Mapping[str, float]) -> dict[str, Any]:
        return {
            "points": c.point(weights),
            "ci95": c.interval(weights),
            "ci95_repos_only": only_repos.interval(weights),
        }

    sizes = {p: [own(p, s) for s in om.SEEDS] for p in om.PERCENTS}
    stacks = {p: [stacked(p, s) for s in om.SEEDS] for p in om.PERCENTS}
    small, half, full = (mean_of(sizes[p]) for p in om.PERCENTS)
    gain_weights = {**full, **{n: -v for n, v in small.items()}}
    gain = entry(gain_weights)
    facts = {
        "gain": gain["points"],
        "interval": gain["ci95"],
        "full": c.point(full),
        "half": c.point(half),
        "classical": c.point({CLASSICAL: 1.0}),
    }
    result = {
        "rows": int(len(scores)),
        "positives": int(scores["label"].sum()),
        "repos": len(repos),
        "curve": {
            str(p): {
                **entry(mean_of(sizes[p])),
                "by_seed": [c.point({n: 1.0}) for n in sizes[p]],
            }
            for p in om.PERCENTS
        },
        "gain_100_minus_25": gain,
        "gain_by_seed": [c.point({own(100, s): 1.0, own(25, s): -1.0}) for s in om.SEEDS],
        "existing_models": {n: entry({n: 1.0}) for n in others},
        "stack_minus_frontier_reader": {
            str(p): entry({**mean_of(stacks[p]), FRONTIER: -1.0}) for p in om.PERCENTS
        },
        "stack_minus_rework_risk_0_2_0": {
            str(p): entry({**mean_of(stacks[p]), STACKED_V2: -1.0}) for p in om.PERCENTS
        },
        "outcome": outcome(**facts),
        "outcome_under_the_issue_rule": outcome(**facts, issue_rule=True),
    }
    if result["outcome"] == "RISING":
        # Two doublings separate 25% from 100%. Draws without a gain never reach the reader.
        gap = {FRONTIER: 1.0, **{n: -v for n, v in full.items()}}
        per_doubling = sum(v * c.draws[n] for n, v in gain_weights.items()) / 2
        need = sum(v * c.draws[n] for n, v in gap.items())
        doublings = np.where(per_doubling > 0, np.maximum(need, 0) / per_doubling, np.inf)
        result["doublings_to_frontier_reader"] = {
            "estimate": max(c.point(gap), 0.0) / (gain["points"] / 2),
            "ci95": [float(v) for v in np.percentile(doublings, [2.5, 97.5], method="nearest")],
        }
    return result
