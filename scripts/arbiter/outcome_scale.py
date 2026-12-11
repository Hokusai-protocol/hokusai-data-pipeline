#!/usr/bin/env python3
# ruff: noqa: T201 - a CLI prints its result
"""Run the 200-repo outcome-model experiment (HOK-3625).

The plan is docs/arbiter/hok-3625-outcome-model-200-repo-plan.md. These commands run on this
machine, with the virtualenv that has ``tinker``::

  PY=~/.venvs/hok-3555/bin/python
  $PY scripts/arbiter/outcome_scale.py prepare    # merge-time text, leakage check, counts
  $PY scripts/arbiter/outcome_scale.py bundle     # the folder that trains on the server
  $PY scripts/arbiter/outcome_scale.py frontier   # paid: the frontier reading of held-out rows
  $PY scripts/arbiter/outcome_scale.py collect --results <returned results folder>
  $PY scripts/arbiter/outcome_scale.py evaluate --public-out docs/arbiter/....json

Training happens in the bundle, by ``outcome_remote.py``. Nothing here contacts Tinker.
``prepare`` and ``evaluate`` need ``HOKUSAI_SCAN_CMD``; ``frontier`` needs
``ANTHROPIC_API_KEY`` and spends at most what is left of the 250 USD cap.

Output is pooled numbers and counts, never a repo or a PR.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter import outcome_learning_curve as lc  # noqa: E402
from scripts.arbiter.eval_llm_dev import brier, ece  # noqa: E402
from src.arbiter import outcome_eval as oe  # noqa: E402
from src.arbiter import outcome_model as om  # noqa: E402
from src.arbiter import outcome_remote as remote  # noqa: E402
from src.arbiter import outcome_scale as osc  # noqa: E402
from src.arbiter import outcome_scale_eval as ose  # noqa: E402
from src.arbiter import rework_risk_v2_arm as v2  # noqa: E402
from src.arbiter.baselines import _numeric  # noqa: E402
from src.arbiter.feature_audit import print_manifest  # noqa: E402

SNAPSHOT_CORPUS = "~/hokusai-data/hok-3612-rollout-eligibility/corpus"
DEV_CORPUS = lc.CORPUS
HOK_3555_STATES = "~/.hokusai-private/hok-3555/states.jsonl"
FRONTIER_V2 = "~/.hokusai-private/rework-risk/rework-risk-0.2.0-m1.1.0.joblib"
FRONTIER_CAP_USD = 250.0  # the owner's cap for the whole issue, 2026-12-11
BUNDLE = "bundle"
STATES = "states.jsonl"
FRONTIER_CACHE = "frontier.jsonl"
DEV_SOURCE, SLICE_SOURCE = "hok-3028-dev", "hok-3028-slice"


def _path(value: str) -> Path:
    return Path(value).expanduser()


def sources(args: argparse.Namespace) -> osc.Sources:
    """Return every population: the snapshot's two views and HOK-3555's two sources."""
    train = osc.snapshot_view(args.snapshot, osc.TRAIN_VIEW)
    held = osc.snapshot_view(args.snapshot, osc.EVAL_VIEW)
    dev = om.primary_rows(args.dev_rows)
    extra = om.extra_rows(args.dev_corpus, args.exclude_slice, dev)
    return osc.Sources(train, held, {DEV_SOURCE: dev, SLICE_SOURCE: extra})


def load_rows(args: argparse.Namespace) -> pd.DataFrame:
    """Return the run's sampled rows."""
    return osc.assemble(sources(args))


def corpus_of(args: argparse.Namespace, source: str) -> Path:
    """Return where a source's merge-time text is rebuilt from."""
    return args.snapshot_corpus if source == "hok-3612" else args.dev_corpus


def seed_states(rows: pd.DataFrame, cache: Path, earlier: Path) -> int:
    """Copy HOK-3555's finished states of these rows into the cache. Returns how many."""
    if not earlier.exists():
        return 0
    wanted = set(zip(rows["repo"], rows["pr_number"].astype(int), strict=True))
    have = {(r["repo"], r["pr_number"]) for r in remote.read_jsonl(cache)}
    copied = []
    for key, state in om.states(earlier):
        if key in wanted and key not in have:
            copied.append({"repo": key[0], "pr_number": key[1], "state": state})
            have.add(key)
            if len(copied) >= 200:
                remote.append_jsonl(cache, copied)
                copied.clear()
    remote.append_jsonl(cache, copied)
    return len(have & wanted)


def prepare(args: argparse.Namespace) -> dict[str, Any]:
    """Build the merge-time states and check for leakage. Returns counts only."""
    found = sources(args)
    columns = lc.feature_columns(found.train)
    rows = osc.assemble(found)
    cache = args.private / STATES
    reused = seed_states(rows, cache, args.hok_3555_states)
    missing = {}
    for source, group in rows.groupby("source"):
        missing[source] = om.build_states(group, corpus_of(args, source), cache)
    held = rows[rows["role"] == osc.EVAL]
    if sum(missing.values()):
        raise ValueError(f"rows without a merge-time state, by source: {missing}")
    runs = osc.all_runs(rows)
    return {
        "states_reused_from_hok_3555": reused,
        "leakage_validator_passed_columns": len(columns),
        "eval_negative_share": round(float((held["label"] == 0).mean()), 4),
        **osc.counts(rows, runs),
    }


# --------------------------------------------------------------------------- the bundle


def bundle(args: argparse.Namespace, renderer: lc.Renderer | None = None) -> dict[str, Any]:
    """Write the self-contained training folder: hashed ids, token ids, labels, weights, code."""
    out = args.private / BUNDLE
    if (out / "results").exists():
        raise ValueError("The bundle folder holds results: move them away first")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(mode=0o700)
    renderer = renderer or lc.cookbook_renderer(osc.PROMPT_TOKENS)
    rows = load_rows(args)
    runs = osc.all_runs(rows)
    place = {k: i for i, k in enumerate(zip(rows["repo"], rows["pr_number"], strict=True))}
    questions: list[Any] = [None] * len(rows)
    example = None
    for key, state in om.states(args.private / STATES):
        row = place.get(key)
        if row is None:
            continue
        example = renderer.question(state)
        questions[row] = example.tokens
    missing = sum(p is None for p in questions)
    if missing:
        raise ValueError(f"{missing} rows have no state; run the prepare command")
    remote.save_tokens(out, "question", questions)
    np.save(out / "ids.npy", np.array(lc.row_ids(rows, args.private)))
    np.save(out / "labels.npy", rows["label"].to_numpy(np.int8))
    np.save(out / "weights.npy", rows["weight"].to_numpy(np.float32))

    indices: list[np.ndarray] = []
    listed = []
    end = 0
    for run in runs:
        entry: dict[str, Any] = {k: getattr(run, k) for k in ("name", "stage", "seed")}
        for part in ("train", "validate", "score"):
            chosen = getattr(run, part)
            entry[part] = [end, end + len(chosen)]
            end += len(chosen)
            indices.append(chosen.astype(np.int32))
        listed.append(entry)
    np.save(out / "indices.npy", np.concatenate(indices))
    lengths = np.array([len(p) for p in questions])
    manifest = {
        "yes": int(example.yes),
        "no": int(example.no),
        "empty_question": [int(t) for t in renderer.empty_question],
        "prompt_tokens": osc.PROMPT_TOKENS,
        "keep_weights": True,
        "runs": listed,
    }
    (out / "manifest.json").write_text(json.dumps(manifest))
    shutil.copy(remote.__file__, out / "outcome_remote.py")
    (out / "requirements.txt").write_text("tinker==0.41.0\nnumpy==2.4.6\n")
    for path in out.iterdir():
        path.chmod(0o600)
    return {
        "folder": str(out),
        "megabytes": round(sum(p.stat().st_size for p in out.iterdir()) / 1e6),
        "runs": len(runs),
        "tokens_per_row": {"mean": int(lengths.mean()), "most": int(lengths.max())},
        "prompts_at_the_cap": round(float((lengths > osc.PROMPT_TOKENS - 50).mean()), 3),
        "most_tokens_by_stage": lc.stage_tokens(runs, lengths),
    }


# --------------------------------------------------------------------------- the results


def collect(args: argparse.Namespace) -> dict[str, Any]:
    """Map returned score files back to rows. Every finished run must have scored every row."""
    rows = load_rows(args)
    row_of = {h: i for i, h in enumerate(lc.row_ids(rows, args.private))}
    found: dict[str, dict[str, Any]] = {}
    unfinished = 0
    for run in osc.all_runs(rows):
        logs = {f: remote.read_jsonl(f / f"log-{run.name}.jsonl") for f in args.results}
        finished = [f for f, log in logs.items() if any("done" in r for r in log)]
        if not finished:
            unfinished += 1
            continue
        log = logs[finished[0]]
        records = remote.read_jsonl(finished[0] / f"scores-{run.name}.jsonl")
        answers = {row_of[r["id"]]: r["answer"] for r in records}
        if set(answers) != set(run.score.tolist()):
            raise ValueError(f"{run.name} did not score exactly its own rows")
        kept = [r["kept"] for r in log if "kept" in r]
        if run.stage != "base" and not kept:
            raise ValueError(f"{run.name} finished without keeping its weights")
        found[run.name] = {
            "seconds": sum(r["seconds"] for r in log if "done" in r),
            "answers": [answers[i] for i in run.score.tolist()],
            "kept": kept[-1] if kept else None,
        }
    path = args.private / "collected.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps(found))
    return {"runs_collected": len(found), "runs_unfinished": unfinished}


def frontier_reader(args: argparse.Namespace, *, offline: bool) -> v2.Reader:
    """Return the frontier reader of this issue. Its one cache holds all of its spend."""
    cache = args.private / FRONTIER_CACHE
    left = FRONTIER_CAP_USD - v2.spent_usd(cache)
    return v2.Reader(cache=cache, max_usd=max(left, 0.0), offline=offline, batch=True)


def frontier(args: argparse.Namespace) -> dict[str, Any]:
    """Get the frontier reading of every held-out row, through batches, under the cap."""
    rows = load_rows(args)
    held = rows[rows["role"] == osc.EVAL]
    reader = frontier_reader(args, offline=False)
    _, known = reader.read(held, args.snapshot_corpus)
    return {
        "rows": len(held),
        "answered": int(known.sum()),
        "spent_usd_this_issue": round(v2.spent_usd(args.private / FRONTIER_CACHE), 2),
        "cap_usd": FRONTIER_CAP_USD,
    }


def scored_rows(rows: pd.DataFrame, found: dict[str, dict[str, Any]]) -> pd.DataFrame:
    """Return the held-out rows with one column per model's log-odds."""
    held = rows[rows["role"] == osc.EVAL].copy()
    for run in osc.all_runs(rows):
        if run.name not in found:
            raise ValueError(f"{run.name} is not collected yet")
        name = {
            "repos": ose.trained(run.percent, run.seed),
            "pooled": ose.pooled(run.seed),
            "base": ose.BASE,
        }[run.stage]
        column = np.full(len(rows), np.nan)
        column[run.score] = np.array(found[run.name]["answers"], dtype=float)
        held[name] = column[held.index]
    return held


def calibration(scores: pd.DataFrame, log_odds: dict[str, np.ndarray]) -> dict[str, Any]:
    """Return weighted Brier score and ECE for each model's probability, over all rows."""
    y, w = scores["label"].to_numpy(float), scores["weight"].to_numpy(float)
    out = {}
    for name, logit in log_odds.items():
        p = 1 / (1 + np.exp(-np.asarray(logit, dtype=float)))
        out[name] = {"brier": brier(y, p, w), "ece": ece(y, p, w)}
    p = np.full(len(y), np.average(y, weights=w))
    out["base_rate"] = {"brier": brier(y, p, w), "ece": ece(y, p, w)}
    return out


def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    """Compare every model on the same held-out rows."""
    found_sources = sources(args)
    rows = osc.assemble(found_sources)
    found = json.loads((args.private / "collected.json").read_text())
    held = scored_rows(rows, found)

    train, population = found_sources.train, found_sources.held
    # The held-out rows' full feature rows, in the order of ``held``.
    index = population.reset_index()[["index", *osc.KEY]]
    positions = held[osc.KEY].merge(index, on=osc.KEY, how="left")["index"].to_numpy()
    features = population.iloc[positions]

    columns = lc.feature_columns(train)
    entries = print_manifest()["entries"]
    categories = {e["name"]: e["categories"] for e in entries if "categories" in e}
    X_train = _numeric(train[columns], categories).to_numpy()  # noqa: N806
    w_train = train["sample_weight"].to_numpy(float)
    classical = v2._fit_features(X_train, train["label"].to_numpy(), w_train)
    X_held = _numeric(features[columns], categories).to_numpy()  # noqa: N806
    held[ose.CLASSICAL] = v2._logit(classical.predict_proba(X_held)[:, 1])

    answers, known = frontier_reader(args, offline=True).read(held, args.snapshot_corpus)
    if not known.all():
        raise ValueError(f"{int((~known).sum())} held-out rows have no frontier reading yet")
    held[ose.FRONTIER] = oe.stated_score(answers, known)
    artifact = joblib.load(args.frozen_v2)
    frozen = list(artifact["fitted"].columns)
    X_frozen = _numeric(features[frozen], artifact["categories"]).to_numpy()  # noqa: N806
    held[ose.STACKED_V2] = ose.frozen_v2_log_odds(artifact, X_frozen, answers, known)
    held[ose.STACK] = ose.stack_leave_one_repo_out(held, answers, known)

    counted = held[held["repo"].isin(osc.counted_repos(rows))]
    runs = osc.all_runs(rows)
    sizes = {r.percent: rows["repo"].iloc[r.train].nunique() for r in runs if r.stage == "repos"}
    others = [ose.CLASSICAL, ose.FRONTIER, ose.STACKED_V2]
    result = ose.report(counted, others, repos_trained=sizes, resamples=args.resamples)
    seeds = osc.SEEDS
    logits = {
        **{
            f"trained_{p}": ose.mean_logit(held, [ose.trained(p, s) for s in seeds])
            for p in osc.PERCENTS
        },
        "pooled": ose.mean_logit(held, [ose.pooled(s) for s in seeds]),
        "base": held[ose.BASE].to_numpy(float),
        "classical": held[ose.CLASSICAL].to_numpy(float),
        "frontier_reader": answers[:, 0],
        "rework_risk_0_2_0": held[ose.STACKED_V2].to_numpy(float),
    }
    result["calibration_all_held_out_rows"] = calibration(held, logits)
    result["counts"] = osc.counts(rows, runs)
    result["mean_minutes_per_run"] = {
        stage: round(float(np.mean([found[r.name]["seconds"] / 60 for r in group])), 1)
        for stage, group in _by_stage(runs).items()
    }
    return result


def _by_stage(runs: Sequence[Any]) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for run in runs:
        out.setdefault(run.stage, []).append(run)
    return out


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    command = {
        "prepare": prepare,
        "bundle": bundle,
        "frontier": frontier,
        "collect": collect,
        "evaluate": evaluate,
    }
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("command", choices=command)
    p.add_argument("--snapshot", type=_path, default=_path(osc.SNAPSHOT))
    p.add_argument("--snapshot-corpus", type=_path, default=_path(SNAPSHOT_CORPUS))
    p.add_argument("--dev-rows", type=_path, default=_path(lc.DEV_ROWS))
    p.add_argument("--dev-corpus", type=_path, default=_path(DEV_CORPUS))
    p.add_argument("--exclude-slice", type=_path, default=_path(lc.SLICE), help="never echoed")
    p.add_argument("--hok-3555-states", type=_path, default=_path(HOK_3555_STATES))
    p.add_argument("--frozen-v2", type=_path, default=_path(FRONTIER_V2))
    p.add_argument("--private", type=om.private_dir, default=osc.PRIVATE, help="owner-only")
    p.add_argument("--results", type=_path, nargs="+", help="collect: returned results folders")
    p.add_argument("--resamples", type=int, default=oe.RESAMPLES)
    p.add_argument("--public-out", type=Path, help="evaluate: pooled numbers, safe for git")
    args = p.parse_args(argv)
    if args.command == "collect" and args.results is None:
        p.error("collect needs --results")
    os.umask(0o077)
    try:
        result = command[args.command](args)
    except ValueError as error:
        print(f"stopped: {error}", file=sys.stderr)
        return 1
    text = json.dumps(result, indent=2, default=float)
    if args.public_out:
        args.public_out.write_text(text + "\n")
        args.public_out.chmod(0o644)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
