#!/usr/bin/env python3
"""Build and stage text-free reports for the new scans in a pinned snapshot."""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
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


def outcome_check(snapshot: Path, plan: dict) -> dict:
    """Compare rework evidence in the new scans with the repos already published.

    A scan can finish cleanly with one kind of evidence missing. In December 2026 the
    scan token could not see issue mentions, so no fix was found through an issue.
    """
    totals = {}
    for side, imported in (("new", False), ("published", True)):
        rows = reworked = issue_links = 0
        for entry in plan["repos"]:
            if entry["imported"] is not imported:
                continue
            repo = snapshot / "corpus" / entry["repo"].replace("/", "__")
            summary = json.loads((repo / "corrective.cr-0.2.0.summary.json").read_text())
            month = summary["corrective_by_horizon"]["30"]
            rows += month["rows"]
            reworked += month["true"]
            with gzip.open(repo / "candidates.jsonl.gz", "rt") as lines:
                issue_links += sum("closes_issue_citing_original" in line for line in lines)
        totals[side] = {
            "rework_rate": round(reworked / rows, 5) if rows else None,
            "issue_links": issue_links,
        }
    if totals["published"]["issue_links"] and not totals["new"]["issue_links"]:
        raise ValueError("The new scans found no fixes through issues. Check the scan token")
    return totals


def sdk_commit(sdk: Path, attribution_version: str) -> str:
    """Return the SDK's commit, refusing one with edits or another attribution rule."""

    def git(*args: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed git commands
            [shutil.which("git") or "/usr/bin/git", "-C", str(sdk), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("The SDK checkout has local edits")
    built = (sdk / "packages/scan/dist/attribution/public-agents.js").read_text()
    found = re.search(r"PUBLIC_AGENT_ATTRIBUTION_VERSION = ['\"]([^'\"]+)", built)
    if not found or found[1] != attribution_version:
        raise ValueError(
            f"The SDK attributes agents with {found[1] if found else 'an unknown version'}, "
            f"not {attribution_version}"
        )
    return git("rev-parse", "HEAD")


def report_files(report: Path, repo: str) -> tuple[int, int, str]:
    """Check the report against its SDK build receipt: PRs, compact size, digest."""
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
    # The site uploader sends compact JSON, and the limit applies to that.
    compact = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
    return len(payload["prs"]), compact, digest


def s3_client() -> object:
    """Return an S3 client with the instance role. The server has boto3 and no AWS CLI."""
    import boto3

    return boto3.client("s3", region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"))


def put(s3: object, bucket: str, key: str, file: Path) -> None:
    """Write a single JSON object."""
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=file.read_bytes(),
        ContentType="application/json",
        ChecksumAlgorithm="SHA256",
    )


def build(args: argparse.Namespace, plan: dict, out: Path, repo: str) -> tuple[int, int, str]:
    """Return a finished report's facts, building it when this SDK has not yet."""
    report = out / f'{repo.replace("/", "__")}.json'
    try:
        return report_files(report, repo)
    except (OSError, KeyError, ValueError, TypeError):
        pass
    reuse = []
    if args.reuse_features and (args.reuse_features / report.name).exists():
        reuse = ["--reuse-features", str(args.reuse_features)]
    result = subprocess.run(  # noqa: S603 - pinned SDK and validated slug
        [
            shutil.which("node") or "/usr/local/bin/node",
            f"--max-old-space-size={args.heap_mb}",
            str(args.sdk_dir / "packages/scan/dist/cli.js"),
            "corpus-repo-report",
            "--cache-dir",
            str(args.snapshot / "corpus"),
            "--repo",
            repo,
            "--merged-from",
            plan["window"]["merged_from"],
            "--merged-until",
            plan["window"]["merged_until"],
            "--as-of",
            plan["as_of"],
            "--out",
            str(out),
            *reuse,
        ],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        capture_output=True,
        check=False,
    )
    if result.returncode:
        report.with_suffix(".error.log").write_bytes(result.stderr[-4000:])
        raise RuntimeError("build_failed")
    return report_files(report, repo)


def stage(args: argparse.Namespace, plan: dict, repos: list[str], commit: str) -> dict:
    """Resume builds and publish the batch manifest after report uploads.

    Reports are kept in a folder named for the SDK commit, so a report from
    another SDK version is never reused. A canary's reports serve the full batch.
    """
    batch = f"canary-{args.limit}" if args.limit else "full"
    home = args.work_dir / args.snapshot.name / commit
    out = home / "reports"
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    prefix = f"reports/{args.snapshot.name}/{commit}/{batch}"
    s3 = s3_client()

    def one(repo: str) -> tuple[str, dict | str]:
        try:
            prs, size, digest = build(args, plan, out, repo)
        except (RuntimeError, OSError, KeyError, ValueError, TypeError):
            return repo, "build_failed"
        if prs < MIN_REPORT_PRS:
            return repo, "too_few_prs"
        if size > MAX_REPORT_BYTES:
            return repo, "too_large"
        name = f'{repo.replace("/", "__")}.json'
        put(s3, args.bucket, f"{prefix}/{name}", out / name)
        return repo, {"repo": repo, "key": f"{prefix}/{name}", "sha256": digest, "prs": prs}

    with (home / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with ThreadPoolExecutor(args.jobs) as pool:
            results = list(pool.map(one, repos))
        published = [entry for _, entry in results if isinstance(entry, dict)]
        skipped = {repo: entry for repo, entry in results if isinstance(entry, str)}
        manifest = home / f"{batch}.manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "snapshot": args.snapshot.name,
                    "sdk_commit": commit,
                    "attribution_version": args.attribution_version,
                    "reports": published,
                    "skipped": skipped,
                },
                sort_keys=True,
            )
            + "\n"
        )
        put(s3, args.bucket, f"{prefix}/manifest.json", manifest)
    return {
        "staged": len(published),
        "skipped": {
            why: list(skipped.values()).count(why) for why in sorted(set(skipped.values()))
        },
        "manifest": f"{prefix}/manifest.json",
    }


def main() -> None:
    """Check the inputs and print counts, or build and stage with --publish."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--sdk-dir", type=Path, help="A built hokusai-sdk checkout")
    parser.add_argument("--attribution-version", help="The rule the SDK must use, such as 2.0.0")
    parser.add_argument("--reuse-features", type=Path, help="Earlier reports for the same PRs")
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--heap-mb", type=int, default=8192)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--bucket")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.jobs < 1:
        parser.error("--jobs must be positive")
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
    outcomes = outcome_check(args.snapshot, plan)
    missing = sum(
        not all(
            (args.snapshot / "corpus" / repo.replace("/", "__") / name).exists() for name in INPUTS
        )
        for repo in repos
    )
    if args.publish:
        if not (args.sdk_dir and args.attribution_version and args.work_dir and args.bucket):
            parser.error(
                "--publish requires --sdk-dir, --attribution-version, --work-dir and --bucket"
            )
        if missing:
            parser.error(f"{missing} selected scans lack required inputs")
        commit = sdk_commit(args.sdk_dir, args.attribution_version)
        result = stage(args, plan, repos, commit)
    else:
        result = {"selected": len(repos), "missing_inputs": missing, "dry_run": True}
    result["outcomes"] = outcomes
    print(json.dumps(result), flush=True)  # noqa: T201 - aggregate status


if __name__ == "__main__":
    main()
