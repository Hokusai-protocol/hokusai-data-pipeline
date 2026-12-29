#!/usr/bin/env python3
"""Publish a cumulative public snapshot from verified, mature scan windows."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from scripts.arbiter import rework_retrain as retrain
from scripts.arbiter import rework_scan_snapshot as single
from scripts.arbiter.rework_retrain_evaluate import digest

KEY = ["repo", "pr_number"]


def mature_windows(queue: dict, today: date) -> list[dict]:
    """Use the scan queue's anchor window and the same maturity cutoff for later months."""
    config = queue.get("config", {})
    first = config.get("window", {**single.WINDOW, "as_of": single.CUTOFF[:10]})
    windows = []
    start = date.fromisoformat(first["merged_until"])
    if date.fromisoformat(first["as_of"]) <= today:
        windows.append(first)
    delay = timedelta(days=config.get("cutoff_days", 61))
    while True:
        end = (start.replace(day=1) + timedelta(days=32)).replace(day=1)
        cutoff = end + delay
        if cutoff > today:
            return windows
        windows.append(
            {
                "merged_from": start.isoformat(),
                "merged_until": end.isoformat(),
                "as_of": cutoff.isoformat(),
            }
        )
        start = end


def scan_identity(entry: dict, key: str) -> tuple:
    """Identify a finished queue checkpoint without moving its corpus."""
    scan = entry["scans"][key]
    return (
        entry["role"],
        entry["repo"],
        scan["corpus"],
        scan.get("finished_at"),
        scan.get("sdk_commit"),
        bool(scan.get("imported")),
    )


def window_inputs(queue: dict, window: dict) -> list[tuple]:
    """Collect immutable finished inputs for both cohort sides."""
    key = f'{window["merged_from"]}_{window["merged_until"]}'
    return sorted(
        scan_identity(entry, key)
        for entry in queue["repos"]
        if entry["role"] in single.VIEWS and entry["scans"].get(key, {}).get("status") == "done"
    )


def window_snapshot(
    queue: dict, window: dict, sdk: Path, root: Path, anchor: Path | None
) -> Path | None:
    """Reuse an unchanged verified shard, or build a changed window once."""
    inputs = window_inputs(queue, window)
    if {item[0] for item in inputs} != single.VIEWS.keys():
        return None
    window_key = f'{window["merged_from"]}_{window["merged_until"]}'
    builder = Path(single.__file__)
    components = [digest(builder), digest(builder.with_name("measure_rework_scan.mjs"))]
    source = hashlib.sha256(json.dumps([window, inputs, components]).encode()).hexdigest()
    cache = root / window_key / source
    cached = cache / "latest"
    if cached.exists():
        target = cached.resolve()
        retrain.snapshot(target, verify_files=True)
        return target
    if anchor is not None:
        plan = retrain.read_json(anchor / "inputs-private.json")["plan"]
        pinned = {(r["role"], r["repo"], r["imported"]) for r in plan["repos"]}
        input_roles = {(r[0], r[1], r[-1]) for r in inputs}
        same_window = plan["window"] == {k: window[k] for k in ("merged_from", "merged_until")}
        if same_window and pinned == input_roles and plan["as_of"][:10] == window["as_of"]:
            retrain.snapshot(anchor, verify_files=True)
            return anchor
    cutoff = window["as_of"] + "T00:00:00.000Z"
    bounds = {k: window[k] for k in ("merged_from", "merged_until")}
    receipt = single.build(queue, sdk, cache, bounds, cutoff)
    return cache / receipt["snapshot_id"]


def merge_shards(shards: list[Path], work: Path) -> tuple[dict, list[dict]]:
    """Keep the earliest eligible row for a duplicate PR and preserve repo assignments."""
    parts = {view: [] for view in single.VIEWS.values()}
    inputs = []
    corpus = work / "corpus"
    corpus.mkdir()
    for shard in shards:
        snapshot_id, _ = retrain.snapshot(shard, verify_files=True)
        corpus.joinpath(snapshot_id).symlink_to(shard / "corpus")
        inputs.append({"snapshot_id": snapshot_id, "receipt_sha256": retrain.receipt_digest(shard)})
        for view, chunks in parts.items():
            chunk = pd.read_parquet(shard / f"{view}.parquet")
            if chunk.duplicated(KEY).any():
                raise ValueError("A verified window contains duplicate PR identities")
            chunks.append(chunk.assign(corpus_window=snapshot_id))
    views = {
        view: pd.concat(chunks, ignore_index=True).drop_duplicates(KEY)
        for view, chunks in parts.items()
    }
    train, held = views[retrain.TRAIN_VIEW], views[retrain.EVAL_VIEW]
    if set(train["repo"].str.casefold()) & set(held["repo"].str.casefold()):
        raise ValueError("A repository changed sides between scan windows")
    if train.empty or held.empty:
        raise ValueError("A cumulative snapshot needs both training and holdout rows")
    return views, inputs


def build(queue: dict, sdk: Path, root: Path, anchor: Path | None, today: date) -> dict:
    """Build all available mature windows and atomically publish their union."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "monthly.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        shards = [
            target
            for window in mature_windows(queue, today)
            if (target := window_snapshot(queue, window, sdk, root / "windows", anchor)) is not None
        ]
        if not shards:
            raise ValueError("No mature window has verified scans from both sides")
        with tempfile.TemporaryDirectory(dir=root, prefix=".monthly-") as temporary:
            work = Path(temporary)
            views, inputs = merge_shards(shards, work)
            provenance = {"schema": "rework-risk-monthly-snapshot/v1", "windows": inputs}
            return single.publish(root, work, views, provenance, {})


def main() -> None:
    """Publish the latest verified public-corpus snapshot."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", required=True, type=Path)
    parser.add_argument("--sdk", required=True, type=Path)
    parser.add_argument("--snapshots", required=True, type=Path)
    parser.add_argument("--anchor", type=Path)
    parser.add_argument("--retrain-state", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.retrain_state and args.retrain_state.exists():
        if retrain.read_json(args.retrain_state)["consecutive_flat"] >= 2:
            print("paused_after_two_flat_runs")  # noqa: T201
            return
    receipt = build(
        retrain.read_json(args.queue),
        args.sdk,
        args.snapshots.resolve(),
        args.anchor.resolve() if args.anchor else None,
        datetime.now(timezone.utc).date(),
    )
    print(json.dumps(receipt, sort_keys=True))  # noqa: T201 - aggregate status only


if __name__ == "__main__":
    main()
