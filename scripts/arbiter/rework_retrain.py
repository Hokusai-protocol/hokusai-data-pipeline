#!/usr/bin/env python3
"""Dispatch a Rework Risk retrain from a verified snapshot on the scan server."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
from calendar import monthrange
from datetime import date, datetime, timezone
from pathlib import Path

TRAIN_VIEW = "primary-train"
EVAL_VIEW = "holdout-evaluation-private"
RESULT_SCHEMA = "rework-risk-retrain-evaluation/v1"


def due(last_repos: int, new_repos: int, completed: date, today: date) -> bool:
    """Check for 50 percent repo growth or three calendar months."""
    year, month = divmod(completed.year * 12 + completed.month - 1 + 3, 12)
    month += 1
    deadline = date(year, month, min(completed.day, monthrange(year, month)[1]))
    return 2 * new_repos >= 3 * last_repos or today >= deadline


def read_json(path: Path) -> dict:
    """Read a scheduler state file or a training receipt."""
    return json.loads(path.read_bytes())


def write_state(path: Path, state: dict) -> None:
    """Commit scheduler state atomically while holding the dispatch lock."""
    partial = path.with_suffix(".partial")
    with partial.open("w") as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    partial.replace(path)


def snapshot(directory: Path, *, verify_files: bool = False) -> tuple[str, int]:
    """Read an assembler's verified receipt and optionally verify the pinned views."""
    receipt = read_json(directory / "training-verification.json")
    snapshot_id = receipt["snapshot_id"]
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", snapshot_id)
        or snapshot_id != directory.name
        or receipt["validator_passed"] is not True
        or receipt["holdout_disjointness_verified"] is not True
    ):
        raise ValueError("Snapshot is missing a verified training and holdout split")
    outputs = receipt["outputs"]
    repos = outputs[TRAIN_VIEW]["repos"]
    if not isinstance(repos, int) or isinstance(repos, bool) or repos <= 0:
        raise ValueError("Invalid eligible training repo count")
    if verify_files:
        for view in (TRAIN_VIEW, EVAL_VIEW):
            digest = hashlib.sha256()
            with (directory / f"{view}.parquet").open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != outputs[view]["sha256"]:
                raise ValueError("Snapshot digest does not match the verified receipt")
    return snapshot_id, repos


def dispatch(state_dir: Path, latest: Path, launcher: Path, today: date) -> str:
    """Launch at most one run and resume the same candidate after an interruption."""
    with (state_dir / "dispatch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "already_running"
        path = state_dir / "state.json"
        state = read_json(path)
        if state["consecutive_flat"] >= 2:
            return "paused_after_two_flat_runs"
        pending = state.get("pending")
        if pending is None:
            if not latest.exists():
                return "waiting_for_verified_snapshot"
            directory = latest.resolve()
            snapshot_id, repos = snapshot(directory)
            if snapshot_id == state["snapshot_id"]:
                return "waiting_for_new_snapshot"
            completed = date.fromisoformat(state["completed"])
            if not due(state["training_repos"], repos, completed, today):
                return "below_threshold"
            pending = {
                "directory": str(directory),
                "snapshot_id": snapshot_id,
                "repos": repos,
                "receipt_sha256": receipt_digest(directory),
            }
        directory = Path(pending["directory"])
        snapshot_id, repos = snapshot(directory, verify_files=True)
        if (snapshot_id, repos) != (pending["snapshot_id"], pending["repos"]) or receipt_digest(
            directory
        ) != pending["receipt_sha256"]:
            raise ValueError("Pending snapshot changed")
        run_dir = state_dir / "runs" / snapshot_id
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        result_path = run_dir / "result.json"
        if state.get("pending") is None:
            write_state(path, {**state, "pending": pending})
        if not result_path.exists():
            command = [
                str(launcher),
                "--snapshot",
                str(directory),
                "--run-dir",
                str(run_dir),
                "--tier",
                "free",
            ]
            subprocess.run(command, check=True)  # noqa: S603 - locally configured launcher
        return advance(path, result_path, pending, state)


def advance(path: Path, result_path: Path, pending: dict, state: dict) -> str:
    """Keep a trained candidate pending until its verified comparison is available."""
    if not result_path.exists():
        return "awaiting_evaluation"
    completed = finish(
        state,
        pending["snapshot_id"],
        pending["repos"],
        pending["receipt_sha256"],
        read_json(result_path),
    )
    write_state(path, completed)
    return "paused_after_two_flat_runs" if completed["consecutive_flat"] >= 2 else "completed"


def finish(state: dict, snapshot_id: str, repos: int, receipt_sha256: str, result: dict) -> dict:
    """Advance the baseline after receiving a finished evaluation for this run."""
    gain = result["capture_gain_pp"]
    completed = date.fromisoformat(result["completed"])
    if (
        result.get("schema") != RESULT_SCHEMA
        or result.get("benchmark_source", {}).get("kind") != "holdout"
        or result["snapshot_id"] != snapshot_id
        or result["training_receipt_sha256"] != receipt_sha256
        or not math.isfinite(gain)
        or not -100 <= gain <= 100
        or not date.fromisoformat(state["completed"]) <= completed
        or completed > datetime.now(timezone.utc).date()
    ):
        raise ValueError("Invalid training result receipt")
    return {
        "snapshot_id": snapshot_id,
        "training_repos": repos,
        "completed": completed.isoformat(),
        "consecutive_flat": state["consecutive_flat"] + 1 if gain < 0.50 else 0,
    }


def receipt_digest(directory: Path) -> str:
    """Identify the receipt independently of the latest-snapshot symlink."""
    return hashlib.sha256((directory / "training-verification.json").read_bytes()).hexdigest()


def bootstrap(state_dir: Path, baseline: Path, result: Path) -> bool:
    """Seed recurring state from the verified, completed first comparison."""
    path = state_dir / "state.json"
    with (state_dir / "dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            return True
        if not result.exists():
            return False
        baseline = baseline.resolve()
        snapshot_id, repos = snapshot(baseline, verify_files=True)
        seed = {"completed": date.min.isoformat(), "consecutive_flat": 0}
        state = finish(seed, snapshot_id, repos, receipt_digest(baseline), read_json(result))
        write_state(path, state)
        return True


def main() -> None:
    """Run once. systemd supplies the schedule and collects status in journald."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--latest", type=Path, required=True)
    parser.add_argument("--launcher", type=Path, required=True)
    parser.add_argument("--baseline-snapshot", type=Path)
    parser.add_argument("--baseline-result", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if (args.baseline_snapshot is None) != (args.baseline_result is None):
        parser.error("Baseline snapshot and result must be supplied together")
    if args.baseline_snapshot and not bootstrap(
        args.state_dir, args.baseline_snapshot, args.baseline_result
    ):
        print("waiting_for_initial_evaluation", flush=True)  # noqa: T201
        return
    outcome = dispatch(
        args.state_dir, args.latest, args.launcher.resolve(), datetime.now(timezone.utc).date()
    )
    print(outcome, flush=True)  # noqa: T201 - systemd records this status


if __name__ == "__main__":
    main()
