#!/usr/bin/env python3
"""Check the Python feature port against the SDK's rows in local corpora (HOK-3643).

For each corpus repo directory (with ``prs.jsonl``, ``enumeration.json``,
``feature-evidence/`` and a backfilled ``repo.git``), recompute every row the
SDK wrote to ``features.jsonl.gz`` and compare the model's 28 columns.

Output names repos only by digest and PRs only by number: never print corpus
repository names (development repos are blinded).

    python scripts/arbiter/rework_live_parity.py ~/hokusai-data/<run>/corpus/* --limit 300
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import random
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.arbiter.rework_live import features as rf  # noqa: E402

BATCH = 25


def _batch_items(directory: Path) -> dict[int, Any]:
    items: dict[int, Any] = {}
    if not directory.is_dir():
        return items
    for path in directory.glob("*.json.gz"):
        with gzip.open(path, "rt") as f:
            for item in json.load(f)["items"]:
                items[item["pr_number"]] = item["value"]
    return items


def _evidence(repo_dir: Path) -> dict[int, rf.PrEvidence]:
    evidence = _batch_items(repo_dir / "feature-evidence" / "evidence")
    timeline = _batch_items(repo_dir / "feature-evidence" / "timeline")
    out: dict[int, rf.PrEvidence] = {}
    for number, value in evidence.items():
        events = timeline.get(number)
        if not value or not events:
            continue
        merged = {
            **value,
            "dismissals": events.get("dismissals") or [],
            "label_events": events.get("label_events") or [],
            "renames": events.get("renames") or [],
        }
        out[number] = rf.PrEvidence.from_capture(merged)
    return out


def _jsonl(text: str) -> list[dict[str, Any]]:
    """Rows of a JSONL file, skipping a line an interrupted writer left unfinished."""
    rows = []
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool) or left is None or right is None:
        return left is right or left == right and type(left) is type(right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(left, right, rel_tol=0, abs_tol=1e-9)
    return left == right


def check_repo(repo_dir: Path, limit: int, seed: int) -> dict[str, Any]:
    """Recompute a sample of one corpus repo's rows and count mismatches by column."""
    branch = json.loads((repo_dir / "enumeration.json").read_text())["branch"]
    records = {r["pr_number"]: r for r in _jsonl((repo_dir / "prs.jsonl").read_text())}
    with gzip.open(repo_dir / "features.jsonl.gz", "rt") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    if limit and len(rows) > limit:
        rows = random.Random(seed).sample(rows, limit)
    git_dir = repo_dir / "repo.git"
    index = rf.build_history_index(
        git_dir,
        f"refs/heads/{branch}",
        frozenset(records[r["pr_number"]]["merge_sha"] for r in rows if r["pr_number"] in records),
    )
    evidence = _evidence(repo_dir)
    mismatched: Counter[str] = Counter()
    examples: dict[str, list[tuple[int, Any, Any]]] = {}
    compared = 0
    for row in rows:
        record = records[row["pr_number"]]
        found = evidence.get(row["pr_number"])
        identity = rf.PrIdentity(
            pr_number=record["pr_number"],
            author_login=record.get("author_login"),
            author_type=record.get("author_type"),
            member_commits=record.get("member_commits"),
            batched=record.get("batched"),
        )
        git = rf.git_columns(
            index=index,
            git_dir=git_dir,
            base_sha=record["base_sha"],
            head_sha=record["merge_sha"],
            as_of=record["merged_at"],
            emails=rf.author_emails(record.get("author_login"), found),
            email_fallback_sha=record["merge_sha"],
        )
        landing = None if record.get("batched") else index.landing_messages.get(record["merge_sha"])
        ours = rf.extract_features(
            identity=identity,
            evidence=found,
            as_of=record["merged_at"],
            git=git,
            landing_message=landing,
        )
        compared += 1
        for column in rf.MODEL_COLUMNS:
            theirs = row["features"].get(column)
            if not _same(ours[column], theirs):
                mismatched[column] += 1
                examples.setdefault(column, [])
                if len(examples[column]) < 3:
                    examples[column].append((row["pr_number"], ours[column], theirs))
    return {
        "repo_sha256": hashlib.sha256(str(repo_dir.name).encode()).hexdigest()[:12],
        "rows": compared,
        "mismatched_rows_by_column": dict(mismatched),
        "examples": examples,
    }


def main() -> int:
    """Check each repo directory and print one JSON line per repo."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_dirs", nargs="+", type=Path)
    parser.add_argument("--limit", type=int, default=300, help="rows sampled per repo (0 = all)")
    parser.add_argument("--seed", type=int, default=3643)
    args = parser.parse_args()
    failed = 0
    for repo_dir in args.repo_dirs:
        if not (repo_dir / "features.jsonl.gz").exists() or not (repo_dir / "repo.git").exists():
            continue
        try:
            result = check_repo(repo_dir, args.limit, args.seed)
        except Exception as error:  # noqa: BLE001 - report and go on; names stay out
            digest = hashlib.sha256(str(repo_dir.name).encode()).hexdigest()[:12]
            print(json.dumps({"repo_sha256": digest, "error": type(error).__name__}))  # noqa: T201
            failed += 1
            continue
        failed += bool(result["mismatched_rows_by_column"])
        print(json.dumps(result, default=str))  # noqa: T201
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
