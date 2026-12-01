#!/usr/bin/env python3
# ruff: noqa: T201 - a CLI prints its result
"""Evaluate a two-stage cascade for Rework Risk from cached predictions (HOK-3028).

Usage:
  python scripts/arbiter/eval_cascade.py --public-out docs/arbiter/hok-3028-cascade.json

A cheap first stage scores every PR. The frontier reader rescores only the PRs
the first stage ranks highest in their repo. No model is called and no model is
fitted here: every score comes from the fold predictions that
``eval_arm5_v2_dev.py`` and ``eval_cheaper_readers.py`` cached, where each
development repo was scored by models fitted on the other repos. If either file
is missing, or a held-out row has no score, this stops.

Rules fixed before any cascade number was computed:

* **Escalated set.** Within a repo, held-out rows are sorted by first-stage
  score, highest first (ties keep file order). A row is escalated when the
  sample weight ranked above it is less than the share times the repo's total
  weight. Shares therefore refer to all PRs, not to the enriched sample.
* **Final ranking.** Escalated rows take the frozen ``rework-risk/0.2.0`` score
  and rank above every other row. The rest keep their first-stage order.
* **Final probability.** The frozen 0.2.0 probability for an escalated row, the
  first stage's own probability for the rest.
* **Bootstrap.** ``eval_arm5_v2_dev.summarize``: repos, then rows, 2,000
  resamples, same seed. The escalated set is the one chosen on the full
  held-out rows; it is not chosen again inside each resample.
* **Recall.** The weighted share of a repo's positives inside its escalated
  set, averaged over the repos that count for capture.
* **Cost.** First-stage cost plus share times the frontier reader's cost.
* **Viable**: capture no more than 3 points below the full frontier reader's and
  the lower bound of the paired 95% interval (cascade minus frontier) above -8
  points. The verdict looks at shares up to 50% only.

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
from scripts.arbiter.eval_llm_dev import MIN_REPO_POSITIVES  # noqa: E402
from src.arbiter import cheaper_readers as cr  # noqa: E402

FRONTIER = "frontier"
CASCADE = base.ARM5  # ``base.summarize`` reports this column minus every other
SHARES = (0.10, 0.20, 0.30, 0.40, 0.50, 0.75)
VERDICT_UP_TO = 0.50
WITHIN_PP = 0.03
LOWER_BOUND_PP = -0.08
READERS_FILE = "dev-predictions.haiku+glm.parquet"

# USD a PR, as measured. Frontier: a random row, ``hok-3028-arm-5-v2.md``. Haiku and GLM:
# ``hok-3028-cheaper-readers.json``. Haiku went through batches; GLM has no batch price here.
FRONTIER_USD = {"batch": 0.016, "list": 0.031}
FIRST_STAGES: dict[str, dict[str, Any]] = {
    "glm": {
        "label": "GLM 5.3 Flash, stacked score",
        "usd": {"batch": 0.00044, "list": 0.00044},
    },
    "haiku": {
        "label": "claude-haiku-5-5, stacked score",
        "usd": {"batch": 0.0005, "list": 0.0010},
    },
    "jit_gbm": {"label": "arm 2 jit_gbm score", "usd": {"batch": 0.0, "list": 0.0}},
}


def sigmoid(x: pd.Series) -> pd.Series:
    """Return probabilities for log-odds."""
    return 1 / (1 + np.exp(-x))


def load(frontier_private: Path, private: Path) -> pd.DataFrame:
    """Return held-out rows with the frozen score and every first stage's score and probability."""
    files = [frontier_private / "dev-predictions.parquet", private / READERS_FILE]
    missing = [f.name for f in files if not f.exists()]
    if missing:
        raise SystemExit(f"Missing cached predictions: {missing}. Nothing was filled in.")
    arms, readers = (pd.read_parquet(f) for f in files)
    same = (
        len(arms) == len(readers)
        and (arms["repo"].to_numpy() == readers["repo"].to_numpy()).all()
        and (arms["label"].to_numpy() == readers["label"].to_numpy()).all()
        and np.allclose(arms["weight"], readers["weight"])
        and np.allclose(arms[f"score.{base.ARM5}"], readers[f"stacked.{FRONTIER}"])
    )
    if not same:
        raise SystemExit("The two cached prediction files do not hold the same rows.")
    frame = pd.DataFrame(
        {
            "repo": arms["repo"],
            "label": arms["label"].astype(float),
            "weight": arms["weight"].astype(float),
            f"score.{FRONTIER}": arms[f"score.{base.ARM5}"],
            f"probability.{FRONTIER}": arms[f"probability.{base.ARM5}"],
            "score.jit_gbm": arms[f"score.{base.ARM2}"],
            "probability.jit_gbm": arms[f"probability.{base.ARM2}"],
        }
    )
    for n in ("glm", "haiku"):
        frame[f"score.{n}"] = readers[f"stacked.{n}"]
        frame[f"probability.{n}"] = sigmoid(readers[f"stacked.{n}"])
    unscored = {c: int(frame[c].isna().sum()) for c in frame.columns if frame[c].isna().any()}
    if unscored:
        raise SystemExit(
            f"Held-out rows without a cached score: {unscored}. Nothing was filled in."
        )
    return frame.reset_index(drop=True)


def escalated(frame: pd.DataFrame, first: str, share: float) -> np.ndarray:
    """Return which rows the first stage sends on: the top ``share`` of each repo by weight."""
    out = np.zeros(len(frame), dtype=bool)
    for _, g in frame.groupby("repo"):
        order = np.argsort(-g[f"score.{first}"].to_numpy(), kind="stable")
        w = g["weight"].to_numpy()[order]
        above = np.cumsum(w) - w
        out[g.index.to_numpy()[order]] = above < share * w.sum()
    return out


def cascade(frame: pd.DataFrame, first: str, share: float, resamples: int) -> dict[str, Any]:
    """Return the cascade's metrics at one share, paired against the full frontier reader."""
    sent = escalated(frame, first, share)
    # Ranks keep each stage's own order; every escalated row is above every other row.
    rank_first = frame[f"score.{first}"].rank(method="dense").to_numpy()
    rank_frontier = frame[f"score.{FRONTIER}"].rank(method="dense").to_numpy()
    part = frame[["repo", "label", "weight"]].copy()
    part[f"score.{FRONTIER}"] = frame[f"score.{FRONTIER}"]
    part[f"probability.{FRONTIER}"] = frame[f"probability.{FRONTIER}"]
    part[f"score.{CASCADE}"] = np.where(sent, len(frame) + rank_frontier, rank_first)
    part[f"probability.{CASCADE}"] = np.where(
        sent, frame[f"probability.{FRONTIER}"], frame[f"probability.{first}"]
    )
    s = base.summarize(part, [FRONTIER, CASCADE], [FRONTIER, CASCADE], resamples)
    paired = s["paired"][f"arm5_v2_minus_{FRONTIER}"]

    wy = frame["weight"] * frame["label"]
    counted = frame.groupby("repo")["label"].transform("sum") >= MIN_REPO_POSITIVES
    recall = (
        wy[sent & counted].groupby(frame["repo"]).sum() / wy[counted].groupby(frame["repo"]).sum()
    )
    capture = s["arms"][CASCADE]["macro_top_decile_capture"]
    difference, ci = paired["difference"], paired["ci95"]
    usd = FIRST_STAGES[first]["usd"]
    return {
        "share": share,
        "capture": capture,
        "frontier_capture": s["arms"][FRONTIER]["macro_top_decile_capture"],
        "cascade_minus_frontier": difference,
        "ci95": ci,
        "repos": s["repos"],
        "repos_cascade_higher": paired["repos_arm5_higher"],
        "first_stage_recall_macro": float(recall.fillna(0.0).mean()),
        "first_stage_recall_pooled": float(wy[sent].sum() / wy.sum()),
        "escalated_share_of_weight": float(frame["weight"][sent].sum() / frame["weight"].sum()),
        "escalated_held_out_rows": int(sent.sum()),
        "escalated_held_out_positives": int(frame["label"][sent].sum()),
        "usd_per_pr": {k: usd[k] + share * FRONTIER_USD[k] for k in FRONTIER_USD},
        "brier": s["arms"][CASCADE]["macro_brier"],
        "brier_minus_frontier": paired["brier_difference"],
        "brier_ci95": paired["brier_difference_ci95"],
        "ece": s["arms"][CASCADE]["macro_ece"],
        "ece_minus_frontier": paired["ece_difference"],
        "ece_ci95": paired["ece_difference_ci95"],
        "viable": bool(ci is not None and difference >= -WITHIN_PP and ci[0] > LOWER_BOUND_PP),
    }


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--frontier-private", default=base.PRIVATE)
    p.add_argument("--private-dir", default=cr.DEFAULT_PRIVATE)
    p.add_argument("--resamples", type=int, default=base.RESAMPLES)
    p.add_argument("--public-out", type=Path)
    args = p.parse_args(argv)

    frame = load(Path(args.frontier_private).expanduser(), Path(args.private_dir).expanduser())
    result: dict[str, Any] = {
        "issue": "HOK-3028",
        "experiment": "two-stage cascade for rework-risk/0.2.0 from cached predictions; "
        "not a gate arm, not a frozen model",
        "sample": {
            "held_out_rows": int(len(frame)),
            "held_out_positives": int(frame["label"].sum()),
            "repos": int(frame["repo"].nunique()),
            "population_rows": int(round(frame["weight"].sum())),
        },
        "bootstrap": {
            "resamples": args.resamples,
            "seed": base.SEED,
            "escalated_set": "fixed on the full held-out rows, not chosen again in each resample",
        },
        "decision_rule": {
            "capture_no_more_than_below_frontier": WITHIN_PP,
            "paired_ci95_lower_bound_above": LOWER_BOUND_PP,
            "shares_that_decide_up_to": VERDICT_UP_TO,
        },
        "frontier_usd_per_pr": FRONTIER_USD,
        "final_probability": "frozen 0.2.0 probability if escalated, else the first stage's own",
        "first_stages": {},
    }
    for first, spec in FIRST_STAGES.items():
        # Shares 0 and 1 are checks: the first stage alone and the full frontier reader.
        alone = cascade(frame, first, 0.0, 0)
        full = cascade(frame, first, 1.0, 0)
        shares = []
        for share in SHARES:
            shares.append(cascade(frame, first, share, args.resamples))
            print(f"{first} {share:.0%} done", file=sys.stderr, flush=True)
        viable = [s for s in shares if s["viable"] and s["share"] <= VERDICT_UP_TO]
        result["first_stages"][first] = {
            "label": spec["label"],
            "first_stage_usd_per_pr": spec["usd"],
            "first_stage_alone": {k: alone[k] for k in ("capture", "brier", "ece")},
            "check_full_escalation_capture": full["capture"],
            "shares": shares,
            "verdict": {
                "viable": bool(viable),
                "smallest_viable_share": viable[0]["share"] if viable else None,
                "usd_per_pr_at_that_share": viable[0]["usd_per_pr"] if viable else None,
            },
        }
    result = base._round(result)
    if args.public_out:
        args.public_out.parent.mkdir(parents=True, exist_ok=True)
        args.public_out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
