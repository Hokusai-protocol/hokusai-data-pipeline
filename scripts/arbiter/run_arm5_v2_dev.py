#!/usr/bin/env python3
# ruff: noqa: T201 - a CLI prints its result
"""Get the frontier model's answers for arm 5 v2's development sample, resumably (HOK-3028).

Usage:
  export HOKUSAI_SCAN_CMD="node /path/to/hokusai-scan.mjs"
  python scripts/arbiter/run_arm5_v2_dev.py --cap-usd 500

Sends redacted PR text to Anthropic through arm 3's frozen code (``llm_arm``);
needs ANTHROPIC_API_KEY. The sample is ``rework_risk_v2_arm.training_sample``
over every development row: every positive and a fixed random share of the
negatives. Rows arm 3 already answered are reused.

``--cap-usd`` is the most the cache may ever hold, across every run: the price
of every request already recorded in it counts against the cap. A run that
stops (cap, rate limit, crash) is resumed by running the same command again.

Only development rows are read. Output is counts and USD, never a repo or a PR.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter.eval_arm5_dev import development_rows  # noqa: E402
from src.arbiter import llm_arm as la  # noqa: E402
from src.arbiter import llm_batch  # noqa: E402
from src.arbiter import rework_risk_v2_arm as v2  # noqa: E402

CORPUS = "~/hokusai-data/arbiter-corpus"
SLICE = "~/.hokusai-private/hok-3028-slice.json"
PRIVATE = "~/.hokusai-private/hok-3028-arm5-v2"
# Requests in flight when the cap is reached still finish; this keeps them under the cap.
HEADROOM_USD = 2.0


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns 0 when every sampled row is settled, 1 when the run stopped early."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--corpus-root", default=CORPUS)
    p.add_argument("--slice", default=SLICE, help="sealed slice file (read, never echoed)")
    p.add_argument("--private-dir", default=PRIVATE, help="private caches; names repos")
    p.add_argument("--cap-usd", type=float, required=True, help="most the cache may ever cost")
    p.add_argument("--limit", type=int, help="ask about at most this many rows (a trial run)")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--batch", action="store_true", help="use the Batches API: half price, slower")
    p.add_argument("--dry-run", action="store_true", help="count and estimate; ask nothing")
    args = p.parse_args(argv)

    corpus = Path(args.corpus_root).expanduser()
    private = Path(args.private_dir).expanduser()
    cache = private / "llm-scores.jsonl"
    rows = development_rows(corpus, Path(args.slice).expanduser(), private / "dev-rows.parquet")
    sample = rows.iloc[v2.training_sample(rows)]
    known = v2.read_answers([*(Path(p).expanduser() for p in v2.DEFAULT_REUSE), cache])
    keys = zip(sample["repo"], sample["pr_number"].astype(int), strict=True)
    missing = np.array([key not in known for key in keys])
    spent = v2.spent_usd(cache)
    room = args.cap_usd - HEADROOM_USD - spent
    todo = sample[missing]
    # Positives first, then negatives in hash order: a run the cap cuts short has answered
    # the negatives with the lowest hashes, which is the same sample at a smaller share.
    order = np.lexsort((v2.sample_order(todo["repo"], todo["pr_number"]), -todo["label"]))
    todo = todo.iloc[order]
    if args.limit is not None:
        todo = todo.head(args.limit)
    plan = {
        "sample_rows": int(len(sample)),
        "sample_positives": int(sample["label"].sum()),
        "already_answered": int((~missing).sum()),
        "to_ask": int(len(todo)),
        "expected_usd": round(v2.ReworkRiskV2Arm.expected_usd_per_row * len(todo), 2),
        "spent_usd_so_far": round(spent, 2),
        "cap_usd": args.cap_usd,
        "room_usd": round(room, 2),
    }
    print(json.dumps(plan))
    if args.dry_run or len(todo) == 0:
        return 0
    if room <= 0:
        print("The cap is reached: nothing was asked.", file=sys.stderr)
        return 1

    if args.batch:
        stats = llm_batch.run(
            todo, corpus_root=corpus, cache=cache, max_usd=room, workers=args.workers
        )
        stats["usd"] = round(stats["usd"], 2)
        stats["spent_usd_total"] = round(v2.spent_usd(cache), 2)
        print(json.dumps(stats))
        return 1 if stats["stopped"] or stats["failed"] else 0

    started = time.monotonic()

    def progress(stats: dict[str, Any]) -> None:
        stats["minutes"] = round((time.monotonic() - started) / 60, 1)
        stats["usd"] = round(stats["usd"], 2)
        print(json.dumps(stats), file=sys.stderr, flush=True)

    stats = la.run(
        todo,
        corpus_root=corpus,
        cache=cache,
        max_usd=room,
        workers=args.workers,
        progress=progress,
        progress_every=250,
    )
    stats["minutes"] = round((time.monotonic() - started) / 60, 1)
    stats["usd"] = round(stats["usd"], 2)
    stats["spent_usd_total"] = round(v2.spent_usd(cache), 2)
    print(json.dumps(stats))
    unsettled = stats["to_score"] - stats["scored"] - stats["unscorable"]
    return 1 if stats["stopped"] or unsettled else 0


if __name__ == "__main__":
    sys.exit(main())
