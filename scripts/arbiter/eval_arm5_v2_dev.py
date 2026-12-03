#!/usr/bin/env python3
# ruff: noqa: T201, C901, N806, PLR0915 - a CLI prints; main reads best as one sequence; X
"""Evaluate Rework Risk arm 5 v2 on development repos (HOK-3028).

Usage:
  export HOKUSAI_SCAN_CMD="node /path/to/hokusai-scan.mjs"
  python scripts/arbiter/eval_arm5_v2_dev.py \
    --jev-cache ~/.hokusai-private/hok-3026/dev-scores.jsonl \
    --public-out docs/arbiter/hok-3028-arm-5-v2-dev-results.json

The frontier model is never called here: its answers come from the caches that
``run_arm5_v2_dev.py`` and arm 3 filled. Arm 4 (Jev) is called only when
``--jev-max-usd`` is above zero, for evaluated rows it has not answered yet.
That cap covers everything ever spent into ``--jev-heldout-cache``, over every
fold and every earlier run. Arm 4's calibration never sees an evaluated row.
Development repos only.

Folds are those of ``eval_arm5_dev.py`` (pre-registration §4): each development
repo is held out in turn; arms are fitted on the other repos' rows whose 30-day
label window closed by ``--eval-from`` and scored on the held-out repo's rows
merged from that day to ``--eval-until``.

Arm 5 v2 needs one model answer per scored row, so it is evaluated on the
answered sample, not on every row: every positive and a fixed random share of
the negatives (``rework_risk_v2_arm.training_sample``). Every arm is compared
on those same rows. Each row is weighted back to the population: within a repo,
label and period, the eligible rows over the sampled rows. Metrics are arm 3's
weighted forms of the ``baselines.py`` metrics (``eval_llm_dev``), per repo,
macro-averaged over repos with at least 10 positives in the period.

Periods: merged after the frontier model's knowledge cutoff, and up to it. The
after-cutoff numbers are the ones to quote.

Output holds pooled numbers and per-repo distributions, never repo names.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter.eval_arm5_dev import development_rows, jev_scores  # noqa: E402
from scripts.arbiter.eval_llm_dev import MIN_REPO_POSITIVES, brier, capture, ece  # noqa: E402
from src.arbiter import baselines as bl  # noqa: E402
from src.arbiter import gate, jev_arm  # noqa: E402
from src.arbiter import jev_gate as jg  # noqa: E402
from src.arbiter import llm_arm as la  # noqa: E402
from src.arbiter import rework_risk_arm as rr  # noqa: E402
from src.arbiter import rework_risk_v2_arm as v2  # noqa: E402
from src.arbiter.feature_audit import print_manifest  # noqa: E402
from src.arbiter.gate_arms import BaselineArms  # noqa: E402
from src.arbiter.jev_client import cost_usd  # noqa: E402

CORPUS = "~/hokusai-data/arbiter-corpus"
SLICE = "~/.hokusai-private/hok-3028-slice.json"
PRIVATE = "~/.hokusai-private/hok-3028-arm5-v2"
JEV_DATASET = "~/hokusai-data/arbiter-datasets/rr-time-2026-02-01-h30-cr020"
ARM5 = v2.VARIANT
ARM5_OLD = "rework_risk_0_1_0"
ARM3 = "frontier_llm"
ARM4 = "jev_steelman"
# Arm 4 through its gate adapter, on every evaluated row (needs ``--jev-heldout-cache``).
ARM4_ALL = "jev_steelman.all_rows"
ARM2 = "jit_gbm"
RESAMPLES = 2000
SEED = 20261130

# Everything tried, in two model families. The frozen arm is whichever of these
# ``rework_risk_v2_arm.FROZEN`` equals; it is also run through the gate adapter.
ALL = ("feature_logit", "llm_logit", "llm_composite", "llm_answers")
CANDIDATES: dict[str, v2.Config] = {
    "logistic.features+llm": v2.Config("logistic", ALL),
    "logistic.llm": v2.Config("logistic", ALL[1:]),
    "logistic.features+stated": v2.Config("logistic", ("feature_logit", "llm_logit")),
    "logistic.stated": v2.Config("logistic", ("llm_logit",)),
    "boosted.features+llm": v2.Config("boosted", ALL),
    "boosted.raw_features+llm": v2.Config("boosted", ("features", *ALL[1:])),
}


def jev_records(cache: Path) -> list[dict[str, Any]]:
    """Return a Jev cache's records, without the lines a crash cut short."""
    records = []
    if cache.exists():
        with open(cache) as f:
            for line in f:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return records


def jev_spend(cache: Path) -> float:
    """USD spent on every answer in a Jev cache, at the client's price."""
    return sum(
        cost_usd(int(r["usage"]["input_tokens"])) for r in jev_records(cache) if "usage" in r
    )


def arm4_counts(
    keys: list[tuple[str, int]], calibration: Path, heldout: Path, max_usd: float
) -> dict[str, Any]:
    """Where arm 4's answer for each evaluated row came from, and what asking cost."""
    wanted = set(keys)
    before = {k for k, v in jg.read_composites([calibration]).items() if k in wanted}
    asked: dict[tuple[str, int], str] = {}
    for r in jev_records(heldout):
        key = (r["repo"], int(r["pr_number"]))
        if key in wanted and key not in before and jev_arm.is_current(r):
            if "answers" in r:
                asked[key] = "answered"
            elif "error" in r:
                asked.setdefault(key, str(r["error"]))
    found = jg.read_composites([calibration, heldout])
    reasons: dict[str, int] = {}
    for reason in asked.values():
        if reason != "answered":
            reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "evaluated_rows": len(keys),
        "answered_before_this_run": len(before),
        "asked": len(asked),
        "asked_and_answered": sum(v == "answered" for v in asked.values()),
        "asked_and_unscorable": reasons,
        "never_settled": sum(k not in found for k in keys),
        "on_median_composite": sum(found.get(k) is None for k in keys),
        "usd_spent": round(jev_spend(heldout), 4),
        "usd_cap": max_usd,
    }


def fast_capture(y: np.ndarray, score: np.ndarray, w: np.ndarray) -> float | None:
    """``eval_llm_dev.capture`` without the loop, for the bootstrap. Tested equal to it."""
    positives = float((w * y).sum())
    if positives == 0:
        return None
    order = np.argsort(-score, kind="stable")
    score, y, w = score[order], y[order], w[order]
    group = np.cumsum(np.r_[True, score[1:] != score[:-1]]) - 1
    mass = np.bincount(group, w)
    caught = np.bincount(group, w * y)
    room = bl.TOP_FRACTION * w.sum() - (np.cumsum(mass) - mass)
    return float((np.clip(room / mass, 0.0, 1.0) * caught).sum() / positives)


def _dist(values: list[float]) -> dict[str, Any]:
    q = np.percentile(values, [0, 25, 50, 75, 100])
    return {
        "repos": len(values),
        **dict(zip(("min", "p25", "median", "p75", "max"), map(float, q))),
    }


def _ci(values: list[float]) -> list[float] | None:
    if not values:
        return None
    return [float(np.percentile(values, 2.5)), float(np.percentile(values, 97.5))]


def summarize(
    frame: pd.DataFrame,
    names: list[str],
    calibrated: list[str],
    resamples: int,
    *,
    include_lower_count: bool = False,
) -> dict[str, Any]:
    """Metrics per arm and arm 5 v2 minus each arm, on the rows every listed arm scored."""
    frame = frame.dropna(subset=[f"score.{n}" for n in names])
    groups = [g for _, g in frame.groupby("repo") if g["label"].sum() >= MIN_REPO_POSITIVES]
    if not groups:
        return {"rows": int(len(frame)), "positives": int(frame["label"].sum()), "repos": 0}
    kept = pd.concat(groups)
    arrays = [
        (
            g["label"].to_numpy(float),
            g["weight"].to_numpy(float),
            {n: g[f"score.{n}"].to_numpy(float) for n in names},
            {n: g[f"probability.{n}"].to_numpy(float) for n in calibrated},
        )
        for g in groups
    ]

    def values(y: np.ndarray, w: np.ndarray, s: dict, p: dict, fn: Any) -> dict[tuple, Any]:
        out: dict[tuple, Any] = {("capture", n): fn(y, s[n], w) for n in names}
        for n in calibrated:
            out[("brier", n)] = brier(y, p[n], w)
            out[("ece", n)] = ece(y, p[n], w)
        return out

    point = [values(y, w, s, p, capture) for y, w, s, p in arrays]
    arm4 = next((n for n in names if n in (ARM4, ARM4_ALL)), None)
    keys = list(point[0])
    rng = np.random.default_rng(SEED)
    draws: dict[tuple, list[float]] = {}
    ratio: list[float] = []
    for _ in range(resamples):
        got = []
        for i in rng.integers(0, len(arrays), len(arrays)):
            y, w, s, p = arrays[i]
            pick = rng.integers(0, len(y), len(y))
            if (y[pick] * w[pick]).sum() == 0:
                continue  # the gate's rule: a drawn repo with no positives is left out
            got.append(
                values(
                    y[pick],
                    w[pick],
                    {n: v[pick] for n, v in s.items()},
                    {n: v[pick] for n, v in p.items()},
                    fast_capture,
                )
            )
        if not got:
            continue
        mean = {k: float(np.mean([g[k] for g in got])) for k in keys}
        for metric, n in keys:
            if n != ARM5:
                draws.setdefault((metric, n), []).append(mean[(metric, ARM5)] - mean[(metric, n)])
        if arm4 and mean[("capture", arm4)] > 0:
            ratio.append(mean[("capture", ARM5)] / mean[("capture", arm4)])

    y_all, w_all = kept["label"].to_numpy(float), kept["weight"].to_numpy(float)
    arms: dict[str, Any] = {}
    for n in names:
        per_repo = [v[("capture", n)] for v in point]
        arms[n] = {
            "macro_top_decile_capture": float(np.mean(per_repo)),
            "pooled_top_decile_capture": capture(y_all, kept[f"score.{n}"].to_numpy(float), w_all),
            "per_repo_top_decile_capture": _dist(per_repo),
        }
        if n in calibrated:
            arms[n]["macro_brier"] = float(np.mean([v[("brier", n)] for v in point]))
            arms[n]["macro_ece"] = float(np.mean([v[("ece", n)] for v in point]))
    paired: dict[str, Any] = {}
    mine = [v[("capture", ARM5)] for v in point]
    for n in names:
        if n == ARM5:
            continue
        theirs = [v[("capture", n)] for v in point]
        diffs = [a - b for a, b in zip(mine, theirs, strict=True)]
        entry: dict[str, Any] = {
            "difference": float(np.mean(diffs)),
            "ci95": _ci(draws.get(("capture", n), [])),
            "repos_arm5_higher": int(sum(d > 0 for d in diffs)),
            "repos": len(diffs),
            "per_repo_difference": _dist(diffs),
        }
        if include_lower_count:
            entry["repos_arm5_lower"] = int(sum(d < 0 for d in diffs))
        if n in calibrated:
            for metric in ("brier", "ece"):
                entry[f"{metric}_difference"] = (
                    arms[ARM5][f"macro_{metric}"] - arms[n][f"macro_{metric}"]
                )
                entry[f"{metric}_difference_ci95"] = _ci(draws.get((metric, n), []))
        if n == arm4:
            entry["ratio"] = float(np.mean(mine) / np.mean(theirs)) if np.mean(theirs) > 0 else None
            entry["ratio_ci95"] = _ci(ratio)
        paired[f"arm5_v2_minus_{n}"] = entry
    return {
        "rows": int(len(kept)),
        "positives": int(kept["label"].sum()),
        "population_rows": int(round(w_all.sum())),
        "repos": len(groups),
        "arms": arms,
        "paired": paired,
    }


def _round(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, dict):
        return {k: _round(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_round(v) for v in value]
    return value


def _pooled(value: Any) -> Any:
    """Drop the per-repo distributions: what is left is macro and pooled numbers and counts."""
    if isinstance(value, dict):
        return {k: _pooled(v) for k, v in value.items() if not k.startswith("per_repo_")}
    return value


def predictions(args: argparse.Namespace) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Score the answered sample of every held-out repo under every arm."""
    corpus = Path(args.corpus_root).expanduser()
    slice_file = Path(args.slice).expanduser()
    private = Path(args.private_dir).expanduser()
    rows = development_rows(corpus, slice_file, private / "dev-rows.parquet").reset_index(drop=True)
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
    reader = v2.Reader(
        cache=private / "llm-scores.jsonl",
        reuse=[Path(p).expanduser() for p in v2.DEFAULT_REUSE],
        max_usd=None,
        offline=True,
    )
    start = pd.Timestamp(args.eval_from, tz="UTC")
    end = pd.Timestamp(args.eval_until, tz="UTC")
    cutoff = pd.Timestamp(la.KNOWLEDGE_CUTOFF, tz="UTC") + pd.Timedelta(days=1)
    trainable = (rows["as_of"] + pd.Timedelta(days=gate.PRIMARY_HORIZON) <= start).to_numpy()
    in_eval = ((rows["as_of"] >= start) & (rows["as_of"] < end)).to_numpy()
    primary = ~rows[gate.DEPENDENCY_BOT_COLUMN].fillna(False).astype(bool).to_numpy()
    primary &= (rows[la.BOT_COLUMN] != True).to_numpy()  # noqa: E712 - None means unknown
    repo = rows["repo"].to_numpy()
    y = rows["label"].to_numpy(dtype=float)
    period = np.where(rows["as_of"] >= cutoff, "after", "before")

    sampled = np.zeros(len(rows), dtype=bool)
    sampled[v2.training_sample(rows)] = True
    L_all, known_all = reader.read(rows[sampled], corpus)
    answered = np.zeros(len(rows), dtype=bool)
    answered[np.flatnonzero(sampled)[known_all]] = True
    # A sample row the model could not answer stays in: arm 5 gives it the fallback.
    settled = set(v2.read_answers([*reader.reuse, reader.cache]))
    is_settled = np.array(
        [
            s and (r, int(n)) in settled
            for s, r, n in zip(sampled, repo, rows["pr_number"], strict=True)
        ]
    )
    scored = is_settled & in_eval & primary
    cell = pd.DataFrame({"repo": repo, "label": y, "period": period})
    population = cell[in_eval & primary].groupby(["repo", "label", "period"]).size()
    taken = cell[scored].groupby(["repo", "label", "period"]).size()
    weight = (population / taken).reindex(pd.MultiIndex.from_frame(cell[scored])).to_numpy()

    jev = None
    if args.jev_cache:
        jev = jev_scores(
            rows,
            args.jev_cache.expanduser(),
            Path(args.jev_dataset).expanduser(),
            slice_file,
            args.jev_n,
        )

    names = [*BaselineArms._ROLES, ARM5_OLD, ARM3, ARM4, ARM4_ALL, ARM5, *CANDIDATES]
    score = {n: np.full(len(rows), np.nan) for n in names}
    probability = {n: np.full(len(rows), np.nan) for n in names}
    X = bl._numeric(rows[list(columns)], context.categories).to_numpy()
    w = rows["sample_weight"].to_numpy(dtype=float)
    arm4_missing = 0
    arm4_dropped = 0
    arm4_fit_rows: list[int] = []
    key = list(zip(repo, rows["pr_number"].astype(int), strict=True))
    for fold, held_out in enumerate(sorted(set(repo)), 1):
        train_ix = np.flatnonzero(trainable & (repo != held_out))
        eval_ix = np.flatnonzero(scored & (repo == held_out))
        if len(eval_ix) == 0:
            continue
        train = gate.arm_frame(rows.iloc[train_ix], columns, content)
        train["label"] = rows["label"].to_numpy()[train_ix]
        train["sample_weight"] = w[train_ix]
        evaluation = gate.arm_frame(rows.iloc[eval_ix], columns, content)

        baselines = BaselineArms()
        for n, f in baselines.score(baselines.fit(train, context), evaluation, context).items():
            score[n][eval_ix] = f["score"].to_numpy()
            if "probability" in f:
                probability[n][eval_ix] = f["probability"].to_numpy()

        old = rr.ReworkRiskArm()
        f = old.score(old.fit(train, context), evaluation, context)[rr.VARIANT]
        score[ARM5_OLD][eval_ix] = f["score"].to_numpy()
        probability[ARM5_OLD][eval_ix] = f["probability"].to_numpy()

        arm = v2.ReworkRiskV2Arm(reader=reader)
        f = arm.score(arm.fit(train, context), evaluation, context)[ARM5]
        score[ARM5][eval_ix] = f["score"].to_numpy()
        probability[ARM5][eval_ix] = f["probability"].to_numpy()

        # The candidates, from the same parts the adapter fits.
        Xt, yt, wt, rt = (
            X[train_ix],
            rows["label"].to_numpy()[train_ix],
            w[train_ix],
            repo[train_ix],
        )
        sample = v2.training_sample(train)
        Lt, kt = reader.read(train.iloc[sample], corpus)
        logit = v2.cross_fit_feature_logit(Xt, yt, wt, rt, sample)
        sw = v2.sample_weights(train, sample)
        features = v2._fit_features(Xt, yt, wt)
        fallback = v2.Logistic.fit(logit[:, None], yt[sample], sw, {"C": 1.0, "max_iter": 2000})
        Le, ke = reader.read(evaluation, corpus)
        for n, config in CANDIDATES.items():
            stacker = v2.fit_stacker(
                config, logit[kt], Xt[sample][kt], Lt[kt], yt[sample][kt], sw[kt], rt[sample][kt]
            )
            fitted = v2.Fitted(columns, config, features, stacker, fallback)
            score[n][eval_ix] = fitted.log_odds(X[eval_ix], Le, ke)
            probability[n][eval_ix] = 1 / (1 + np.exp(-score[n][eval_ix]))

        # Arm 3: the stated probability as given, ties ordered by the composite.
        stated = 1 / (1 + np.exp(-Le[:, 0]))
        score[ARM3][eval_ix] = np.where(ke, stated + la.TIE_BREAK * Le[:, 1], np.nan)
        probability[ARM3][eval_ix] = np.where(ke, stated, np.nan)

        if jev is not None:
            # Arm 4's steelman rule: isotonic calibration fitted on the training rows only.
            fit_ix = train_ix[~np.isnan(jev[train_ix])]
            have = eval_ix[~np.isnan(jev[eval_ix])]
            if len(have):
                isotonic = IsotonicRegression(y_min=0, y_max=1, out_of_bounds="clip")
                isotonic.fit(jev[fit_ix], y[fit_ix])
                score[ARM4][have] = jev[have]
                probability[ARM4][have] = isotonic.predict(jev[have])
        if args.jev_cache and args.jev_heldout_cache:
            # Arm 4 as the gate will run it: the registered adapter, every evaluated row.
            # Without a spend cap it asks nothing and the fold is skipped if a row is missing.
            # The cap is on the whole cache: each fold may spend only what is left of it.
            heldout_cache = args.jev_heldout_cache.expanduser()
            arm4 = jg.JevSteelmanArm(
                cache=heldout_cache,
                calibration=args.jev_cache.expanduser(),
                max_usd=max(args.jev_max_usd - jev_spend(heldout_cache), 0.0),
            )
            # No evaluated row of any fold may calibrate arm 4, whatever the fold rule says.
            calibrating = ~scored[train_ix]
            arm4_dropped += int((~calibrating & ~np.isnan(jev[train_ix])).sum())
            try:
                fitted4 = arm4.fit(train[calibrating], context)
                f = arm4.score(fitted4, evaluation, context)[jg.VARIANT]
            except RuntimeError as error:
                print(f"fold {fold}: arm 4 did not finish: {error}", file=sys.stderr, flush=True)
                arm4_missing += len(eval_ix)
            else:
                arm4_fit_rows.append(fitted4.calibration_rows)
                score[ARM4_ALL][eval_ix] = f["score"].to_numpy()
                probability[ARM4_ALL][eval_ix] = f["probability"].to_numpy()
        print(f"fold {fold} done", file=sys.stderr, flush=True)

    frame = pd.DataFrame(
        {"repo": repo[scored], "label": y[scored], "period": period[scored], "weight": weight}
    )
    for n in names:
        frame[f"score.{n}"] = score[n][scored]
        frame[f"probability.{n}"] = probability[n][scored]
    counts = {
        "development_repos": len(set(repo)),
        "sample_rows": int(sampled.sum()),
        "sample_rows_answered": int(answered.sum()),
        "sample_rows_unanswerable": int((is_settled & ~answered).sum()),
        "sample_rows_not_asked": int((sampled & ~is_settled).sum()),
        "stacker_training_rows": int((sampled & trainable).sum()),
        "evaluated_rows": int(scored.sum()),
        "evaluated_positives": int(y[scored].sum()),
        "evaluated_rows_on_fallback": int((scored & ~answered).sum()),
        "evaluated_rows_in_folds_arm4_did_not_finish": int(arm4_missing),
    }
    if args.jev_cache and args.jev_heldout_cache:
        calibration = args.jev_cache.expanduser()
        answered4 = jg.read_composites([calibration])
        counts["arm4_all_rows"] = {
            **arm4_counts(
                [key[i] for i in np.flatnonzero(scored)],
                calibration,
                args.jev_heldout_cache.expanduser(),
                args.jev_max_usd,
            ),
            "calibration": {
                "rule": "isotonic on the fold's training rows that arm 4 answered before this "
                "run; evaluated rows of every fold are dropped first; no training row is asked",
                "answered_rows_in_calibration_cache": sum(
                    v is not None for v in answered4.values()
                ),
                "of_those_evaluated_rows_never_fitted_on": sum(
                    answered4.get(key[i]) is not None for i in np.flatnonzero(scored)
                ),
                "fit_rows_dropped_for_being_evaluated_rows": arm4_dropped,
                "fit_rows_per_fold_min": min(arm4_fit_rows, default=0),
                "fit_rows_per_fold_max": max(arm4_fit_rows, default=0),
            },
        }
    return frame, counts


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--corpus-root", default=CORPUS)
    p.add_argument("--slice", default=SLICE, help="sealed slice file (read, never echoed)")
    p.add_argument("--private-dir", default=PRIVATE, help="private caches; names repos")
    p.add_argument("--eval-from", default="2026-02-01")
    p.add_argument("--eval-until", default="2026-08-01")
    p.add_argument("--jev-cache", type=Path, help="arm 4's private development answers")
    p.add_argument("--jev-dataset", default=JEV_DATASET)
    p.add_argument(
        "--jev-heldout-cache",
        type=Path,
        help="private cache for arm 4's answers on the evaluated rows; turns on the all-rows run",
    )
    p.add_argument(
        "--jev-max-usd",
        type=float,
        default=0.0,
        help="most arm 4 may spend asking about evaluated rows it has not answered (default: ask "
        "nothing; needs TYPESAFE_API_KEY when above zero)",
    )
    p.add_argument("--jev-n", type=int, default=40_000)
    p.add_argument("--refit", action="store_true", help="ignore cached fold predictions")
    p.add_argument("--resamples", type=int, default=RESAMPLES)
    p.add_argument("--public-out", type=Path)
    args = p.parse_args(argv)

    private = Path(args.private_dir).expanduser()
    cached, cached_counts = private / "dev-predictions.parquet", private / "dev-counts.json"
    if cached.exists() and cached_counts.exists() and not args.refit:
        frame, counts = pd.read_parquet(cached), json.loads(cached_counts.read_text())
    else:
        frame, counts = predictions(args)
        frame.to_parquet(cached, index=False)
        cached.chmod(0o600)
        cached_counts.write_text(json.dumps(counts))

    probabilities = [ARM2, "jit_lr", ARM5_OLD, ARM3, ARM5]
    main_arms = [*BaselineArms._ROLES, ARM5_OLD, ARM3, ARM5]
    scopes = {"all": ("before", "after"), "after_cutoff": ("after",), "before_cutoff": ("before",)}
    result: dict[str, Any] = {
        "issue": "HOK-3028",
        "arm_id": v2.ARM_ID,
        "arm_version": v2.ARM_VERSION,
        "frozen_sha256": v2.frozen_sha256(),
        "frozen_stacker": v2.FROZEN.identity(),
        "frontier_model": {
            "arm_version": la.ARM_VERSION,
            "frozen_sha256": la.frozen_sha256(),
            "model": la.MODEL,
            "effort": la.EFFORT,
            "knowledge_cutoff": la.KNOWLEDGE_CUTOFF,
        },
        "target": {
            "definition_version": gate.GATE_TARGET_DEFINITION,
            "horizon_days": gate.PRIMARY_HORIZON,
        },
        "folds": {
            "rule": "leave one development repo out; train on the others' rows with as_of + "
            "horizon <= eval_from; evaluate the held-out repo's answered sample in "
            "[eval_from, eval_until), weighted back to the population",
            "eval_from": args.eval_from,
            "eval_until": args.eval_until,
        },
        "sample": {"negative_fraction": v2.NEGATIVE_FRACTION, **counts},
        "min_repo_positives": MIN_REPO_POSITIVES,
        "chance_top_decile_capture": bl.TOP_FRACTION,
        "bootstrap": {"resamples": args.resamples, "seed": SEED},
    }
    for scope, periods in scopes.items():
        part = frame[frame["period"].isin(periods)]
        result[scope] = summarize(part, main_arms, probabilities, args.resamples)
        if frame[f"score.{ARM4}"].notna().any():
            # Arm 4 answered a random development sample: compare on the rows both arms have.
            # The weights are redone for that subset.
            sub = part[part[f"score.{ARM4}"].notna()].copy()
            keys = ["repo", "label", "period"]
            scale = part.groupby(keys)["weight"].sum() / sub.groupby(keys)["weight"].sum()
            sub["weight"] *= scale.reindex(pd.MultiIndex.from_frame(sub[keys])).to_numpy()
            result[scope]["arm4_sample"] = summarize(
                sub,
                [ARM4, ARM2, ARM5_OLD, ARM3, ARM5],
                [ARM4, ARM2, ARM5_OLD, ARM5],
                args.resamples,
            )
        if frame[f"score.{ARM4_ALL}"].notna().all():
            result[scope]["arm4_all_rows"] = _pooled(
                summarize(
                    part,
                    [ARM4_ALL, ARM2, ARM5_OLD, ARM3, ARM5],
                    [ARM4_ALL, ARM2, ARM5_OLD, ARM5],
                    args.resamples,
                )
            )
            # For reference: arm 4 in the role of arm 5, against arm 2, on the same rows.
            swapped = part.drop(columns=[f"score.{ARM5}", f"probability.{ARM5}"]).rename(
                columns={
                    f"score.{ARM4_ALL}": f"score.{ARM5}",
                    f"probability.{ARM4_ALL}": f"probability.{ARM5}",
                }
            )
            reference = _pooled(summarize(swapped, [ARM2, ARM5], [ARM2, ARM5], args.resamples))
            entry = reference["paired"][f"arm5_v2_minus_{ARM2}"]
            entry["repos_arm4_higher"] = entry.pop("repos_arm5_higher")
            result[scope]["arm4_all_rows"]["arm4_minus_jit_gbm"] = entry
        print(f"{scope} summarized", file=sys.stderr, flush=True)
    # Selection: every candidate in the role of arm 5 v2, against arm 2 and arm 3, on all rows.
    selection = {}
    for n in CANDIDATES:
        swapped = frame.drop(columns=[f"score.{ARM5}", f"probability.{ARM5}"]).rename(
            columns={f"score.{n}": f"score.{ARM5}", f"probability.{n}": f"probability.{ARM5}"}
        )
        entry = {}
        for scope, periods in scopes.items():
            s = summarize(
                swapped[swapped["period"].isin(periods)], [ARM2, ARM3, ARM5], [ARM5], args.resamples
            )
            entry[scope] = {
                "macro_top_decile_capture": s["arms"][ARM5]["macro_top_decile_capture"],
                "macro_brier": s["arms"][ARM5]["macro_brier"],
                "macro_ece": s["arms"][ARM5]["macro_ece"],
                "minus_arm2": {
                    k: s["paired"][f"arm5_v2_minus_{ARM2}"][k] for k in ("difference", "ci95")
                },
                "minus_arm3": {
                    k: s["paired"][f"arm5_v2_minus_{ARM3}"][k] for k in ("difference", "ci95")
                },
            }
        selection[n] = {"stacker": CANDIDATES[n].identity(), **entry}
        print(f"candidate {n} summarized", file=sys.stderr, flush=True)
    result["candidates"] = selection
    result = _round(result)
    if args.public_out:
        args.public_out.parent.mkdir(parents=True, exist_ok=True)
        args.public_out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
