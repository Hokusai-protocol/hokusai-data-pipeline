#!/usr/bin/env python3
"""Prepare and start the first expanded Rework Risk run on the free tier."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from scripts.arbiter import rework_expand_bundle, rework_retrain


def fetch_contributed(run: Path, snapshot_id: str) -> Path | None:
    """Fetch the PRs exported for this run, if ``REWORK_TRAINING_BUCKET`` is set (HOK-3646).

    ``python -m src.arbiter.rework_contributions export --run <snapshot_id>`` writes them. A
    run with none exported trains on public repos only. The first answer is kept, so a
    resumed run never changes its inputs.
    """
    bucket = os.environ.get("REWORK_TRAINING_BUCKET", "").strip()
    path, none = run / "contributed-private.jsonl", run / "contributed-none"
    if not bucket or none.exists():
        return None
    if not path.exists():
        import boto3

        client = boto3.client("s3")
        try:
            body = client.get_object(Bucket=bucket, Key=f"exports/{snapshot_id}.jsonl")["Body"]
        except client.exceptions.NoSuchKey:
            none.touch()
            return None
        partial = path.with_suffix(".partial")
        partial.write_bytes(body.read())
        partial.replace(path)
    return path


def main() -> None:
    """Resume preparation or the existing trainer in the same private run directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "baseline", "run-dir"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--min-training-repos", type=int, default=281)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    run = args.run_dir.resolve()
    snapshot = args.snapshot.resolve()
    snapshot_id, repos = rework_retrain.snapshot(snapshot, verify_files=True)
    if repos < args.min_training_repos:
        raise ValueError("Snapshot does not meet the minimum eligible training repo count")
    run.mkdir(mode=0o700, parents=True, exist_ok=True)
    provenance = run / "inputs.json"
    source = {
        "snapshot_id": snapshot_id,
        "receipt_sha256": rework_retrain.receipt_digest(snapshot),
        "baseline_sha256": (args.baseline / "archive.sha256").read_text().strip(),
    }
    if provenance.exists() and rework_retrain.read_json(provenance) != source:
        raise ValueError("Run directory belongs to different training inputs")
    if not provenance.exists():
        rework_retrain.write_state(provenance, source)
    bundle = run / "bundle"
    if not bundle.exists():
        contributed = fetch_contributed(run, snapshot_id)
        counts = rework_expand_bundle.build(snapshot, args.baseline, run, contributed)
        print(json.dumps(counts), flush=True)  # noqa: T201 - aggregate preparation status
    if args.prepare_only:
        return
    import boto3

    secret_id = os.environ["REWORK_TINKER_SECRET_ID"]
    credential = boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"]
    if not credential.strip() or credential.strip() == "unset":
        raise ValueError("Training credential is empty")
    training = [sys.executable, str(bundle / "outcome_remote.py"), "train", "--workers", "1"]
    subprocess.run(training, check=True, env={**os.environ, "TINKER_API_KEY": credential})  # noqa: S603


if __name__ == "__main__":
    main()
