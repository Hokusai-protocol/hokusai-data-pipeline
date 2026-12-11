#!/usr/bin/env python3
# ruff: noqa: T201 - a CLI prints its result
"""Run the outcome-model learning curve (HOK-3555).

The plan is docs/arbiter/outcome-model-learning-curve-plan.md. These commands run on
this machine, with the virtualenv that has ``tinker``::

  PY=~/.venvs/hok-3555/bin/python
  $PY scripts/arbiter/outcome_learning_curve.py prepare   # merge-time text, leakage check, counts
  $PY scripts/arbiter/outcome_learning_curve.py bundle    # the folder that trains elsewhere
  $PY scripts/arbiter/outcome_learning_curve.py collect --results <returned> <first bundle's>
  $PY scripts/arbiter/outcome_learning_curve.py evaluate --public-out docs/arbiter/....json

Training happens in the bundle, by ``outcome_remote.py``. Nothing here contacts Tinker.
``prepare`` and ``evaluate`` need ``HOKUSAI_SCAN_CMD``.

Development rows are scored; the spent slice's repos only add training rows. Output is
pooled numbers and counts, never a repo or a PR.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter.eval_llm_dev import brier, ece  # noqa: E402
from src.arbiter import cheaper_readers as cr  # noqa: E402
from src.arbiter import llm_arm as la  # noqa: E402
from src.arbiter import outcome_eval as oe  # noqa: E402
from src.arbiter import outcome_model as om  # noqa: E402
from src.arbiter import outcome_remote as remote  # noqa: E402
from src.arbiter import rework_risk_v2_arm as v2  # noqa: E402
from src.arbiter.baselines import _numeric  # noqa: E402
from src.arbiter.feature_audit import print_manifest  # noqa: E402
from src.arbiter.rework_dataset import audit_feature_columns  # noqa: E402

CORPUS = "~/hokusai-data/arbiter-corpus"
SLICE = "~/.hokusai-private/hok-3028-slice.json"
DEV_ROWS = "~/.hokusai-private/hok-3028-arm5-v2/dev-rows.parquet"
FRONTIER_CACHE = "~/.hokusai-private/hok-3028-arm5-v2/llm-scores.jsonl"
CHEAPER = ("haiku", "glm")
PROMPT_TOKENS = 4_000  # the most a prompt may hold, with the question
CUT = "\n[the rest is cut]"
BUNDLE = "bundle-small"
STAGES = ("base", "repos")  # ``own`` and ``rows`` are deferred
# The untrained model's stated risk counts as usable when it parses for this share of rows.
USABLE_SHARE = 0.95


def _path(value: str) -> Path:
    return Path(value).expanduser()


def feature_columns(rows: pd.DataFrame) -> list[str]:
    """Return the classical model's inputs, after the leakage validator has passed them."""
    wanted = [c for c in rows if c.startswith("feature.") and ".content." not in c]
    return audit_feature_columns(wanted)[0]


def load_sample(args: argparse.Namespace) -> pd.DataFrame:
    """Return the sampled rows: development repos, then the training-only ones."""
    dev = om.primary_rows(args.dev_rows)
    return om.sample_rows(dev, om.extra_rows(args.corpus_root, args.exclude_slice, dev))


def counts(sample: pd.DataFrame, runs: Sequence[om.Run]) -> dict[str, Any]:
    """Return, by stage and size, the runs and the [least, mean, most] each trains on."""
    table = pd.DataFrame(
        [
            {
                "key": f"{r.stage} {r.percent}%",
                "repos": sample["repo"].iloc[r.train].nunique(),
                "rows": len(r.train),
                "positives": int(sample["label"].iloc[r.train].sum()),
            }
            for r in runs
            if len(r.train)
        ]
    )
    return {
        key: {
            "runs": len(group),
            **{
                c: [int(v) for v in group[c].agg(["min", "mean", "max"])] for c in group.columns[1:]
            },
        }
        for key, group in table.groupby("key")
    }


def prepare(args: argparse.Namespace) -> dict[str, Any]:
    """Build the merge-time states and check for leakage. Returns counts only."""
    columns = feature_columns(om.primary_rows(args.dev_rows))
    sample = load_sample(args)
    missing = om.build_states(sample, args.corpus_root, args.private / "states.jsonl")
    if missing:
        raise ValueError(f"{missing} rows have no merge-time state")
    runs = om.all_runs(sample)
    scored = sample[sample["fold"] >= 0]
    return {
        "scored_rows": len(scored),
        "scored_positives": int(scored["label"].sum()),
        "training_only_rows": len(sample) - len(scored),
        "negative_share_of_scored_rows": round(float((scored["label"] == 0).mean()), 4),
        "leakage_validator_passed_columns": len(columns),
        "runs": len(runs),
        "training_sets": counts(sample, runs),
    }


# --------------------------------------------------------------------------- the bundle


class Renderer(NamedTuple):
    """Turns a merge-time state into token ids, locally and without a key."""

    question: Callable[[dict[str, Any]], remote.Prompt]
    empty_question: np.ndarray
    decode: Callable[[Sequence[int]], str]


def cookbook_renderer(limit: int | None = None) -> Renderer:
    """Return the Tinker Cookbook's rendering for the free model, prompts cut at ``limit``."""
    from tinker_cookbook import model_info, renderers
    from tinker_cookbook.recipes.decisions import Decision, DecisionRenderer
    from tinker_cookbook.tokenizer_utils import get_tokenizer

    tokenizer = get_tokenizer(remote.MODEL)
    name = model_info.get_recommended_renderer_name(remote.MODEL)
    decisions = DecisionRenderer(renderers.get_renderer(name, tokenizer))

    def ask(text: str) -> remote.Prompt:
        shown = decisions.render(Decision(f"{text}\n\n{om.QUESTION}", om.CHOICES))
        tokens = np.array(shown.tokens, dtype=np.uint32)
        return remote.Prompt(tokens, shown.label_tokens["yes"], shown.label_tokens["no"])

    def question(state: dict[str, Any]) -> remote.Prompt:
        text = om.render_change(state)
        return cap_prompt(text, ask, tokenizer.encode, tokenizer.decode, limit)

    return Renderer(question, ask("").tokens, tokenizer.decode)


def cap_prompt(
    text: str,
    ask: Callable[[str], remote.Prompt],
    encode: Callable[[str], Sequence[int]],
    decode: Callable[[Sequence[int]], str],
    limit: int | None = None,
) -> remote.Prompt:
    """Return the prompt, with the end of a long text cut. The question stays whole."""
    limit = PROMPT_TOKENS if limit is None else limit
    prompt = ask(text)
    tokens = encode(text) if len(prompt.tokens) > limit else []
    keep = len(tokens)
    while len(prompt.tokens) > limit:
        keep -= len(prompt.tokens) - limit
        prompt = ask(decode(tokens[:keep]).rstrip("\ufffd") + CUT)
    return prompt


def row_ids(sample: pd.DataFrame, private: Path) -> list[str]:
    """Return each row's hashed id. The salt never leaves this machine."""
    salt_file = private / "salt"
    if not salt_file.exists():
        salt_file.touch(mode=0o600)
        salt_file.write_text(secrets.token_hex(32))
    salt = salt_file.read_text()
    keys = zip(sample["repo"], sample["pr_number"].astype(int), strict=True)
    return [om._hash(salt, *k)[:20] for k in keys]


def stage_tokens(runs: Sequence[om.Run], lengths: np.ndarray) -> dict[str, dict[str, int]]:
    """Return the runs, and the most tokens they can train on, validate on and score."""
    total: dict[str, dict[str, int]] = {}
    for run in runs:
        key = "base" if run.stage == "base" else f"{run.stage} seed {run.seed}"
        stage = total.setdefault(key, {"runs": 0, "train": 0, "validate": 0, "score": 0})
        stage["runs"] += 1
        stage["train"] += remote.MAX_PASSES * int(lengths[run.train].sum())
        stage["validate"] += remote.CHECKS * int(lengths[run.validate].sum())
        stage["score"] += int(lengths[run.score].sum())
    return total


def bundle(args: argparse.Namespace, renderer: Renderer | None = None) -> dict[str, Any]:
    """Write the self-contained training folder: hashed ids, token ids, labels, weights, code."""
    out = args.private / BUNDLE
    if (out / "results").exists():
        raise ValueError("The bundle folder holds results: move them away first")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(mode=0o700)
    renderer = renderer or cookbook_renderer()
    sample = load_sample(args)
    # The first bundle's answers to the reader prompt are finished and reused.
    runs = [r for r in om.all_runs(sample) if r.stage in STAGES and r.name != om.BASE_READER]
    place = {k: i for i, k in enumerate(zip(sample["repo"], sample["pr_number"], strict=True))}
    questions: list[Any] = [None] * len(sample)
    example = None
    for key, state in om.states(args.private / "states.jsonl"):
        row = place.get(key)
        if row is None:
            continue
        example = renderer.question(state)
        questions[row] = example.tokens
    missing = sum(p is None for p in questions)
    if missing:
        raise ValueError(f"{missing} rows have no state; run the prepare command")
    remote.save_tokens(out, "question", questions)
    np.save(out / "ids.npy", np.array(row_ids(sample, args.private)))
    np.save(out / "labels.npy", sample["label"].to_numpy(np.int8))
    np.save(out / "weights.npy", sample["weight"].to_numpy(np.float32))

    indices: list[np.ndarray] = []
    listed = []
    end = 0
    for run in runs:
        entry: dict[str, Any] = {k: getattr(run, k) for k in ("name", "stage", "seed")}
        for part in ("train", "validate", "score"):
            rows = getattr(run, part)
            entry[part] = [end, end + len(rows)]
            end += len(rows)
            indices.append(rows.astype(np.int32))
        listed.append(entry)
    np.save(out / "indices.npy", np.concatenate(indices))
    lengths = np.array([len(p) for p in questions])
    manifest = {
        "yes": int(example.yes),
        "no": int(example.no),
        "empty_question": [int(t) for t in renderer.empty_question],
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
        "prompts_at_the_cap": round(float((lengths > PROMPT_TOKENS - 50).mean()), 3),
        "most_tokens_by_stage": stage_tokens(runs, lengths),
    }


# --------------------------------------------------------------------------- the results


def reader_risk(text: str) -> float | None:
    """Return the risk that an untrained model's answer states, or None if it has no usable one."""
    try:
        return la.scores(json.loads(text[text.index("{") : text.rindex("}") + 1]))["score"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def collect(args: argparse.Namespace, decode: Callable | None = None) -> dict[str, Any]:
    """Map returned score files back to rows. Every finished run must have scored every row.

    A run is read from the first results folder that finished it.
    """
    sample = load_sample(args)
    row_of = {h: i for i, h in enumerate(row_ids(sample, args.private))}
    found: dict[str, dict[str, Any]] = {}
    unfinished = 0
    for run in om.all_runs(sample):
        logs = {f: remote.read_jsonl(f / f"log-{run.name}.jsonl") for f in args.results}
        finished = [f for f, log in logs.items() if any("done" in r for r in log)]
        if not finished:
            unfinished += run.stage in STAGES
            continue
        log = logs[finished[0]]
        records = remote.read_jsonl(finished[0] / f"scores-{run.name}.jsonl")
        answers = {row_of[r["id"]]: r["answer"] for r in records}
        if set(answers) != set(run.score.tolist()):
            raise ValueError(f"{run.name} did not score exactly its own rows")
        if run.name == om.BASE_READER:
            decode = decode or cookbook_renderer().decode
            answers = {i: reader_risk(decode(a)) for i, a in answers.items()}
        seconds = sum(r["seconds"] for r in log if "done" in r)
        found[run.name] = {"seconds": seconds, "answers": [answers[i] for i in run.score.tolist()]}
    path = args.private / "collected.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps(found))
    return {"runs_collected": len(found), "runs_unfinished": unfinished}


def add_answers(
    sample: pd.DataFrame, runs: Sequence[om.Run], found: dict[str, dict[str, Any]]
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Return the scored rows with one column per model, and how the base model was read."""
    columns: dict[str, np.ndarray] = {}
    for run in runs:
        if run.name not in found:
            if run.stage not in STAGES:
                continue  # deferred
            raise ValueError(f"{run.name} is not collected yet")
        name = {
            "repos": oe.trained(run.percent, run.seed),
            "rows": oe.trained(run.percent, run.seed, "rows"),
            "own": f"own.{run.seed}",
            "base": run.name,
        }[run.stage]
        column = columns.setdefault(name, np.full(len(sample), np.nan))
        column[run.score] = np.array(found[run.name]["answers"], dtype=float)
    scored = sample.assign(**columns)[sample["fold"] >= 0]
    rows = [c for c in scored if c.startswith("rows.")]
    if len(rows) < (len(om.PERCENTS) - 1) * len(om.SEEDS) or scored[rows].isna().any(axis=None):
        scored = scored.drop(columns=rows)  # report the secondary curve whole or not at all
    scored[oe.BASE] = scored[om.BASE_CAPPED]
    usable = float(scored[om.BASE_READER].notna().mean())
    if usable >= USABLE_SHARE:
        scored[oe.BASE_READER] = scored[om.BASE_READER].fillna(-1.0)  # unanswered rows rank last
    return scored, {"base_reader_usable_answers": round(usable, 4)}


def calibration(scores: pd.DataFrame) -> dict[str, dict[str, float]]:
    """Return weighted Brier score and ECE of the models that state a log-odds, over all rows."""
    y, w = scores["label"].to_numpy(float), scores["weight"].to_numpy(float)
    out = {}
    for percent in om.PERCENTS:
        logits = np.mean([scores[oe.trained(percent, s)] for s in om.SEEDS], axis=0)
        p = 1 / (1 + np.exp(-logits))
        out[f"trained_{percent}"] = {"brier": brier(y, p, w), "ece": ece(y, p, w)}
    p = np.full(len(y), np.average(y, weights=w))
    out["base_rate"] = {"brier": brier(y, p, w), "ece": ece(y, p, w)}
    return out


def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    """Compare the trained models with the existing ones on the same rows."""
    rows = om.primary_rows(args.dev_rows)
    sample = load_sample(args)
    runs = om.all_runs(sample)
    found = json.loads((args.private / "collected.json").read_text())
    scored, base = add_answers(sample, runs, found)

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
    read = {n: r.read(scored, args.corpus_root) for n, r in readers.items()}
    fitted = oe.fitted_scores(scored, features, rows, *read[oe.FRONTIER])
    scores = pd.concat([scored, fitted], axis=1)
    for name, (answers, known) in read.items():
        scores[name] = oe.stated_score(answers, known)
    others = [oe.CLASSICAL, *CHEAPER, oe.FRONTIER, oe.STACKED_V2]
    repos = {r.percent: sample["repo"].iloc[r.train].nunique() for r in runs if r.stage == "repos"}
    doublings = float(np.log2(repos[100] / repos[25]))
    result = oe.report(scores, others, args.resamples, doublings=doublings)
    result.update(base)
    own = [f"own.{s}" for s in om.SEEDS]
    if set(own) <= set(scores):
        later = scores[scores[own].notna().all(axis=1)]
        result["own_history"] = oe.own_history_report(later, args.resamples)
    result["calibration"] = calibration(scores)
    result["training_sets"] = counts(sample, runs)
    minutes: dict[str, list[float]] = {}
    for run in runs:
        if run.name in found:
            minutes.setdefault(run.stage, []).append(found[run.name]["seconds"] / 60)
    result["mean_minutes_per_run"] = {k: round(float(np.mean(v)), 1) for k, v in minutes.items()}
    return result


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    command = {"prepare": prepare, "bundle": bundle, "collect": collect, "evaluate": evaluate}
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("command", choices=command)
    p.add_argument("--dev-rows", type=_path, default=_path(DEV_ROWS))
    p.add_argument("--corpus-root", type=_path, default=_path(CORPUS))
    p.add_argument("--exclude-slice", type=_path, default=_path(SLICE), help="read, never echoed")
    p.add_argument("--private", type=om.private_dir, default=om.PRIVATE, help="owner-only outputs")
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
