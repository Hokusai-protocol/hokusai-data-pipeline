#!/usr/bin/env python3
# ruff: noqa: S603, S607 - local SDK executables and arguments
"""Build a verified, single-window training snapshot on the scan server."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path
from typing import TextIO

import pandas as pd

from scripts.arbiter import rework_retrain
from src.arbiter import rework_dataset as dataset

WINDOW = {"merged_from": "2026-04-01", "merged_until": "2026-08-01"}
WINDOW_KEY = "_".join(WINDOW.values())
CUTOFF = "2026-10-01T00:00:00.000Z"
MERGE_KEY = ["repo", "pr_number", "merge_sha"]
VIEWS = {"training": rework_retrain.TRAIN_VIEW, "held_out": rework_retrain.EVAL_VIEW}
JOIN_BATCH_REPOS = 32


def select_scans(queue: dict, window_key: str = WINDOW_KEY) -> dict:
    """Use the queue's existing sides and reject ambiguous identities."""
    selected = {}
    seen_names, seen_ids = set(), set()
    for entry in queue["repos"]:
        repo = entry["repo"]
        aliases = {name.casefold() for name in [repo, *entry["names"]]}
        repo_id = entry["id"]
        if aliases & seen_names or (repo_id is not None and repo_id in seen_ids):
            raise ValueError("Queue repository identities overlap")
        seen_names.update(aliases)
        if repo_id is not None:
            seen_ids.add(repo_id)
        scan = entry["scans"].get(window_key)
        if entry["role"] in VIEWS and scan and scan["status"] == "done":
            if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
                raise ValueError("Unsupported queue repository name")
            selected[repo] = (entry["role"], Path(scan["corpus"]), bool(scan.get("imported")))
    if {side for side, _, _ in selected.values()} != VIEWS.keys():
        raise ValueError("Queue has no completed scans on one side")
    if len({repo.replace("/", "__") for repo in selected}) != len(selected):
        raise ValueError("Queue repository directory names overlap")
    return selected


def measure(
    work: Path, sdk: Path, scans: dict, window: dict, cutoff: str
) -> tuple[pd.DataFrame, dict, dict]:
    """Stage scan links and reuse the SDK's merge-time eligibility measurement."""
    corpus = work / "corpus"
    corpus.mkdir()
    for repo, (_, source, imported) in scans.items():
        slug = repo.replace("/", "__")
        source = source.resolve(strict=True)
        (corpus / slug).symlink_to((source / slug).resolve(strict=True))
        if not imported:
            target = rework_retrain.read_json(source.parent / "jobs" / slug / "target.json")
            if target["exit"] != 0:
                raise ValueError("A fresh scan lacks a successful target receipt")
    sdk_commit = subprocess.check_output(
        ["git", "-C", str(sdk), "rev-parse", "HEAD"], text=True
    ).strip()
    plan = {
        "sdk_commit": sdk_commit,
        "label_definition": dataset.DEFAULT_TARGET_DEFINITION,
        "window": window,
        "as_of": cutoff,
        "horizons_days": list(dataset.HORIZONS),
        "repos": [
            {"repo": repo, "role": scans[repo][0], "imported": scans[repo][2]}
            for repo in sorted(scans)
        ],
    }
    manifest = work / "manifest.json"
    manifest.write_text(json.dumps(plan, sort_keys=True))
    with (work / "measure.log").open("w") as log:
        subprocess.run(
            [
                "node",
                "--max-old-space-size=4096",
                str(Path(__file__).with_name("measure_rework_scan.mjs")),
                str(sdk),
                str(work),
            ],
            stdout=log,
            stderr=log,
            check=True,
        )
    summary = rework_retrain.read_json(work / "measurement.json")
    if summary["inputs"].keys() != scans.keys():
        raise ValueError("SDK measurement did not cover every selected scan")
    with (work / "measured.jsonl").open() as stream:
        eligible, counts = eligibility(stream, scans)
    if counts["measured"] != summary["prs"]:
        raise ValueError("SDK measurement row count disagrees with its receipt")
    return eligible, counts, {"plan": plan, "inputs": summary["inputs"]}


def eligibility(stream: TextIO, scans: dict) -> tuple[pd.DataFrame, dict]:
    """Keep unique primary PRs with complete merge-time inputs and resolved labels."""
    counts, eligible, seen = Counter(), [], set()
    for line in stream:
        row = json.loads(line)
        key = (row["repo"], row["pr_number"])
        if key[0] not in scans or key in seen:
            raise ValueError("SDK measurement contains an unknown or duplicate PR")
        seen.add(key)
        counts["measured"] += 1
        if not row["primary"] or row["dependency_bot"] or row["bot"]:
            counts["non_primary"] += 1
        elif not all(row["has_text"].get(field) is True for field in ("title", "body", "diff")):
            counts["missing_text"] += 1
        elif row["outcomes"]["30"]["status"] != "resolved":
            counts["unresolved"] += 1
        else:
            eligible.append((*key, row["merge_sha"]))
    return pd.DataFrame(eligible, columns=MERGE_KEY), dict(counts)


def assemble(
    work: Path, eligible: pd.DataFrame, scans: dict, cutoff: str, window: dict
) -> tuple[dict, int]:
    """Validate the selected input features and preserve the pinned repository split."""
    columns, _ = dataset.audit_feature_columns(None)
    repos = sorted(eligible["repo"].unique())
    joined, versions = [], None
    for start in range(0, len(repos), JOIN_BATCH_REPOS):
        group = repos[start : start + JOIN_BATCH_REPOS]
        loaded = dataset.load_repo_rows(
            group,
            features_root=work / "corpus",
            labels_root=work / "corpus",
            target_definition=dataset.DEFAULT_TARGET_DEFINITION,
            horizon_days=30,
            columns=columns,
            weights=dataset.DEFAULT_PROVENANCE_WEIGHTS,
        )
        if pd.Timestamp(loaded.versions["label_as_of"]) != pd.Timestamp(cutoff):
            raise ValueError("Labels do not have the pinned cutoff")
        if versions is not None and versions != loaded.versions:
            raise ValueError("Scan batches do not agree on the pinned label versions")
        versions = loaded.versions
        batch = eligible[eligible["repo"].isin(group)]
        joined.append(loaded.rows.merge(batch, on=MERGE_KEY, validate="one_to_one"))
    if not joined:
        raise ValueError("No eligible rows survived measurement")
    rows = pd.concat(joined, ignore_index=True)
    in_window = (rows["as_of"] >= window["merged_from"]) & (rows["as_of"] < window["merged_until"])
    outside_window = int((~in_window).sum())
    rows = rows[in_window]
    roles = rows["repo"].map({repo: side for repo, (side, _, _) in scans.items()})
    views = {view: rows[roles == side].reset_index(drop=True) for side, view in VIEWS.items()}
    train, evaluation = views[rework_retrain.TRAIN_VIEW], views[rework_retrain.EVAL_VIEW]
    split = dataset.LeaveRepoOut(tuple(evaluation["repo"].unique()), tuple(train["repo"].unique()))
    dataset.check_split(train, evaluation, split, label_as_of=pd.Timestamp(cutoff))
    return views, outside_window


def publish(root: Path, work: Path, views: dict, provenance: dict, exclusions: dict) -> dict:
    """Write immutable views and atomically make the verified snapshot visible."""
    payload = json.dumps(provenance, sort_keys=True).encode()
    snapshot_id = f"hok-3725-{hashlib.sha256(payload).hexdigest()[:20]}"
    target = root / snapshot_id
    if not target.exists():
        ready = work / snapshot_id
        ready.mkdir()
        outputs = {}
        for view, rows in views.items():
            path = ready / f"{view}.parquet"
            rows.to_parquet(path, index=False)
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            outputs[view] = {
                "sha256": digest,
                "rows": len(rows),
                "repos": int(rows["repo"].nunique()),
                "positive": int(rows["label"].sum()),
            }
        receipt = {
            "snapshot_id": snapshot_id,
            "validator_passed": True,
            "holdout_disjointness_verified": True,
            "outputs": outputs,
            "exclusions": exclusions,
        }
        (ready / "training-verification.json").write_text(json.dumps(receipt, sort_keys=True))
        (ready / "inputs-private.json").write_bytes(payload)
        # Keep the corpus links with their snapshot after the temporary workspace is removed.
        (work / "corpus").rename(ready / "corpus")
        ready.rename(target)
    rework_retrain.snapshot(target, verify_files=True)
    latest = work / "latest"
    latest.symlink_to(snapshot_id)
    latest.replace(root / "latest")
    return rework_retrain.read_json(target / "training-verification.json")


def build(queue: dict, sdk: Path, root: Path, window: dict, cutoff: str) -> dict:
    """Build one window from a consistent read of the queue."""
    os.environ["HOKUSAI_SCAN_CMD"] = shlex.join(
        ["node", str(sdk.resolve() / "packages/scan/dist/cli.js")]
    )
    root.mkdir(parents=True, exist_ok=True)
    scans = select_scans(queue, f'{window["merged_from"]}_{window["merged_until"]}')
    with tempfile.TemporaryDirectory(dir=root, prefix=".building-") as temporary:
        work = Path(temporary)
        eligible, exclusions, provenance = measure(work, sdk, scans, window, cutoff)
        views, exclusions["outside_merge_window"] = assemble(work, eligible, scans, cutoff, window)
        provenance["assembler_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        measure_script = Path(__file__).with_name("measure_rework_scan.mjs")
        provenance["measurement_sha256"] = hashlib.sha256(measure_script.read_bytes()).hexdigest()
        return publish(root, work, views, provenance, exclusions)


def main() -> None:
    """Build from a consistent read of the queue while scanning continues."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", required=True, type=Path)
    parser.add_argument("--sdk", required=True, type=Path)
    parser.add_argument("--snapshots", required=True, type=Path)
    parser.add_argument(
        "--from", dest="merged_from", type=date.fromisoformat, default=WINDOW["merged_from"]
    )
    parser.add_argument("--until", type=date.fromisoformat, default=WINDOW["merged_until"])
    parser.add_argument("--cutoff", type=date.fromisoformat, default=CUTOFF[:10])
    args = parser.parse_args()
    os.umask(0o077)
    if not args.merged_from < args.until <= args.cutoff:
        parser.error("The merge window and cutoff are out of order")
    window = {"merged_from": args.merged_from.isoformat(), "merged_until": args.until.isoformat()}
    receipt = build(
        rework_retrain.read_json(args.queue),
        args.sdk,
        args.snapshots.resolve(),
        window,
        args.cutoff.isoformat() + "T00:00:00.000Z",
    )
    print(json.dumps(receipt, sort_keys=True))  # noqa: T201 - only aggregate counts and digests


if __name__ == "__main__":
    main()
