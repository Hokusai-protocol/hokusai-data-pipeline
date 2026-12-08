#!/usr/bin/env python3
# ruff: noqa: T201, N806, PLR0915 - a CLI prints; X is a matrix; main is one sequence
"""Compare cheaper reader models with the frontier reader in rework-risk/0.2.0 (HOK-3028).

Usage:
  python scripts/arbiter/eval_cheaper_readers.py \
    --public-out docs/arbiter/hok-3028-cheaper-readers.json

No model is called here: answers come from the caches ``run_cheaper_readers.py``
filled and from the frontier reader's caches. Development repos only.

The recipe is the frozen 0.2.0 one, refitted per reader: a logistic regression
on the feature model's log-odds and the log-odds of the reader's stated
probability (``rework_risk_v2_arm.FROZEN``). Rows, folds, weights and the
bootstrap are those of ``eval_arm5_v2_dev.py``: each development repo is held
out in turn, the stacker is fitted on the other repos' answered sample rows
whose label window closed by ``--eval-from``, and the held-out repo's answered
sample is scored. The evaluated rows are the ones the frontier reader settled,
for every reader.

Rules fixed before any cheaper answer was read:

* A row a cheaper reader did not answer (unparseable, refused, cut off) gets the
  frozen recipe's fallback in the stacked score: the feature-only logistic.
* In the raw stated-probability ranking such a row is ranked last.
* The mean stated probability is taken over answered rows.
* "Adoptable": stacked macro top-decile capture on all held-out rows no more
  than 3 points below the frontier reader's, and the lower bound of the paired
  95% interval (cheaper minus frontier) above -8 points.

Output holds pooled numbers and repo counts, never repo names.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter import eval_arm5_v2_dev as base  # noqa: E402
from scripts.arbiter.run_cheaper_readers import cache_summary, cached_development_rows  # noqa: E402
from src.arbiter import baselines as bl  # noqa: E402
from src.arbiter import cheaper_readers as cr  # noqa: E402
from src.arbiter import gate  # noqa: E402
from src.arbiter import llm_arm as la  # noqa: E402
from src.arbiter import rework_risk_v2_arm as v2  # noqa: E402
from src.arbiter.feature_audit import print_manifest  # noqa: E402

FRONTIER = "frontier"
# ``base.summarize`` reports its ARM5 column minus every other, so the cheaper reader takes
# that column and the frontier reader is the other.
CHEAPER = base.ARM5
WITHIN_PP = 0.03
LOWER_BOUND_PP = -0.08
UNANSWERED_RAW_SCORE = -1.0


def predictions(args: argparse.Namespace, readers: list[cr.ReaderModel]) -> pd.DataFrame:
    """Score the frontier reader's evaluated rows under every reader, stacked and raw."""
    corpus = Path(args.corpus_root).expanduser()
    frontier_private = Path(args.frontier_private).expanduser()
    private = Path(args.private_dir).expanduser()
    rows = cached_development_rows(
        corpus,
        Path(args.slice).expanduser(),
        frontier_private / "dev-rows.parquet",
        deepseek=any(r in (cr.DEEPSEEK, cr.DEEPSEEK_SAIL) for r in readers),
    ).reset_index(drop=True)
    manifest = print_manifest()["entries"]
    columns = tuple(c for c in rows.columns if c.startswith("feature.") and ".content." not in c)
    categories = {
        e["name"]: e["categories"]
        for e in manifest
        if e["kind"] == "category" and "categories" in e
    }
    sources = {
        FRONTIER: v2.Reader(
            cache=frontier_private / "llm-scores.jsonl",
            reuse=[Path(p).expanduser() for p in v2.DEFAULT_REUSE],
            max_usd=None,
            offline=True,
        )
    }
    for reader in readers:
        sources[reader.name] = v2.Reader(
            cache=cr.cache_path(reader, private), reuse=(), max_usd=None, offline=True
        )

    start = pd.Timestamp(args.eval_from, tz="UTC")
    end = pd.Timestamp(args.eval_until, tz="UTC")
    trainable = (rows["as_of"] + pd.Timedelta(days=gate.PRIMARY_HORIZON) <= start).to_numpy()
    in_eval = ((rows["as_of"] >= start) & (rows["as_of"] < end)).to_numpy()
    primary = ~rows[gate.DEPENDENCY_BOT_COLUMN].fillna(False).astype(bool).to_numpy()
    primary &= (rows[la.BOT_COLUMN] != True).to_numpy()  # noqa: E712 - None means unknown
    repo = rows["repo"].to_numpy()
    y = rows["label"].to_numpy(dtype=float)

    sampled = np.zeros(len(rows), dtype=bool)
    sampled[v2.training_sample(rows)] = True
    frontier = sources[FRONTIER]
    settled = set(v2.read_answers([*frontier.reuse, frontier.cache]))
    is_settled = np.array(
        [
            s and (r, int(n)) in settled
            for s, r, n in zip(sampled, repo, rows["pr_number"], strict=True)
        ]
    )
    scored = is_settled & in_eval & primary
    # Weights as in eval_arm5_v2_dev, with its period split (the frontier reader's cutoff).
    cutoff = pd.Timestamp(la.KNOWLEDGE_CUTOFF, tz="UTC") + pd.Timedelta(days=1)
    period = np.where(rows["as_of"] >= cutoff, "after", "before")
    cell = pd.DataFrame({"repo": repo, "label": y, "period": period})
    population = cell[in_eval & primary].groupby(["repo", "label", "period"]).size()
    taken = cell[scored].groupby(["repo", "label", "period"]).size()
    weight = (population / taken).reindex(pd.MultiIndex.from_frame(cell[scored])).to_numpy()

    names = list(sources)
    stacked = {n: np.full(len(rows), np.nan) for n in names}
    raw = {n: np.full(len(rows), np.nan) for n in names}
    stated = {n: np.full(len(rows), np.nan) for n in names}
    train_unanswered = {n: 0 for n in names}
    X = bl._numeric(rows[list(columns)], categories).to_numpy()
    w = rows["sample_weight"].to_numpy(dtype=float)
    for fold, held_out in enumerate(sorted(set(repo)), 1):
        train_ix = np.flatnonzero(trainable & (repo != held_out))
        eval_ix = np.flatnonzero(scored & (repo == held_out))
        if len(eval_ix) == 0:
            continue
        train = rows.iloc[train_ix]
        Xt, yt, wt, rt = (
            X[train_ix],
            rows["label"].to_numpy()[train_ix],
            w[train_ix],
            repo[train_ix],
        )
        # The parts that do not depend on the reader, fitted once: as ReworkRiskV2Arm.fit.
        sample = v2.training_sample(train)
        logit = v2.cross_fit_feature_logit(Xt, yt, wt, rt, sample)
        sw = v2.sample_weights(train, sample)
        features = v2._fit_features(Xt, yt, wt)
        fallback = v2.Logistic.fit(logit[:, None], yt[sample], sw, {"C": 1.0, "max_iter": 2000})
        evaluation = rows.iloc[eval_ix]
        for n, source in sources.items():
            Lt, kt = source.read(train.iloc[sample], corpus)
            stacker = v2.fit_stacker(
                v2.FROZEN, logit[kt], Xt[sample][kt], Lt[kt], yt[sample][kt], sw[kt], rt[sample][kt]
            )
            fitted = v2.Fitted(columns, v2.FROZEN, features, stacker, fallback)
            Le, ke = source.read(evaluation, corpus)
            stacked[n][eval_ix] = fitted.log_odds(X[eval_ix], Le, ke)
            p = 1 / (1 + np.exp(-Le[:, 0]))
            raw[n][eval_ix] = np.where(ke, p + la.TIE_BREAK * Le[:, 1], UNANSWERED_RAW_SCORE)
            stated[n][eval_ix] = np.where(ke, p, np.nan)
            train_unanswered[n] = max(train_unanswered[n], int((~kt).sum()))
        print(f"fold {fold} done", file=sys.stderr, flush=True)

    frame = pd.DataFrame(
        {
            "repo": repo[scored],
            "label": y[scored],
            "as_of": rows["as_of"].to_numpy()[scored],
            "weight": weight,
        }
    )
    for n in names:
        frame[f"stacked.{n}"] = stacked[n][scored]
        frame[f"raw.{n}"] = raw[n][scored]
        frame[f"stated.{n}"] = stated[n][scored]
    frame.attrs["counts"] = {
        "development_repos": len(set(repo)),
        "sample_rows": int(sampled.sum()),
        "stacker_training_rows": int((sampled & trainable).sum()),
        "evaluated_rows": int(scored.sum()),
        "evaluated_positives": int(y[scored].sum()),
        "largest_fold_training_rows_unanswered": train_unanswered,
    }
    return frame


def compare(frame: pd.DataFrame, kind: str, reader: str, resamples: int) -> dict[str, Any]:
    """Return ``base.summarize`` for one reader against the frontier reader on ``frame``."""
    part = pd.DataFrame(
        {
            "repo": frame["repo"],
            "label": frame["label"],
            "weight": frame["weight"],
            f"score.{FRONTIER}": frame[f"{kind}.{FRONTIER}"],
            f"score.{CHEAPER}": frame[f"{kind}.{reader}"],
        }
    )
    calibrated = []
    if kind == "stacked":
        calibrated = [FRONTIER, CHEAPER]
        for n in calibrated:
            part[f"probability.{n}"] = 1 / (1 + np.exp(-part[f"score.{n}"]))
    s = base.summarize(part, [FRONTIER, CHEAPER], calibrated, resamples, include_lower_count=True)
    if not s.get("repos"):
        return s
    paired = s["paired"][f"arm5_v2_minus_{FRONTIER}"]
    out: dict[str, Any] = {
        "rows": s["rows"],
        "positives": s["positives"],
        "repos": s["repos"],
        "frontier_capture": s["arms"][FRONTIER]["macro_top_decile_capture"],
        "cheaper_capture": s["arms"][CHEAPER]["macro_top_decile_capture"],
        "cheaper_minus_frontier": paired["difference"],
        "ci95": paired["ci95"],
        "repos_cheaper_higher": paired["repos_arm5_higher"],
        "repos_cheaper_lower": paired["repos_arm5_lower"],
    }
    if kind == "stacked":
        for metric in ("brier", "ece"):
            out[f"frontier_{metric}"] = s["arms"][FRONTIER][f"macro_{metric}"]
            out[f"cheaper_{metric}"] = s["arms"][CHEAPER][f"macro_{metric}"]
            out[f"{metric}_cheaper_minus_frontier"] = paired[f"{metric}_difference"]
            out[f"{metric}_ci95"] = paired[f"{metric}_difference_ci95"]
    return out


def stated_against_truth(frame: pd.DataFrame, reader: str) -> dict[str, Any]:
    """Return the weighted mean stated probability and the true rate on answered rows."""
    answered = frame[f"stated.{reader}"].notna()
    part = frame[answered]
    return {
        "answered_rows": int(answered.sum()),
        "mean_stated_probability": float(
            np.average(part[f"stated.{reader}"], weights=part["weight"])
        ),
        "true_rate": float(np.average(part["label"], weights=part["weight"])),
    }


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--readers", nargs="+", default=sorted(cr.READERS), choices=sorted(cr.READERS))
    p.add_argument("--corpus-root", default=base.CORPUS)
    p.add_argument("--slice", default=base.SLICE, help="sealed slice file (read, never echoed)")
    p.add_argument("--frontier-private", default=base.PRIVATE)
    p.add_argument("--private-dir", default=cr.DEFAULT_PRIVATE)
    p.add_argument("--eval-from", default="2026-02-01")
    p.add_argument("--eval-until", default="2026-08-01")
    p.add_argument("--refit", action="store_true", help="ignore cached fold predictions")
    p.add_argument("--resamples", type=int, default=base.RESAMPLES)
    p.add_argument(
        "--pilots",
        nargs="*",
        default=[],
        choices=sorted(cr.READERS),
        help="readers asked about a few rows only: their requests are reported, not evaluated",
    )
    p.add_argument("--public-out", type=Path)
    args = p.parse_args(argv)

    readers = [cr.READERS[n] for n in args.readers]
    private = Path(args.private_dir).expanduser()
    cached = private / ("dev-predictions." + "+".join(args.readers) + ".parquet")
    counts_file = cached.with_suffix(".counts.json")
    if cached.exists() and counts_file.exists() and not args.refit:
        frame, counts = pd.read_parquet(cached), json.loads(counts_file.read_text())
    else:
        frame = predictions(args, readers)
        counts = frame.attrs.pop("counts")
        frame.to_parquet(cached, index=False)
        cached.chmod(0o600)
        counts_file.write_text(json.dumps(counts))

    result: dict[str, Any] = {
        "issue": "HOK-3028",
        "experiment": "cheaper readers for rework-risk/0.2.0; not a gate arm",
        "recipe": {"arm_version": v2.ARM_VERSION, "stacker": v2.FROZEN.identity()},
        "frontier_reader": {
            "model": la.MODEL,
            "effort": la.EFFORT,
            "knowledge_cutoff": la.KNOWLEDGE_CUTOFF,
        },
        "folds": {"eval_from": args.eval_from, "eval_until": args.eval_until},
        "sample": counts,
        "bootstrap": {"resamples": args.resamples, "seed": base.SEED},
        "decision_rule": {
            "stacked_capture_no_more_than_below_frontier": WITHIN_PP,
            "paired_ci95_lower_bound_above": LOWER_BOUND_PP,
        },
        "unanswered_rows": {
            "stacked": "the frozen recipe's feature-only fallback",
            "raw_stated_probability": "ranked last",
        },
        "frontier_stated_against_truth": stated_against_truth(frame, FRONTIER),
        "readers": {},
    }
    for reader in readers:
        n = reader.name
        cutoff = pd.Timestamp(reader.knowledge_cutoff, tz="UTC") + pd.Timedelta(days=1)
        as_of = pd.to_datetime(frame["as_of"], utc=True)
        scopes = {"all": frame, "after_own_cutoff": frame[as_of >= cutoff]}
        entry: dict[str, Any] = {
            "model": reader.model,
            "provider": reader.provider,
            "knowledge_cutoff": reader.knowledge_cutoff,
            "knowledge_cutoff_source": reader.cutoff_source,
            "requests": cache_summary(reader, cr.cache_path(reader, private)),
            "evaluated_rows_unanswered": int(frame[f"stated.{n}"].isna().sum()),
            "stated_against_truth": stated_against_truth(frame, n),
        }
        for scope, part in scopes.items():
            entry[scope] = {
                "stacked": compare(part, "stacked", n, args.resamples),
                "raw_stated_probability": compare(part, "raw", n, args.resamples),
            }
            print(f"{n} {scope} summarized", file=sys.stderr, flush=True)
        stacked = entry["all"]["stacked"]
        within = stacked["cheaper_minus_frontier"] >= -WITHIN_PP
        bounded = stacked["ci95"][0] > LOWER_BOUND_PP
        entry["verdict"] = {
            "within_3pp": bool(within),
            "ci_lower_bound_above_minus_8pp": bool(bounded),
            "adoptable": bool(within and bounded),
        }
        result["readers"][n] = entry
    result["pilots"] = {}
    for name in args.pilots:
        reader = cr.READERS[name]
        result["pilots"][name] = {
            "model": reader.model,
            "provider": reader.provider,
            "knowledge_cutoff": reader.knowledge_cutoff,
            "knowledge_cutoff_source": reader.cutoff_source,
            "requests": cache_summary(reader, cr.cache_path(reader, private)),
            "verdict": None,
        }
    result["spent_usd_all_readers"] = cr.Budget.from_caches(cr.HARD_CAP_USD, private).spent
    result = base._round(result)
    if args.public_out:
        args.public_out.parent.mkdir(parents=True, exist_ok=True)
        args.public_out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
