#!/usr/bin/env python3
# ruff: noqa: T201 - a CLI prints its result
"""Ask a cheaper reader model about arm 5 v2's development sample, resumably (HOK-3028).

Usage:
  python scripts/arbiter/run_cheaper_readers.py --reader kimi --limit 100   # a pilot
  python scripts/arbiter/run_cheaper_readers.py --reader kimi
  python scripts/arbiter/run_cheaper_readers.py --reader haiku --sync-first 200 --batch

Sends the redacted merge-time state of development PRs to the reader's
provider, with arm 3's instructions and answer schema (``cheaper_readers``).
The rows are ``rework_risk_v2_arm.training_sample`` over every development row:
the rows the frontier model answered for ``rework-risk/0.2.0``.

Spend is capped at 100 USD across every reader and every run: what each
reader's cache already cost counts against it. ``--cap-usd`` can only lower it.
``--stop-if-projected-over`` stops a pilot whose prices, scaled to every row,
would not fit.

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
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter.eval_arm5_dev import development_rows  # noqa: E402
from src.arbiter import cheaper_readers as cr  # noqa: E402
from src.arbiter import rework_risk_v2_arm as v2  # noqa: E402

CORPUS = "~/hokusai-data/arbiter-corpus"
SLICE = "~/.hokusai-private/hok-3028-slice.json"
FRONTIER_PRIVATE = "~/.hokusai-private/hok-3028-arm5-v2"


def cached_development_rows(
    corpus: Path, slice_path: Path, dev_cache: Path, *, deepseek: bool
) -> pd.DataFrame:
    """Use the frozen development rows, requiring the cache for the DeepSeek experiment."""
    if deepseek:
        return pd.read_parquet(dev_cache)
    return development_rows(corpus, slice_path, dev_cache)


def cache_summary(reader: cr.ReaderModel, cache: Path) -> dict[str, Any]:
    """Return pooled counts, tokens, USD and latency for everything in a reader's cache."""
    records = []
    if cache.exists():
        with open(cache) as f:
            for line in f:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    asked = [r for r in records if "usage" in r]
    errors: dict[str, int] = {}
    for r in records:
        if "error" in r:
            errors[r["error"]] = errors.get(r["error"], 0) + 1
    latency = [r["latency_s"] for r in asked if "latency_s" in r]
    usage: dict[str, int] = {}
    for r in asked:
        for k, v in r["usage"].items():
            usage[k] = usage.get(k, 0) + int(v)
    usd = sum(cr.cost_usd(reader, r) for r in records)
    return {
        "records": len(records),
        "answered": sum("answers" in r for r in records),
        "errors": errors,
        "usd": round(usd, 4),
        "usd_per_request": round(usd / len(asked), 5) if asked else None,
        "mean_tokens_per_request": {k: round(v / len(asked)) for k, v in usage.items()},
        "synchronous_requests": len(latency),
        "median_latency_s": round(float(np.median(latency)), 2) if latency else None,
        "p90_latency_s": round(float(np.percentile(latency, 90)), 2) if latency else None,
        "served_by": sorted({str(r.get("served_by")) for r in asked if r.get("served_by")}),
        "models": sorted({str(r.get("model")) for r in asked}),
    }


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns 0 when every asked row is settled, 1 when the run stopped early."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--reader", required=True, choices=sorted(cr.READERS))
    p.add_argument("--corpus-root", default=CORPUS)
    p.add_argument("--slice", default=SLICE, help="sealed slice file (read, never echoed)")
    p.add_argument("--frontier-private", default=FRONTIER_PRIVATE, help="holds dev-rows.parquet")
    p.add_argument("--private-dir", default=cr.DEFAULT_PRIVATE, help="reader caches; names repos")
    p.add_argument("--cap-usd", type=float, default=cr.HARD_CAP_USD)
    p.add_argument("--limit", type=int, help="ask about at most this many rows (a pilot)")
    p.add_argument("--sync-first", type=int, default=0, help="rows to ask one at a time, timed")
    p.add_argument("--batch", action="store_true", help="send the rest through the Batches API")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument(
        "--stop-if-projected-over",
        type=float,
        help="after --limit rows, exit 2 if this reader's price for every row would pass this USD",
    )
    p.add_argument("--summary-only", action="store_true", help="ask nothing; print the cache")
    args = p.parse_args(argv)

    reader = cr.READERS[args.reader]
    corpus = Path(args.corpus_root).expanduser()
    private = Path(args.private_dir).expanduser()
    cache = cr.cache_path(reader, private)
    if args.summary_only:
        print(json.dumps(cache_summary(reader, cache)))
        return 0

    frontier = Path(args.frontier_private).expanduser()
    rows = cached_development_rows(
        corpus, Path(args.slice).expanduser(), frontier / "dev-rows.parquet",
        deepseek=reader in (cr.DEEPSEEK, cr.DEEPSEEK_SAIL),
    )  # fmt: skip
    sample = rows.iloc[v2.training_sample(rows)]
    # A seeded shuffle, so a pilot, or a run the cap cuts short, has asked about a random part.
    # ``v2.sample_order`` would not do: it also picks the negatives, so they would all come first.
    sample = sample.iloc[np.random.default_rng(0).permutation(len(sample))]
    todo = sample.head(args.limit) if args.limit is not None else sample
    budget = cr.Budget.from_caches(args.cap_usd, private, reader=reader)
    print(
        json.dumps(
            {
                "reader": reader.model,
                "provider": reader.provider,
                "sample_rows": len(sample),
                "rows_this_run": len(todo),
                "cap_usd": budget.cap,
                "reader_cap_usd": reader.spend_cap_usd,
                "spent_usd_all_readers": round(budget.spent, 2),
            }
        )
    )

    started = time.monotonic()

    def progress(stats: dict[str, Any]) -> None:
        stats["minutes"] = round((time.monotonic() - started) / 60, 1)
        stats["usd"] = round(stats["usd"], 2)
        print(json.dumps(stats), file=sys.stderr, flush=True)

    stopped = False
    parts = []
    if args.batch:
        if args.sync_first:
            parts.append(("sync", todo.head(args.sync_first)))
        parts.append(("batch", todo))
    else:
        parts.append(("sync", todo))
    for mode, part in parts:
        if mode == "sync":
            stats = cr.run_sync(
                reader, part, corpus_root=corpus, cache=cache, budget=budget,
                workers=args.workers, progress=progress,
            )  # fmt: skip
        else:
            # A batch row reserves three times the mean batch price of the timed rows.
            timed = cache_summary(reader, cache)["usd_per_request"]
            reserve = 3 * timed * reader.batch_price_factor if timed else None
            stats = cr.run_batch(
                reader, part, corpus_root=corpus, cache=cache, budget=budget,
                workers=args.workers, reserve_usd_per_row=reserve,
            )  # fmt: skip
        stats["mode"] = mode
        stats["usd"] = round(stats["usd"], 2)
        stats["minutes"] = round((time.monotonic() - started) / 60, 1)
        print(json.dumps(stats))
        unsettled = stats["to_score"] - stats["scored"] - stats["unscorable"]
        if stats["stopped"] or unsettled:
            stopped = True
            break

    summary = cache_summary(reader, cache)
    if summary["usd_per_request"] is not None:
        summary["projected_usd_all_rows"] = round(summary["usd_per_request"] * len(sample), 2)
    summary["spent_usd_all_readers"] = round(budget.spent, 2)
    print(json.dumps(summary))
    over = args.stop_if_projected_over
    if over is not None and summary.get("projected_usd_all_rows", 0.0) > over:
        print(f"Projected price for every row passes {over:.2f} USD.", file=sys.stderr)
        return 2
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
