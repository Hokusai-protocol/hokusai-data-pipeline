#!/usr/bin/env python3
# ruff: noqa: T201, C901, N806, ANN101 - a CLI prints; long sequences; X is the usual matrix name
"""Test whether outcome training adds to a frontier model's reading (HOK-3028, arm 5 v2, step 3).

Usage:
  export HOKUSAI_SCAN_CMD="node /path/to/hokusai-scan.mjs"
  python scripts/arbiter/eval_arm5_v2_step3.py \
    --public-out docs/arbiter/hok-3028-arm-5-v2-step3.json

No API calls. The only frontier-model answers used are arm 3's cached
development answers (``~/.hokusai-private/hok-3027/dev-scores.jsonl``, 1,800
rows). Rows carry arm 3's sample weights (``eval_llm_dev.py``): within a repo,
period and label, the eligible rows over the scored rows.

Written down before the first run, so nothing below was chosen on results:

* **Arms.**
  a. ``jit_gbm``: arm 2's gradient boosting on the ``feature.*`` columns.
  b. ``rework-risk/0.1.0``, through its gate adapter.
  c. The frontier model's stated probability (arm 3's ``frontier_llm`` score).
  d. Stacked (the primary): a logistic regression on arm 2's log-odds, the
     log-odds of the stated probability, and the 14 answers. Arm 2's log-odds
     for the stacker's training rows come from models that saw neither the
     row's repo nor the held-out repo.
  Reported next to them and never part of the decision: one joint logistic
  regression and one joint gradient boosting on the raw ``feature.*`` columns
  plus the model's outputs (``d.joint_lr``, ``d.joint_gbm``), a stacker with no
  ``feature.*`` input (``d.llm_only``), and the stated probability passed
  through a one-input logistic regression (``c.calibrated``; same ranking as c).
* **Folds.** Each development repo is held out in turn. Periods are arm 3's:
  merged after the model's knowledge cutoff, and in the year up to it.
  * a and b are fitted on the other repos' rows whose 30-day label window
    closed before the period starts.
  * The stacker is fitted on the other repos' answered rows from the period
    before the cutoff. For the after-cutoff period those are rows whose label
    window closed before the period starts, so that period has the full time
    split of pre-registration §4. For the before-cutoff period no earlier
    answers exist, so the stacker sees other repos' rows from the same period:
    leave-repo-out without a time split. The after-cutoff number is the honest
    one.
* **Metrics.** Arm 3's weighted forms of the ``baselines.py`` metrics
  (``eval_llm_dev.capture``, ``brier``, ``ece``), per repo and period, for
  cells with at least 10 answered positives. "Both periods" is the mean over
  all such cells.
* **Intervals.** Paired bootstrap: repos drawn with replacement, then rows
  within each drawn cell. 2,000 resamples.
* **Decision rule (owner).** Step 4 happens only if d minus a, over both
  periods, has a 95% interval whose lower bound is above zero.

Output holds pooled numbers only, never repo names or per-repo values.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter.eval_arm5_dev import development_rows  # noqa: E402
from scripts.arbiter.eval_llm_dev import MIN_REPO_POSITIVES, brier, capture, ece  # noqa: E402
from scripts.arbiter.run_llm_arm import with_period  # noqa: E402
from src.arbiter import baselines as bl  # noqa: E402
from src.arbiter import gate  # noqa: E402
from src.arbiter import jev_questions as jq  # noqa: E402
from src.arbiter import llm_arm as la  # noqa: E402
from src.arbiter import rework_risk_arm as rr  # noqa: E402
from src.arbiter.feature_audit import print_manifest  # noqa: E402
from src.arbiter.rework_dataset import load_dataset  # noqa: E402

CORPUS = "~/hokusai-data/arbiter-corpus"
SLICE = "~/.hokusai-private/hok-3028-slice.json"
DATASET = "~/hokusai-data/arbiter-datasets/rr-time-2026-02-01-h30-cr020"
LLM_CACHE = "~/.hokusai-private/hok-3027/dev-scores.jsonl"
PRIVATE = "~/.hokusai-private/hok-3028-arm5-v2"
PERIODS = ("before", "after")
BEFORE_DAYS = 365  # run_llm_arm.BEFORE_DAYS
PROBABILITY_CLIP = 5e-4
STACK_PARAMS = {"C": 1.0, "max_iter": 2000}
CROSS_FIT_FOLDS = 4
RESAMPLES = 2000
SEED = 20261130

ARMS = {
    "a.jit_gbm": "arm 2 alone",
    "b.rework_risk_0_1_0": "rework-risk/0.1.0",
    "c.frontier_llm": "the frontier model's stated probability",
    "d.stacked": "arm 2 log-odds + stated probability + answers, outcome-trained (primary)",
    "d.joint_lr": "one logistic regression on feature.* + the model's outputs (sensitivity)",
    "d.joint_gbm": "one gradient boosting on feature.* + the model's outputs (sensitivity)",
    "d.llm_only": "stacker on the model's outputs only, no feature.* (sensitivity)",
    "c.calibrated": "stated probability through a one-input logistic regression (reference)",
}
PRIMARY_PAIRS = (("d.stacked", "a.jit_gbm"), ("d.stacked", "b.rework_risk_0_1_0"),
                 ("d.stacked", "c.frontier_llm"))  # fmt: skip
OTHER_PAIRS = (
    ("d.stacked", "d.llm_only"),
    ("d.llm_only", "c.frontier_llm"),
    ("d.joint_lr", "c.frontier_llm"),
    ("d.joint_gbm", "c.frontier_llm"),
    ("d.stacked", "c.calibrated"),
    ("c.frontier_llm", "a.jit_gbm"),
    ("b.rework_risk_0_1_0", "a.jit_gbm"),
)


def _logit(p: np.ndarray | float) -> np.ndarray:
    p = np.clip(p, PROBABILITY_CLIP, 1 - PROBABILITY_CLIP)
    return np.log(p / (1 - p))


def llm_features(raw: dict[str, Any]) -> dict[str, float]:
    """One answer as numbers: the stated probability's log-odds, the composite, the 14 answers."""
    s = la.scores(raw)
    out = {"llm.logit": float(_logit(s["probability"])), "llm.composite": s["composite"]}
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


def load_answers(cache: Path) -> pd.DataFrame:
    """Return one row per answered PR: arm 3's ranking score, probability and the features."""
    records = []
    with open(cache) as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not la.is_current(r) or "answers" not in r:
                continue
            s = la.scores(r["answers"])
            records.append(
                {
                    "repo": r["repo"],
                    "pr_number": int(r["pr_number"]),
                    "llm.score": s["score"],
                    "llm.probability": s["probability"],
                    **llm_features(r["answers"]),
                }
            )
    return pd.DataFrame.from_records(records).drop_duplicates(["repo", "pr_number"])


class Standard:
    """Column means and deviations from the training rows; constant columns pass through."""

    def __init__(self, X: np.ndarray) -> None:
        self.mean = X.mean(axis=0)
        std = X.std(axis=0)
        self.std = np.where(std > 0, std, 1.0)

    def __call__(self, X: np.ndarray) -> np.ndarray:
        return (X - self.mean) / self.std


def fit_lr(X: np.ndarray, y: np.ndarray, w: np.ndarray) -> tuple[Standard, LogisticRegression]:
    """Fit the standardizer and a weighted logistic regression on the training rows."""
    prep = Standard(X)
    return prep, LogisticRegression(**STACK_PARAMS).fit(prep(X), y, sample_weight=w / w.mean())


def predictions(args: argparse.Namespace) -> pd.DataFrame:
    """Score every answered row under every arm, each by models that never saw its repo."""
    corpus = Path(args.corpus_root).expanduser()
    slice_file = Path(args.slice).expanduser()
    private = Path(args.private_dir).expanduser()
    rows = development_rows(corpus, slice_file, private / "dev-rows.parquet").reset_index(drop=True)

    # Arm 3's periods and weights, computed as eval_llm_dev.py computes them.
    eligible = with_period(
        load_dataset(Path(args.dataset).expanduser(), slice_file=slice_file).rows
    )
    answers = load_answers(Path(args.llm_cache).expanduser())
    frame = answers.merge(
        eligible[["repo", "pr_number", "period", "label"]], on=["repo", "pr_number"], validate="1:1"
    )
    cell = ["repo", "period", "label"]
    frame = frame.join(eligible.groupby(cell).size().rename("population"), on=cell)
    frame["weight"] = frame["population"] / frame.groupby(cell)["repo"].transform("size")
    position = pd.Series(
        np.arange(len(rows)), index=pd.MultiIndex.from_frame(rows[["repo", "pr_number"]])
    )
    frame["row"] = position.reindex(
        pd.MultiIndex.from_frame(frame[["repo", "pr_number"]])
    ).to_numpy()
    if frame["row"].isna().any():
        raise SystemExit(f"{int(frame['row'].isna().sum())} answered rows are not development rows")
    frame["row"] = frame["row"].astype(int)
    if not (rows["label"].to_numpy()[frame["row"]] == frame["label"].to_numpy()).all():
        raise SystemExit("Labels differ between the arm 3 dataset and the development rows")

    manifest = print_manifest()["entries"]
    columns = tuple(c for c in rows.columns if c.startswith("feature.") and ".content." not in c)
    content = tuple(c for c in rows.columns if c.startswith("feature.content."))
    context = gate.ArmContext(
        feature_columns=columns,
        categories={
            e["name"]: e["categories"]
            for e in manifest
            if e["kind"] == "category" and "categories" in e
        },
        content_columns=content,
        content_root=corpus,
        seed=0,
    )
    numeric = bl._numeric(rows[list(columns)], context.categories)
    X = numeric.to_numpy()
    y = rows["label"].to_numpy()
    w = rows["sample_weight"].to_numpy(dtype=float)
    repo = rows["repo"].to_numpy()
    as_of = rows["as_of"]
    closes = as_of + pd.Timedelta(days=gate.PRIMARY_HORIZON)
    after_start = pd.Timestamp(la.KNOWLEDGE_CUTOFF, tz="UTC") + pd.Timedelta(days=1)
    starts = {"before": after_start - pd.Timedelta(days=BEFORE_DAYS), "after": after_start}
    trainable = {p: (closes <= s).to_numpy() for p, s in starts.items()}

    def gbm(mask: np.ndarray) -> HistGradientBoostingClassifier:
        """Arm 2's JIT GBM, as ``baselines.fit_and_score`` fits it."""
        return HistGradientBoostingClassifier(**bl.GBM_PARAMS).fit(
            X[mask], y[mask], sample_weight=w[mask]
        )

    llm_columns = [
        c
        for c in frame.columns
        if c.startswith("llm.") and c not in ("llm.score", "llm.probability")
    ]
    L = frame[llm_columns].to_numpy(dtype=float)
    f_row = frame["row"].to_numpy()
    f_repo = frame["repo"].to_numpy()
    f_period = frame["period"].to_numpy()
    f_y = frame["label"].to_numpy(dtype=float)
    f_w = frame["weight"].to_numpy(dtype=float)
    f_early = trainable["after"][f_row]  # label window closed before the after period
    out = {name: np.full(len(frame), np.nan) for name in ARMS}
    prob = {name: np.full(len(frame), np.nan) for name in ARMS}
    out["c.frontier_llm"] = frame["llm.score"].to_numpy(dtype=float)
    prob["c.frontier_llm"] = frame["llm.probability"].to_numpy(dtype=float)

    for fold, held_out in enumerate(sorted(set(f_repo)), 1):
        # Stacker training rows: other repos' answered rows from before the cutoff.
        pool = np.flatnonzero((f_repo != held_out) & (f_period == "before"))
        pool_logit = np.full(len(frame), np.nan)
        groups = f_repo[pool]
        for _, held in GroupKFold(n_splits=min(CROSS_FIT_FOLDS, len(set(groups)))).split(
            pool, groups=groups
        ):
            away = np.isin(repo, [held_out, *set(groups[held])])
            model = gbm(trainable["before"] & ~away)
            pool_logit[pool[held]] = rr._logit(model.predict_proba(X[f_row[pool[held]]])[:, 1])

        for period in PERIODS:
            ev = np.flatnonzero((f_repo == held_out) & (f_period == period))
            if len(ev) == 0:
                continue
            train_mask = trainable[period] & (repo != held_out)
            arm2 = gbm(train_mask)
            p2 = arm2.predict_proba(X[f_row[ev]])[:, 1]
            out["a.jit_gbm"][ev] = p2
            prob["a.jit_gbm"][ev] = p2

            train = gate.arm_frame(rows.iloc[np.flatnonzero(train_mask)], columns, content)
            train["label"] = y[train_mask]
            train["sample_weight"] = w[train_mask]
            evaluation = gate.arm_frame(rows.iloc[f_row[ev]], columns, content)
            arm = rr.ReworkRiskArm()
            scored = arm.score(arm.fit(train, context), evaluation, context)[rr.VARIANT]
            out["b.rework_risk_0_1_0"][ev] = scored["score"].to_numpy()
            prob["b.rework_risk_0_1_0"][ev] = scored["probability"].to_numpy()

            tr = pool if period == "before" else pool[f_early[pool]]
            ty, tw = f_y[tr], f_w[tr]
            designs = {
                "d.stacked": (
                    np.column_stack([pool_logit[tr], L[tr]]),
                    np.column_stack([rr._logit(p2), L[ev]]),
                ),
                "d.llm_only": (L[tr], L[ev]),
                "c.calibrated": (L[tr][:, :1], L[ev][:, :1]),
            }
            for name, (X_train, X_eval) in designs.items():
                prep, model = fit_lr(X_train, ty, tw)
                out[name][ev] = model.decision_function(prep(X_eval))
                prob[name][ev] = model.predict_proba(prep(X_eval))[:, 1]

            linear = bl.LinearPrep().fit(numeric.iloc[f_row[tr]])
            prep, model = fit_lr(
                np.column_stack([linear.transform(numeric.iloc[f_row[tr]]), L[tr]]), ty, tw
            )
            joint = prep(np.column_stack([linear.transform(numeric.iloc[f_row[ev]]), L[ev]]))
            out["d.joint_lr"][ev] = model.decision_function(joint)
            prob["d.joint_lr"][ev] = model.predict_proba(joint)[:, 1]

            boosted = HistGradientBoostingClassifier(**bl.GBM_PARAMS).fit(
                np.column_stack([X[f_row[tr]], L[tr]]), ty, sample_weight=tw
            )
            pj = boosted.predict_proba(np.column_stack([X[f_row[ev]], L[ev]]))[:, 1]
            out["d.joint_gbm"][ev] = pj
            prob["d.joint_gbm"][ev] = pj
        print(f"fold {fold} done", file=sys.stderr, flush=True)

    result = frame[["repo", "pr_number", "period", "label", "weight"]].copy()
    for name in ARMS:
        result[f"score.{name}"] = out[name]
        result[f"probability.{name}"] = prob[name]
    return result


# --------------------------------------------------------------------------- metrics


def _cells(frame: pd.DataFrame) -> dict[str, dict[str, pd.DataFrame]]:
    """Return repo -> period -> rows, for cells with enough answered positives."""
    cells: dict[str, dict[str, pd.DataFrame]] = {}
    for (repo, period), g in frame.groupby(["repo", "period"]):
        if g["label"].sum() >= MIN_REPO_POSITIVES:
            cells.setdefault(repo, {})[period] = g
    return cells


METRICS = {
    "top_decile_capture": ("score", capture),
    "brier": ("probability", brier),
    "ece": ("probability", ece),
}


def _cell_values(g: pd.DataFrame, names: list[str]) -> dict[tuple[str, str], float]:
    y, w = g["label"].to_numpy(float), g["weight"].to_numpy(float)
    return {
        (metric, name): fn(y, g[f"{kind}.{name}"].to_numpy(float), w)
        for metric, (kind, fn) in METRICS.items()
        for name in names
    }


def _mean(values: list[dict], key: tuple[str, str]) -> float:
    return float(np.mean([v[key] for v in values]))


def summarize(frame: pd.DataFrame, resamples: int) -> dict[str, Any]:
    """Point estimates and paired intervals, per period and over both."""
    names = list(ARMS)
    cells = _cells(frame)
    repos = sorted(cells)
    scopes = {"both_periods": PERIODS, "after": ("after",), "before": ("before",)}
    point = {repo: {p: _cell_values(g, names) for p, g in by.items()} for repo, by in cells.items()}

    def gather(
        values: dict[str, dict[str, dict]], drawn: list[str], periods: tuple[str, ...]
    ) -> list[dict]:
        return [values[r][p] for r in drawn for p in periods if p in values[r]]

    pairs = [*PRIMARY_PAIRS, *OTHER_PAIRS]
    rng = np.random.default_rng(SEED)
    draws: dict[str, dict[tuple[str, str, str], list[float]]] = {s: {} for s in scopes}
    for i in range(resamples):
        drawn = [repos[j] for j in rng.integers(0, len(repos), len(repos))]
        # Each draw of a repo resamples its rows afresh, so a repo drawn twice gives two samples.
        values = {}
        for k, r in enumerate(drawn):
            values[k] = {
                p: _cell_values(g.iloc[rng.integers(0, len(g), len(g))], names)
                for p, g in cells[r].items()
            }
        for scope, periods in scopes.items():
            got = [v[p] for v in values.values() for p in periods if p in v]
            # A resampled cell can lose all its positives; capture is then undefined for it.
            for metric in METRICS:
                for a, b in pairs:
                    both = [(g[(metric, a)], g[(metric, b)]) for g in got]
                    diffs = [x - y for x, y in both if x is not None and y is not None]
                    if diffs:
                        draws[scope].setdefault((metric, a, b), []).append(float(np.mean(diffs)))
        if (i + 1) % 500 == 0:
            print(f"resample {i + 1}", file=sys.stderr, flush=True)

    result: dict[str, Any] = {}
    for scope, periods in scopes.items():
        got = gather(point, repos, periods)
        part = frame[frame["period"].isin(periods)]
        qualifying = pd.concat([cells[r][p] for r in repos for p in periods if p in cells[r]])
        arms = {}
        for name in names:
            arms[name] = {metric: _mean(got, (metric, name)) for metric in METRICS}
        paired = {}
        for a, b in pairs:
            entry: dict[str, Any] = {}
            for metric in METRICS:
                diffs = [g[(metric, a)] - g[(metric, b)] for g in got]
                entry[metric] = {
                    "difference": float(np.mean(diffs)),
                    "ci95": [
                        float(np.percentile(draws[scope][(metric, a, b)], q)) for q in (2.5, 97.5)
                    ],
                }
                if metric == "top_decile_capture":
                    entry["cells_first_higher"] = int(sum(d > 0 for d in diffs))
                    entry["cells"] = len(diffs)
            paired[f"{a}_minus_{b}"] = entry
        result[scope] = {
            "rows_answered": int(len(part)),
            "positives_answered": int(part["label"].sum()),
            "cells": len(got),
            "repos": len({r for r in repos if any(p in cells[r] for p in periods)}),
            "rows_in_cells": int(len(qualifying)),
            "positives_in_cells": int(qualifying["label"].sum()),
            "arms": arms,
            "paired": paired,
        }
    return result


def _round(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, dict):
        return {k: _round(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_round(v) for v in value]
    return value


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--corpus-root", default=CORPUS)
    p.add_argument("--slice", default=SLICE, help="sealed slice file (read, never echoed)")
    p.add_argument("--dataset", default=DATASET)
    p.add_argument("--llm-cache", default=LLM_CACHE)
    p.add_argument("--private-dir", default=PRIVATE, help="private caches; names repos")
    p.add_argument("--refit", action="store_true", help="ignore cached fold predictions")
    p.add_argument("--resamples", type=int, default=RESAMPLES)
    p.add_argument("--public-out", type=Path)
    args = p.parse_args(argv)

    cached = Path(args.private_dir).expanduser() / "step3-predictions.parquet"
    if cached.exists() and not args.refit:
        frame = pd.read_parquet(cached)
    else:
        frame = predictions(args)
        cached.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        frame.to_parquet(cached, index=False)
        cached.chmod(0o600)

    summary = summarize(frame, args.resamples)
    lower = summary["both_periods"]["paired"]["d.stacked_minus_a.jit_gbm"]["top_decile_capture"][
        "ci95"
    ][0]
    result = {
        "issue": "HOK-3028",
        "step": "arm 5 v2, step 3: zero-cost check on arm 3's cached development answers",
        "api_calls": 0,
        "frontier_model": {
            "arm_version": la.ARM_VERSION,
            "model": la.MODEL,
            "effort": la.EFFORT,
            "knowledge_cutoff": la.KNOWLEDGE_CUTOFF,
        },
        "rework_risk_0_1_0_sha256": rr.frozen_sha256(),
        "target": {
            "definition_version": gate.GATE_TARGET_DEFINITION,
            "horizon_days": gate.PRIMARY_HORIZON,
        },
        "arms": ARMS,
        "folds": "leave one development repo out; see the script's docstring for the time rule",
        "weights": "arm 3's: eligible rows over answered rows within repo, period and label",
        "min_cell_positives": MIN_REPO_POSITIVES,
        "chance_top_decile_capture": bl.TOP_FRACTION,
        "bootstrap": {"resamples": args.resamples, "seed": SEED},
        "decision_rule": {
            "rule": "go to step 4 only if the lower bound of d.stacked minus a.jit_gbm, "
            "macro top-decile capture over both periods, is above zero",
            "lower_bound": lower,
            "go": bool(lower > 0),
        },
        **summary,
    }
    result = _round(result)
    if args.public_out:
        args.public_out.parent.mkdir(parents=True, exist_ok=True)
        args.public_out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
