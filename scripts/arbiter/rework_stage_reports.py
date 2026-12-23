#!/usr/bin/env python3
"""Build and stage text-free reports for the new scans in a pinned snapshot."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

MAX_REPORT_BYTES = 40 * 1024 * 1024
MIN_REPORT_PRS = 300
INPUTS = (
    "enumeration.json",
    "prs.jsonl",
    "s2.jsonl.gz",
    "features.jsonl.gz",
    "corrective.cr-0.2.0.jsonl.gz",
    "repo.git",
)


def read_plan(snapshot: Path) -> dict:
    """Verify the provenance that determines the pinned cohort and window."""
    data = (snapshot / "inputs-private.json").read_bytes()
    expected = f"hok-3725-{hashlib.sha256(data).hexdigest()[:20]}"
    if snapshot.name != expected:
        raise ValueError("Snapshot provenance does not match the snapshot ID")
    return json.loads(data)["plan"]


def report_files(report: Path, repo: str) -> tuple[int, str]:
    """Check the SDK report identity and matching build receipt before upload."""
    body = report.read_bytes()
    digest = hashlib.sha256(body).hexdigest()
    payload = json.loads(body)
    summary = json.loads(report.with_suffix(".summary.json").read_text())
    identity = payload["repo"]
    if (
        payload["schema_version"] != "arbiter_report/v2"
        or f'{identity["owner"]}/{identity["name"]}'.casefold() != repo.casefold()
        or summary["sha256"] != digest
        or summary["prs"] != len(payload["prs"])
    ):
        raise ValueError("Report does not match its SDK build receipt")
    return len(payload["prs"]), digest


def put(bucket: str, key: str, file: Path) -> None:
    """Write a single JSON object using the instance role."""
    result = subprocess.run(
        [  # noqa: S603 - arguments are passed without a shell
            shutil.which("aws") or "/usr/bin/aws",
            "s3api",
            "put-object",
            "--bucket",
            bucket,
            "--key",
            key,
            "--body",
            str(file),
            "--content-type",
            "application/json",
            "--checksum-algorithm",
            "SHA256",
            "--no-cli-pager",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("Report staging upload failed")


def stage(args: argparse.Namespace, plan: dict, repos: list[str]) -> dict:
    """Resume builds and publish the batch manifest after report uploads."""
    snapshot = args.snapshot
    batch = f"canary-{args.limit}" if args.limit else "full"
    out = args.work_dir / snapshot.name / batch
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    prefix = f"reports/{snapshot.name}/{batch}"
    window = plan["window"]
    published, skipped = [], {}
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    with (out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for repo in repos:
            slug = repo.replace("/", "__")
            report = out / f"{slug}.json"
            try:
                prs, digest = report_files(report, repo)
            except (OSError, KeyError, ValueError, TypeError):
                result = subprocess.run(
                    [  # noqa: S603 - pinned SDK and validated slug
                        shutil.which("node") or "/usr/bin/node",
                        str(args.sdk_cli),
                        "corpus-repo-report",
                        "--cache-dir",
                        str(snapshot / "corpus"),
                        "--repo",
                        repo,
                        "--merged-from",
                        window["merged_from"],
                        "--merged-until",
                        window["merged_until"],
                        "--as-of",
                        plan["as_of"],
                        "--out",
                        str(out),
                    ],
                    env=env,
                    capture_output=True,
                    check=False,
                )
                if result.returncode:
                    skipped[repo] = "build_failed"
                    continue
                prs, digest = report_files(report, repo)
            size = report.stat().st_size
            if prs < MIN_REPORT_PRS or size > MAX_REPORT_BYTES:
                skipped[repo] = "too_few_prs" if prs < MIN_REPORT_PRS else "too_large"
                continue
            key = f"{prefix}/{report.name}"
            put(args.bucket, key, report)
            published.append({"repo": repo, "key": key, "sha256": digest, "prs": prs})
        manifest = out / "manifest.json"
        manifest.write_text(
            json.dumps(
                {"snapshot": snapshot.name, "reports": published, "skipped": skipped},
                sort_keys=True,
            )
            + "\n"
        )
        put(args.bucket, f"{prefix}/manifest.json", manifest)
    return {
        "staged": len(published),
        "skipped": len(skipped),
        "manifest": f"{prefix}/manifest.json",
    }


def main() -> None:
    """Build reports only after the initial comparison has published its result."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--sdk-cli", type=Path)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--bucket")
    parser.add_argument("--comparison-result", type=Path)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    args.snapshot = args.snapshot.resolve()
    os.umask(0o077)
    plan = read_plan(args.snapshot)
    repos = sorted(
        entry["repo"]
        for entry in plan["repos"]
        if not entry["imported"] and entry["role"] in ("training", "held_out")
    )
    if not all(re.fullmatch(r"[\w.-]+/[\w.-]+", repo) for repo in repos):
        raise ValueError("Unsupported repository slug in snapshot")
    repos = repos[: args.limit]
    missing = sum(
        not all(
            (args.snapshot / "corpus" / repo.replace("/", "__") / name).exists() for name in INPUTS
        )
        for repo in repos
    )
    if args.publish:
        if not (args.sdk_cli and args.work_dir and args.bucket and args.comparison_result):
            parser.error("--publish requires SDK CLI, work directory, bucket and comparison result")
        if not args.comparison_result.is_file():
            parser.error("report generation is deferred until the comparison result exists")
        if missing:
            parser.error(f"{missing} selected scans lack required inputs")
        result = stage(args, plan, repos)
    else:
        result = {"selected": len(repos), "missing_inputs": missing, "dry_run": True}
    print(json.dumps(result), flush=True)  # noqa: T201 - aggregate status


if __name__ == "__main__":
    main()
