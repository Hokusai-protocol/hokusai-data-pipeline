#!/usr/bin/env python3
# ruff: noqa: T201 - a CLI prints its result
"""Run the outcome-model learning curve (HOK-3555).

The plan is docs/arbiter/outcome-model-learning-curve-plan.md. Run it with the
virtualenv that has ``tinker``::

  PY=~/.venvs/hok-3555/bin/python
  $PY scripts/arbiter/outcome_learning_curve.py prepare    # local: text, leakage check, tokens
  $PY scripts/arbiter/outcome_learning_curve.py smoke      # a few hundred training examples
  $PY scripts/arbiter/outcome_learning_curve.py train      # every run, resumable
  $PY scripts/arbiter/outcome_learning_curve.py evaluate --public-out docs/arbiter/....json

``smoke`` and ``train`` need ``TINKER_API_KEY`` and send redacted public-repo PR text to
Thinking Machines. ``prepare`` and ``evaluate`` need ``HOKUSAI_SCAN_CMD``.

Development rows only. Output is pooled numbers and counts, never a repo or a PR.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.arbiter import cheaper_readers as cr  # noqa: E402
from src.arbiter import jev_state as js  # noqa: E402
from src.arbiter import outcome_eval as oe  # noqa: E402
from src.arbiter import outcome_model as om  # noqa: E402
from src.arbiter import outcome_tinker as ot  # noqa: E402
from src.arbiter import rework_risk_v2_arm as v2  # noqa: E402
from src.arbiter.baselines import _numeric  # noqa: E402
from src.arbiter.feature_audit import print_manifest  # noqa: E402
from src.arbiter.rework_dataset import audit_feature_columns, read_slice  # noqa: E402

CORPUS = "~/hokusai-data/arbiter-corpus"
SLICE = "~/.hokusai-private/hok-3028-slice.json"
DEV_ROWS = "~/.hokusai-private/hok-3028-arm5-v2/dev-rows.parquet"
FRONTIER_CACHE = "~/.hokusai-private/hok-3028-arm5-v2/llm-scores.jsonl"
CHEAPER = ("haiku", "glm")


def _path(value: str) -> Path:
    return Path(value).expanduser()


def feature_columns(rows: pd.DataFrame) -> list[str]:
    """Return the classical model's inputs, after the leakage validator has passed them."""
    wanted = [c for c in rows if c.startswith("feature.") and ".content." not in c]
    return audit_feature_columns(wanted)[0]


def training_counts(sample: pd.DataFrame) -> dict[str, Any]:
    """Return the least, mean and most repos, rows and positives a run trains on, by data size."""
    counts = []
    for run in om.all_runs():
        t = om.training_rows(sample, run)
        counts.append((run.percent, t["repo"].nunique(), len(t), int(t["label"].sum())))
    columns = ["repos", "rows", "positives"]
    table = pd.DataFrame(counts, columns=["percent", *columns])
    return {
        str(percent): {c: [int(v) for v in group[c].agg(["min", "mean", "max"])] for c in columns}
        for percent, group in table.groupby("percent")
    }


def prepare(args: argparse.Namespace) -> dict[str, Any]:
    """Build the text, check for leakage and sealed repos, count tokens, price the plan."""
    rows = om.primary_rows(args.dev_rows)
    columns = feature_columns(rows)
    sealed, _ = read_slice(args.exclude_slice)
    if sealed & set(rows["repo"]):
        raise ValueError("The development rows hold a sealed repo")
    sample = om.sample_rows(rows)
    texts = om.text_cache(args.private, args.diff_budget)
    missing = om.build_texts(sample, args.corpus_root, texts, diff_budget=args.diff_budget)
    if missing:
        raise ValueError(f"{missing} rows have no merge-time state")
    sample = om.add_texts(sample, texts)
    encode = ot.cookbook_encoder()
    sample["tokens"] = [len(encode(text).tokens) for text in sample["text"]]
    tokens = texts.with_suffix(".tokens.parquet")
    sample[["repo", "pr_number", "tokens"]].to_parquet(tokens, index=False)
    tokens.chmod(0o600)
    return {
        "rows": len(sample),
        "positives": int(sample["label"].sum()),
        "repos": int(sample["repo"].nunique()),
        "negative_share": round(float((sample["label"] == 0).mean()), 4),
        "leakage_validator_passed_columns": len(columns),
        "tokens_per_row": {
            k: int(v) for k, v in sample["tokens"].describe()[["mean", "50%", "max"]].items()
        },
        "training_set": training_counts(sample),
        "plan": ot.projection(sample),
    }


def load_sample(args: argparse.Namespace) -> pd.DataFrame:
    """Return the sampled rows with text and token counts. Needs ``prepare`` to have run."""
    sample = om.sample_rows(om.primary_rows(args.dev_rows))
    texts = om.text_cache(args.private, args.diff_budget)
    sample = om.add_texts(sample, texts)
    counts = pd.read_parquet(texts.with_suffix(".tokens.parquet"))
    return sample.merge(counts, on=["repo", "pr_number"], how="left", validate="one_to_one")


def smoke(args: argparse.Namespace) -> dict[str, Any]:
    """Run the small speed-and-cost run. See ``outcome_tinker.smoke``."""
    backend = ot.TinkerBackend(args.model, allow_paid=args.allow_paid)
    log = args.private / f"smoke-{time.strftime('%Y%m%dT%H%M%S')}.jsonl"
    ledger = ot.Ledger(cap_usd=args.cap_usd)
    result = ot.smoke(
        backend, ot.cookbook_encoder(args.model), load_sample(args),
        examples=args.examples, ledger=ledger, log=log,
    )  # fmt: skip
    om.append_jsonl(log, [{"result": result}])
    return result


def train(args: argparse.Namespace) -> dict[str, Any]:
    """Train and score every run not finished yet, in the plan's order."""
    backend = ot.TinkerBackend(args.model, allow_paid=args.allow_paid)
    encode = ot.cookbook_encoder(args.model)
    ledger = ot.Ledger(cap_usd=args.cap_usd)
    sample = load_sample(args)
    runs = [r for r in om.all_runs() if args.runs is None or r.name in args.runs]
    for run in runs:
        started, before = time.monotonic(), ledger.spent
        done = ot.train(
            backend, encode, om.training_rows(sample, run),
            name=run.name, seed=run.seed, ledger=ledger, log=args.private / f"run-{run.name}.jsonl",
        )  # fmt: skip
        asked = ot.score(
            backend, encode, om.held_out_rows(sample, run),
            sampler=str(done.sampler), ledger=ledger, out=args.private / f"scores-{run.name}.jsonl",
        )  # fmt: skip
        record = {
            "run": run.name,
            "scored": asked,
            "minutes": round((time.monotonic() - started) / 60, 1),
            "usd": round(ledger.spent - before, 4),  # includes any run going on at the same time
        }
        om.append_jsonl(args.private / "runs.jsonl", [record])
        print(json.dumps(record), flush=True)
    return {"runs": len(runs), "spent_usd": round(ledger.spent, 2)}


def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    """Compare the trained models with the existing ones on the same rows."""
    rows = om.primary_rows(args.dev_rows)
    sample = om.sample_rows(rows)
    for run in om.all_runs():
        scored = pd.DataFrame(om.read_jsonl(args.private / f"scores-{run.name}.jsonl"))
        held = om.held_out_rows(sample, run)
        if len(scored) != len(held):
            raise ValueError(f"{run.name} scored {len(scored)} of {len(held)} rows")
        found = scored.set_index(["repo", "pr_number"])["yes_logit"]
        mask = (sample["fold"] == run.fold).to_numpy()
        keys = pd.MultiIndex.from_frame(sample.loc[mask, ["repo", "pr_number"]])
        sample.loc[mask, oe.own(run.percent, run.seed)] = found.reindex(keys).to_numpy()

    columns = feature_columns(rows)
    entries = print_manifest()["entries"]
    categories = {e["name"]: e["categories"] for e in entries if "categories" in e}
    features = _numeric(rows[columns], categories).to_numpy()
    reuse = [_path(p) for p in v2.DEFAULT_REUSE]
    readers = {
        oe.FRONTIER: v2.Reader(cache=_path(FRONTIER_CACHE), reuse=reuse, max_usd=None, offline=True)
    }
    for name in CHEAPER:
        cache = cr.cache_path(cr.READERS[name], _path(cr.DEFAULT_PRIVATE))
        readers[name] = v2.Reader(cache=cache, reuse=(), max_usd=None, offline=True)
    read = {n: r.read(sample, args.corpus_root) for n, r in readers.items()}
    fitted = oe.fitted_scores(sample, features, rows, *read[oe.FRONTIER])
    scores = pd.concat([sample, fitted], axis=1)
    for name, (answers, known) in read.items():
        scores[name] = oe.stated_score(answers, known)
    others = [oe.CLASSICAL, *CHEAPER, oe.FRONTIER, oe.STACKED_V2]
    result = oe.report(scores, others, args.resamples)
    result["training_set"] = training_counts(sample)
    cost = pd.DataFrame(
        om.read_jsonl(args.private / "runs.jsonl"), columns=["run", "minutes", "usd"]
    )
    result["cost_by_run"] = cost.groupby("run").sum().to_dict("index")
    result["spent_usd"] = ot.Ledger().spent
    return result


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("command", choices=("prepare", "smoke", "train", "evaluate"))
    p.add_argument("--dev-rows", type=_path, default=_path(DEV_ROWS))
    p.add_argument("--corpus-root", type=_path, default=_path(CORPUS))
    p.add_argument("--exclude-slice", type=_path, default=_path(SLICE), help="read, never echoed")
    p.add_argument("--private", type=om.private_dir, default=om.PRIVATE, help="owner-only outputs")
    p.add_argument("--model", default=ot.FREE_MODEL, choices=sorted(ot.PRICES))
    p.add_argument(
        "--diff-budget",
        type=int,
        default=js.DIFF_BUDGET_CHARS,
        help="diff characters per PR; only the plan's paid fallback changes it",
    )
    p.add_argument("--allow-paid", action="store_true", help="only after the owner's yes")
    p.add_argument("--cap-usd", type=float, default=ot.HARD_CAP_USD, help="can only be lowered")
    p.add_argument("--examples", type=int, default=256, help="smoke: training examples")
    p.add_argument("--runs", nargs="+", help="train: only these runs, such as f0-p025-s0")
    p.add_argument("--resamples", type=int, default=oe.RESAMPLES)
    p.add_argument("--public-out", type=Path, help="evaluate: pooled numbers, safe for git")
    args = p.parse_args(argv)
    command = {"prepare": prepare, "smoke": smoke, "train": train, "evaluate": evaluate}
    try:
        result = command[args.command](args)
    except (ot.PaidModelError, ot.SpendCapError, ValueError) as error:
        print(f"stopped: {error}", file=sys.stderr)
        return 1
    text = json.dumps(result, indent=2, default=float)
    if args.public_out:
        args.public_out.write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
