#!/usr/bin/env python3
# ruff: noqa: T201 - a CLI prints its result
"""Compare the pooled trained model with Jev on HOK-3625's held-out PRs (HOK-3473).

  PY=<repo>/venv/bin/python
  $PY scripts/arbiter/jev_held_out.py project                      # local, sends nothing
  $PY scripts/arbiter/jev_held_out.py score --model jev-1.14.0     # sends PR text to TypeSafe
  $PY scripts/arbiter/jev_held_out.py score --model jev-1.16.0
  $PY scripts/arbiter/jev_held_out.py evaluate --public-out docs/arbiter/....json

``run_jev_arm.py`` reads only the HOK-3028 dataset and one fixed model, so this command feeds the
same frozen questions, state rules and run loop with the held-out rows. Each model has its own
cache. ``CAP_USD`` covers both models and every rerun, counted at the undiscounted price.

The rows are HOK-3625's evaluation sample, rebuilt from the snapshot's sealed view alone; the
HOK-3028 slice is never opened. Output is pooled numbers, never a repo or a PR. The caches name
repos: they stay in the private folder.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.arbiter import jev_arm, llm_arm  # noqa: E402
from src.arbiter import jev_questions as jq  # noqa: E402
from src.arbiter import outcome_eval as oe  # noqa: E402
from src.arbiter import outcome_model as om  # noqa: E402
from src.arbiter import outcome_scale as osc  # noqa: E402
from src.arbiter import outcome_scale_eval as ose  # noqa: E402
from src.arbiter.jev_client import JevClient, JevError, cost_usd  # noqa: E402

MODELS = ("jev-1.14.0", "jev-1.16.0")
CAP_USD = 5.0  # the owner's hard cap for the whole test, 2026-12-17
WORKERS = 8
# The run loop keeps 2 requests per worker in flight; each can bill at most the request limit.
IN_FLIGHT_USD = 2 * WORKERS * cost_usd(64_000)
CORPUS = "~/hokusai-data/hok-3612-rollout-eligibility/corpus"
# HOK-3026's dry run: tokens for the questions, and characters per token (mean, densest).
QUESTION_TOKENS, CHARS_PER_TOKEN, DENSEST = 1_100, 2.5, 1.9


def held_out() -> pd.DataFrame:
    """Return the evaluation rows in the order HOK-3625 scored them, with the code facts."""
    population = osc.snapshot_view(osc.SNAPSHOT, osc.EVAL_VIEW)
    rows = osc.sample(population, osc.EVAL_NEGATIVES)
    # ``osc.assemble`` sorts all roles by this hash, so the held-out rows keep this order.
    key = [
        osc._hash("row", r, int(n)) for r, n in zip(rows["repo"], rows["pr_number"], strict=True)
    ]
    rows = rows.assign(_key=key).sort_values("_key").drop(columns="_key")
    facts = population[[*osc.KEY, *jq.CODE_TERMS]]
    return rows.merge(facts, on=osc.KEY, how="left", validate="1:1").reset_index(drop=True)


def cache_of(private: Path, model: str) -> Path:
    """Return one model's answer cache."""
    return private / "hok-3473" / f"{model}.jsonl"


def read_cache(path: Path) -> list[dict[str, Any]]:
    """Return every whole record. A line cut short by a crash is skipped."""
    records = []
    if path.exists():
        with open(path) as f:
            for line in f:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return records


def spent_usd(private: Path) -> float:
    """Return what both models have cost so far, at the undiscounted price."""
    records = [r for m in MODELS for r in read_cache(cache_of(private, m))]
    return sum(cost_usd(int(r["usage"]["input_tokens"])) for r in records if "usage" in r)


def work(rows: pd.DataFrame, corpus: Path) -> list[tuple[dict[str, Any], str]]:
    """Pair every row with its base commit. Raises if a row has none."""
    items = llm_arm.work_items(rows, corpus)
    if len(items) != len(rows):
        raise ValueError(f"{len(rows) - len(items)} rows have no base commit")
    return items


def _digest(state: Any) -> str:
    text = json.dumps(state, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def project(args: argparse.Namespace) -> dict[str, Any]:
    """Build every state locally and project the cost. Contacts nobody."""
    rows = held_out()
    items = work(rows, args.corpus)
    with ThreadPoolExecutor(WORKERS) as pool:
        built = list(pool.map(lambda i: jev_arm.score_row(None, *i, args.corpus), items))
    ready = {(r["repo"], r["pr_number"]): r["state"] for r in built if "state" in r}
    trained_on = {k: _digest(s) for k, s in om.states(args.private / "states.jsonl") if k in ready}
    chars = np.array([s["state_chars"] for s in ready.values()])

    def usd(per_token: float) -> float:
        return cost_usd(int((QUESTION_TOKENS + chars / per_token).sum()))

    return {
        "rows": len(rows),
        "positives": int(rows["label"].sum()),
        "states_built": len(ready),
        "states_unavailable": len(built) - len(ready),
        "same_text_as_the_trained_model_read": sum(
            trained_on.get(k) == s["state_sha256"] for k, s in ready.items()
        ),
        "diff_truncated_share": round(
            float(np.mean([s["diff_truncated"] for s in ready.values()])), 3
        ),
        "state_chars": {"mean": int(chars.mean()), "most": int(chars.max())},
        "usd_per_model_expected": round(usd(CHARS_PER_TOKEN), 2),
        "usd_per_model_if_all_as_dense_as_the_densest": round(usd(DENSEST), 2),
        "models": list(MODELS),
        "spent_usd": round(spent_usd(args.private), 2),
        "cap_usd": CAP_USD,
    }


def score(args: argparse.Namespace) -> dict[str, Any]:
    """Ask one model about every held-out row not yet answered, under the cap."""
    left = CAP_USD - IN_FLIGHT_USD - spent_usd(args.private)
    if left <= 0:
        raise ValueError(f"The {CAP_USD:.2f} USD cap is reached")
    items = work(held_out(), args.corpus)
    local = threading.local()

    def ask(row: dict[str, Any], base_sha: str) -> dict[str, Any]:
        if not hasattr(local, "client"):
            local.client = JevClient()
        record = jev_arm.score_row(local.client, row, base_sha, args.corpus, model=args.model)
        if record.get("model", args.model) != args.model:
            raise JevError(f"asked {args.model}, answered by {record['model']}", 409)
        return record

    stats = jev_arm.run(
        items,
        cache=cache_of(args.private, args.model),
        score=ask,
        workers=WORKERS,
        max_usd=left,
        progress=lambda s: print(json.dumps(s), file=sys.stderr, flush=True),
    )
    stats["complete"] = stats["stopped"] is None and (
        stats["scored"] + stats["unscorable"] == stats["to_score"]
    )
    stats["spent_usd_both_models"] = round(spent_usd(args.private), 4)
    return stats


def jev_scores(rows: pd.DataFrame, path: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Return the frozen composites per row, and counts. Unscorable rows get the median answer."""
    found = {(r["repo"], r["pr_number"]): r for r in read_cache(path) if jev_arm.is_current(r)}
    records = [found.get(k) for k in zip(rows["repo"], rows["pr_number"].astype(int), strict=True)]
    if any(r is None for r in records):
        raise ValueError(f"{path.name} lacks {sum(r is None for r in records)} rows; run score")
    ok = np.array(["answers" in r for r in records])
    code = np.array([jq.code_risk(f) for f in rows[list(jq.CODE_TERMS)].to_dict("records")])
    questions = np.array([jq.composite(r["answers"]) if a else np.nan for r, a in zip(records, ok)])
    # The sensitivity composite with the code term taken out, so that a median can stand in.
    kept = np.array(
        [jq.sensitivity_composite(r["answers"], {}) if a else np.nan for r, a in zip(records, ok)]
    )
    kept = (kept - jq.CODE_WEIGHT * jq.code_risk({})) / (1 - jq.CODE_WEIGHT)
    questions = np.where(ok, questions, np.nanmedian(questions))
    kept = np.where(ok, kept, np.nanmedian(kept))
    mix = 1 - jq.CODE_WEIGHT
    out = pd.DataFrame(
        {
            "steelman": mix * questions + jq.CODE_WEIGHT * code,
            "questions_only": questions,
            "sensitivity": mix * kept + jq.CODE_WEIGHT * code,
        }
    )
    facts = {
        "versions_returned": dict(Counter(r["model"] for r, a in zip(records, ok) if a)),
        "unscorable_rows": int((~ok).sum()),
        "input_tokens": sum(int(r["usage"]["input_tokens"]) for r in records if "usage" in r),
    }
    return out, facts


def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    """Compare capture with HOK-3625's weights and bootstrap, and say if it beats Jev."""
    rows = held_out()
    collected = json.loads((args.private / "collected.json").read_text())
    for seed in osc.SEEDS:
        rows[ose.pooled(seed)] = np.array(collected[f"pooled-s{seed}"]["answers"], dtype=float)
    facts = {}
    for model in args.models:
        scores, facts[model] = jev_scores(rows, cache_of(args.private, model))
        for name in scores:
            rows[f"{model}.{name}"] = scores[name]
    positives = rows.groupby("repo")["label"].transform("sum")
    counted = rows[positives >= osc.MIN_POSITIVES]
    names = [ose.pooled(s) for s in osc.SEEDS]
    names += [c for c in rows if c.startswith("jev-")]
    repos = oe.repo_scores(counted, names)
    c = oe.captures(repos, names, resamples=args.resamples)

    by_seed = [c.point({ose.pooled(s): 1.0}) for s in osc.SEEDS]
    published = json.loads((args.private / "evaluation.json").read_text())["pooled"]["by_seed"]
    if not np.allclose(by_seed, published, atol=1e-9):
        raise ValueError("The trained model's capture does not reproduce HOK-3625's result")

    def entry(weights: dict[str, float]) -> dict[str, Any]:
        return {"points": c.point(weights), "ci95": c.interval(weights)}

    result: dict[str, Any] = {
        "issue": "HOK-3473",
        "question_set_version": jq.QUESTION_SET_VERSION,
        "rows_scored": len(rows),
        "rows_counted": len(counted),
        "positives_counted": int(counted["label"].sum()),
        "repos_counted": len(repos),
        "trained_pooled": {**entry(ose.pooled_mean()), "by_seed": by_seed},
        "jev": {},
    }
    for model in args.models:
        result["jev"][model] = {
            **facts[model],
            "capture": {n: entry({f"{model}.{n}": 1.0}) for n in scores},
            "trained_minus_jev": {
                n: entry(oe.minus(ose.pooled_mean(), {f"{model}.{n}": 1.0})) for n in scores
            },
        }
    if set(args.models) == set(MODELS):
        a, b = (f"{m}.steelman" for m in MODELS)
        result["jev_1_16_minus_1_14"] = entry({b: 1.0, a: -1.0})
        better = max(MODELS, key=lambda m: c.point({f"{m}.steelman": 1.0}))
        low = result["jev"][better]["trained_minus_jev"]["steelman"]["ci95"][0]
        result["better_jev"] = better
        # Decides whether "beats Jev" may be claimed, not the launch (owner, 2026-12-17).
        result["trained_beats_better_jev"] = low > 0
        result["spent_usd"] = spent_usd(args.private)
    return result


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the exit code."""
    commands = {"project": project, "score": score, "evaluate": evaluate}
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("command", choices=commands)
    p.add_argument("--model", choices=MODELS, help="score: the version to ask")
    p.add_argument("--models", nargs="*", choices=MODELS, default=list(MODELS), help="evaluate")
    p.add_argument("--private", type=om.private_dir, default=osc.PRIVATE, help="owner-only")
    p.add_argument("--corpus", type=lambda v: Path(v).expanduser(), default=CORPUS)
    p.add_argument("--resamples", type=int, default=oe.RESAMPLES)
    p.add_argument("--public-out", type=Path, help="evaluate: pooled numbers, safe for git")
    args = p.parse_args(argv)
    if args.command == "score" and not args.model:
        p.error("score needs --model")
    try:
        result = commands[args.command](args)
    except (ValueError, JevError) as error:
        print(f"stopped: {error}", file=sys.stderr)
        return 1
    text = json.dumps(result, indent=2, default=float)
    if args.public_out:
        args.public_out.write_text(text + "\n")
    print(text)
    return 0 if result.get("complete", True) else 1


if __name__ == "__main__":
    sys.exit(main())
