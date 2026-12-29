#!/usr/bin/env python3
"""Download and check a staged report batch for the site ingester."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def get(bucket: str, key: str, target: Path) -> None:
    """Download one object with the off-server runner's AWS credentials."""
    subprocess.run(  # noqa: S603 - validated object keys are passed without a shell
        [
            shutil.which("aws") or "/usr/bin/aws",
            "s3api",
            "get-object",
            "--bucket",
            bucket,
            "--key",
            key,
            "--no-cli-pager",
            str(target),
        ],
        stdout=subprocess.DEVNULL,
        check=True,
    )


def main() -> None:
    """Make a verified directory and roster for the existing site uploader."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(
        r"reports/hok-3725-[0-9a-f]{20}/[0-9a-f]{40}/(?:full|canary-[1-9]\d*)/manifest.json",
        args.manifest,
    ):
        parser.error("invalid batch manifest key")
    prefix = args.manifest.removesuffix("/manifest.json")
    os.umask(0o077)
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out) as temp:
        directory = Path(temp)
        manifest = directory / "manifest.json"
        get(args.bucket, args.manifest, manifest)
        batch = json.loads(manifest.read_text())
        if [batch["snapshot"], batch["sdk_commit"]] != prefix.split("/")[1:3]:
            raise ValueError("Report manifest belongs to a different snapshot or SDK")
        repos = []
        for entry in batch["reports"]:
            repo = entry["repo"]
            if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
                raise ValueError("Invalid repository slug")
            name = f'{repo.replace("/", "__")}.json'
            key = f"{prefix}/{name}"
            if entry["key"] != key:
                raise ValueError("Report object key does not match its repository")
            report = directory / name
            get(args.bucket, key, report)
            with report.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != entry["sha256"]:
                raise ValueError("Downloaded report does not match batch digest")
            repos.append(repo)
        if len({repo.casefold() for repo in repos}) != len(repos):
            raise ValueError("Batch contains duplicate repository identities")
        for artifact in directory.iterdir():
            artifact.replace(args.out / artifact.name)
        roster = directory / "repos.txt"
        roster.write_text("".join(f"{repo}\n" for repo in repos))
        roster.replace(args.out / "repos.txt")
    print(json.dumps({"verified": len(repos), "skipped": len(batch["skipped"])}))  # noqa: T201


if __name__ == "__main__":
    main()
