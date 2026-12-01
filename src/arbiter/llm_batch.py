"""Arm 3's request, sent through the Message Batches API at half price (HOK-3028).

``llm_arm`` asks the frontier model one PR at a time. This module sends the same
request (same model, effort, instructions, schema and state; they are taken
from ``llm_arm.LlmClient``, not copied) as a batch, and writes each answer to
the cache in the record shape ``llm_arm.score_row`` writes. A record from a
batch carries ``price_factor``, so spend is counted at what was billed.

A batch is asynchronous: most finish within an hour, the limit is a day.
Submitted batches are listed in a file next to the cache, so a run that stops
while waiting collects the same batches when it is run again and never pays for
a row twice.

Requests hold raw PR text. Nothing here logs or stores them; the pending file
holds batch ids and row identities only. It names repos: keep it outside git.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import pandas as pd

from src.arbiter import jev_arm
from src.arbiter import jev_state as js
from src.arbiter import llm_arm as la

# Batch requests are billed at half the listed price.
PRICE_FACTOR = 0.5
# Well under the API's limits (100,000 requests and 256 MB a batch): a state is up to ~60 KB.
BATCH_ROWS = 2000
POLL_SECONDS = 30.0
# A row's price is not known until it is answered. A batch is sized on this, which is about
# 1.5 times the measured batch price of a positive development row, so the cap holds.
RESERVED_USD_PER_ROW = 0.0375


def cost_usd(record: Mapping[str, Any]) -> float:
    """Return what one cached record cost: its tokens at list price, times its price factor."""
    return la.cost_usd(record.get("usage", {})) * float(record.get("price_factor", 1.0))


def cache_key(row: Mapping[str, Any]) -> tuple[str, int, str]:
    """Identify a reading by repository, PR number, and immutable merge SHA."""
    return (row["repo"].casefold(), int(row["pr_number"]), row["merge_sha"])


def cached_rows(cache: Path) -> dict[tuple[str, int, str], dict[str, Any]]:
    """Load settled current-version records for exact merge identities."""
    if not cache.exists():
        return {}
    records = {}
    with cache.open() as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if la.is_current(row) and row.get("merge_sha"):
                records[cache_key(row)] = row
    return records


def request_params(client: la.LlmClient, state: Mapping[str, Any]) -> dict[str, Any]:
    """Return the Messages parameters ``LlmClient.ask`` sends for ``state``."""
    return {
        "model": la.MODEL,
        "max_tokens": la.MAX_TOKENS,
        "system": client._system,
        "output_config": {"effort": la.EFFORT, **client._format},
        "messages": [{"role": "user", "content": json.dumps(state, ensure_ascii=False)}],
    }


def record_from_message(stub: Mapping[str, Any], message: Any) -> dict[str, Any]:
    """Return the cache record for one answered request, as ``llm_arm.score_row`` builds it."""
    usage = {name: int(getattr(message.usage, name, 0) or 0) for name in la.USD_PER_MTOK}
    record = {**stub, "model": message.model, "usage": usage, "price_factor": PRICE_FACTOR}
    text = next((b.text for b in message.content if b.type == "text"), None)
    if message.stop_reason != "end_turn" or text is None:
        record["error"] = f"stop_{message.stop_reason}"
        return record
    try:
        raw = json.loads(text)
        la.scores(raw)
    except (json.JSONDecodeError, la.AnswerError):
        record["error"] = "invalid_answer"
        return record
    record["answers"] = raw
    return record


def _pending_file(cache: Path) -> Path:
    return cache.with_name(cache.name + ".batches.json")


def _read_pending(cache: Path) -> list[dict[str, Any]]:
    path = _pending_file(cache)
    return json.loads(path.read_text()) if path.exists() else []


def _write_pending(cache: Path, pending: list[dict[str, Any]]) -> None:
    path = _pending_file(cache)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            json.dump(pending, out)
            out.flush()
            os.fsync(out.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _collect(client: Any, cache: Path, stats: dict[str, Any], poll: float) -> None:
    """Wait for every submitted batch and append its answers to the cache."""
    pending = _read_pending(cache)
    while pending:
        batch = pending[0]
        while client.messages.batches.retrieve(batch["id"]).processing_status != "ended":
            time.sleep(poll)
        settled = cached_rows(cache)
        with open(cache, "a") as out:
            cache.chmod(0o600)
            for result in client.messages.batches.results(batch["id"]):
                stub = batch["rows"].get(result.custom_id)
                if stub is None:
                    continue
                if result.result.type != "succeeded":
                    stats["failed"] += 1  # errored, canceled or expired: asked again next run
                    continue
                previous = settled.get(cache_key(stub), {})
                if previous.get("batch_id") == batch["id"]:
                    continue
                record = record_from_message(stub, result.result.message)
                record["batch_id"] = batch["id"]
                out.write(json.dumps(record, sort_keys=True) + "\n")
                stats["usd"] += cost_usd(record)
                stats["scored" if "answers" in record else "unscorable"] += 1
            out.flush()
            os.fsync(out.fileno())
        pending = pending[1:]
        _write_pending(cache, pending)


def run(
    rows: pd.DataFrame,
    *,
    corpus_root: Path,
    cache: Path,
    max_usd: float,
    workers: int = 8,
    client_factory: Callable[[], Any] = la.LlmClient,
    batch_rows: int = BATCH_ROWS,
    poll_seconds: float = POLL_SECONDS,
    match_merge_sha: bool = False,
) -> dict[str, Any]:
    """Answer ``rows`` not yet in ``cache`` through batches. Returns ``llm_arm.run``'s counts.

    Rows are taken in the order given while their reserved price fits under
    ``max_usd``; the rest are left for a later run and ``stopped`` says so.
    """
    cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    llm = client_factory()
    client = llm._client
    stats: dict[str, Any] = {
        "to_score": 0, "scored": 0, "unscorable": 0, "failed": 0, "usd": 0.0, "stopped": None
    }  # fmt: skip
    _collect(client, cache, stats, poll_seconds)  # batches a stopped run left behind

    if match_merge_sha:
        done = set(cached_rows(cache))
    else:
        done = jev_arm.load_done(cache, key=la.row_key, current=la.is_current)
    items = [
        (row, base)
        for row, base in la.work_items(rows, corpus_root)
        if (cache_key(row) if match_merge_sha else la.row_key(row["repo"], row["pr_number"]))
        not in done
    ]
    stats["to_score"] = len(items)
    affordable = int(max(max_usd - stats["usd"], 0.0) / RESERVED_USD_PER_ROW)
    if len(items) > affordable:
        stats["stopped"] = f"spend would pass the {max_usd:.2f} USD cap"
        items = items[:affordable]

    def build(item: tuple[Mapping[str, Any], str]) -> tuple[dict[str, Any], Any]:
        """Return the row's record stub and its state, or None when no state can be built."""
        row, base = item
        stub: dict[str, Any] = {
            "repo": row["repo"],
            "pr_number": int(row["pr_number"]),
            "merge_sha": row["merge_sha"],
            "arm_version": la.ARM_VERSION,
            "state_version": js.STATE_VERSION,
        }
        try:
            built = js.state_for_row(
                corpus_root=corpus_root,
                repo=row["repo"],
                pr_number=int(row["pr_number"]),
                base_sha=base,
                merge_sha=row["merge_sha"],
                as_of=row["as_of"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
        except js.StateUnavailableError:
            return {**stub, "error": "state_unavailable"}, None
        return {**stub, "state": built.meta}, built.state

    for start in range(0, len(items), batch_rows):
        chunk = items[start : start + batch_rows]
        requests, stubs = [], {}
        with ThreadPoolExecutor(max_workers=workers) as pool, open(cache, "a") as out:
            cache.chmod(0o600)
            for i, (stub, state) in enumerate(pool.map(build, chunk)):
                if state is None:  # settled without a request
                    out.write(json.dumps(stub, sort_keys=True) + "\n")
                    stats["unscorable"] += 1
                    continue
                custom_id = f"r{start + i}"
                requests.append({"custom_id": custom_id, "params": request_params(llm, state)})
                stubs[custom_id] = stub
        if not requests:
            continue
        batch = client.messages.batches.create(requests=requests)
        _write_pending(cache, [*_read_pending(cache), {"id": batch.id, "rows": stubs}])
    _collect(client, cache, stats, poll_seconds)
    return stats
