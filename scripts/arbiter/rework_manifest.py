#!/usr/bin/env python3
# ruff: noqa: T201 - a command-line script; it prints counts and hashes only
"""Write the fine-tuned Rework Risk model's two files (HOK-3719).

Run with the virtualenv that has ``tinker`` (~/.venvs/hok-3555)::

    manifest   the private file the API loads: version, samplers, threshold, training repos
    watch      paid, a few cents: read and score the watched PRs, and write watch_set.json
    parity     paid, a few cents: score 40 held-out prompts again through the serving code

``manifest`` records training repos as hashes, as ``rework-risk/0.2.0``'s artifact does, and
takes them from the cached training rows. Its output belongs in the private models bucket.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter import outcome_threshold as threshold  # noqa: E402
from src.arbiter import outcome_model as om  # noqa: E402
from src.arbiter import outcome_scale as osc  # noqa: E402
from src.arbiter.outcome_remote import read_jsonl  # noqa: E402
from src.arbiter.rework_live import fine_tuned as ft  # noqa: E402
from src.arbiter.rework_live import watch  # noqa: E402
from src.arbiter.rework_live.clones import CloneCache  # noqa: E402
from src.arbiter.rework_live.github import GitHubClient  # noqa: E402
from src.arbiter.rework_model import file_sha256, repo_digest  # noqa: E402

VERSION = "rework-risk/0.3.0"
TRAINING_REPOS = 188  # each seed trained on 187 and validated on the other
OUT = Path("~/.hokusai-private/hok-3719/rework-risk-0.3.0.json").expanduser()


def manifest(args: argparse.Namespace) -> dict[str, Any]:
    """Write the manifest."""
    held = set(osc.snapshot_view(osc.SNAPSHOT, osc.EVAL_VIEW)["repo"])
    seen = {key[0] for key, _ in om.states(threshold.HOK_3625 / "states.jsonl")}
    trained = seen - held
    if len(trained) != TRAINING_REPOS:
        raise SystemExit(
            f"Expected {TRAINING_REPOS} training and validation repos, found {len(trained)}"
        )
    fixed = json.loads((threshold.PRIVATE / "threshold.json").read_text())
    value = {
        "format": ft.MANIFEST_FORMAT,
        "model_version": VERSION,
        "base_model": threshold.PAID_MODEL,
        "samplers": fixed["samplers"],
        "threshold": fixed["threshold"]["probability"],
        "threshold_source": "HOK-3659, docs/arbiter/hok-3659-flag-threshold-result.json",
        "training_repositories": sorted(repo_digest(r) for r in trained),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    args.out.write_text(json.dumps(value, indent=2) + "\n")
    return {"file": args.out.name, "sha256": file_sha256(args.out), "repos": len(trained)}


def _model(args: argparse.Namespace) -> ft.FineTunedModel:
    return ft.load_manifest(args.out, file_sha256(args.out))


def watch_set(args: argparse.Namespace) -> dict[str, Any]:
    """Score the PRs named in ``--items`` (repo, number, base and head) and write the set."""
    model = _model(args)
    items = []

    async def fill() -> None:
        github, clones = GitHubClient(), CloneCache()
        for item in json.loads(args.items.read_text()):
            prompt = await watch.watched_prompt(model, item, github, clones)
            reading = await asyncio.to_thread(model.read, prompt)
            items.append(
                {
                    **item,
                    "prompt_sha256": reading.prompt_sha256,
                    "prompt_tokens": reading.prompt_tokens,
                    "log_odds": list(reading.log_odds),
                }
            )

    asyncio.run(fill())
    value = {"model_version": model.version, "items": items}
    watch.WATCH_SET.write_text(json.dumps(value, indent=2) + "\n")
    return {"items": len(items), "tokens": sorted(i["prompt_tokens"] for i in items)}


def parity(args: argparse.Namespace) -> dict[str, Any]:
    """Compare the serving code with HOK-3659's scores of the same held-out prompts."""
    model = _model(args)
    caches = [
        {r["prompt_sha256"]: r["log_odds"] for r in read_jsonl(threshold.PRIVATE / name)}
        for name in (f"scores-s{s}.jsonl" for s in osc.SEEDS)
    ]
    rows = []
    for _, state in om.states(threshold.PRIVATE / "states-final-head.jsonl"):
        prompt = model.prompts.build(state)
        sha = ft.prompt_sha256(prompt)
        if all(sha in c for c in caches):
            rows.append((len(prompt.tokens), prompt, [c[sha] for c in caches]))
        if len(rows) >= 1500:
            break
    rows.sort(key=lambda r: r[0])
    chosen = [rows[i] for i in np.linspace(0, len(rows) - 1, args.rows).astype(int)]
    gaps, odds, seconds, tokens, usd = [], [], [], [], 0.0
    for n, prompt, then in chosen:
        started = time.perf_counter()
        reading = model.read(prompt)
        seconds.append(time.perf_counter() - started)
        tokens.append(n)
        usd += reading.cost_usd
        odds.append(max(abs(a - b) for a, b in zip(reading.log_odds, then, strict=True)))
        before = float(ft.probability(np.array([then]))[0])
        gaps.append(abs(reading.probability - before))
    long = np.array(tokens) > 8_200
    took = np.array(seconds)
    return {
        "rows": len(chosen),
        "rows_over_8200_tokens": int(long.sum()),
        "max_log_odds_gap_any_seed": max(odds),
        "max_probability_gap": max(gaps),
        "first_call_seconds": round(seconds[0], 2),
        "seconds_p50_p95": [round(float(x), 2) for x in np.percentile(took[1:], [50, 95])],
        "seconds_p50_p95_over_8200": [
            round(float(x), 2) for x in np.percentile(took[long], [50, 95])
        ],
        "usd": round(usd, 4),
    }


def main() -> int:
    """Run one step."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    steps = {"manifest": manifest, "watch": watch_set, "parity": parity}
    parser.add_argument("step", choices=steps)
    parser.add_argument("--out", type=Path, default=OUT, help="the private manifest")
    parser.add_argument("--items", type=Path, help="watch: a JSON list of PRs at fixed commits")
    parser.add_argument("--rows", type=int, default=40)
    args = parser.parse_args()
    os.umask(0o077)
    print(json.dumps(steps[args.step](args), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
