"""Validation and S3 persistence for hosted Arbiter report content."""

from __future__ import annotations

import json
import math
import re
from contextlib import closing
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any

from botocore.exceptions import ClientError
from jsonschema import Draft202012Validator

from src.api.services.arbiter_pr_index import Index, build_pr_index

SCHEMA_DIR = Path(__file__).resolve().parents[3] / "schema" / "arbiter"
REPORT_VERSIONS = ("v2", "v1")
MAX_REPORT_BYTES = 40 * 1024 * 1024


class InvalidArbiterReportError(ValueError):
    """The input failed the hosted report content contract."""


def report_slug(org: str, repo: str) -> tuple[str, str]:
    """Return a case-insensitive GitHub slug safe to use as an S3 key."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", org):
        raise ValueError("Invalid repository owner")
    if repo in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", repo):
        raise ValueError("Invalid repository name")
    return org.lower(), repo.lower()


@lru_cache(maxsize=len(REPORT_VERSIONS))
def _validator(version: str) -> Draft202012Validator:
    schema = json.loads((SCHEMA_DIR / f"arbiter-report.{version}.schema.json").read_bytes())
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return obj


def _finite_number(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def validate_report(body: bytes) -> tuple[str, str, str, dict]:
    """Validate the pinned SDK wire schema and return the normalized storage key parts."""
    if len(body) > MAX_REPORT_BYTES:
        raise InvalidArbiterReportError("Report exceeds size limit")
    try:
        report = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_float=_finite_number,
            parse_constant=_finite_number,
        )
    except (ValueError, RecursionError) as exc:
        raise InvalidArbiterReportError("Invalid JSON report") from exc

    schema_version = report.get("schema_version") if isinstance(report, dict) else None
    for version in REPORT_VERSIONS:
        if schema_version == f"arbiter_report/{version}":
            break
    else:
        raise InvalidArbiterReportError("Unsupported report schema version")

    if not _validator(version).is_valid(report):
        raise InvalidArbiterReportError(f"Report fails arbiter_report/{version} schema validation")

    repo = report["repo"]
    try:
        org, name = report_slug(repo["owner"], repo["name"])
    except ValueError as exc:
        raise InvalidArbiterReportError("Invalid repository slug") from exc
    return version, org, name, report


class S3ArbiterReportStore:
    """Store report versions independently so withdrawing a v2 can reveal its v1."""

    def __init__(self: S3ArbiterReportStore, *, bucket: str, client: Any) -> None:
        self.bucket = bucket
        self.client = client
        self._load_pr_index = lru_cache(maxsize=8)(self._read_pr_index)
        self._pr_index_backfill = Lock()

    def store(self: S3ArbiterReportStore, body: bytes) -> None:
        """Save the original bytes after validation, under the report's own slug."""
        version, org, repo, report = validate_report(body)
        index_revision = sha256(body).hexdigest()
        key = f"arbiter/reports/{version}/{org}/{repo}.json"
        self._write_pr_index(key, index_revision, report)
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
            Metadata={"pr-index": index_revision},
        )

    def fetch(self: S3ArbiterReportStore, org: str, repo: str) -> bytes | None:
        """Return the newest supported version present for this repo."""
        org, repo = report_slug(org, repo)
        for version in REPORT_VERSIONS:
            try:
                obj = self.client.get_object(
                    Bucket=self.bucket,
                    Key=f"arbiter/reports/{version}/{org}/{repo}.json",
                )
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in {"NoSuchKey", "404"}:
                    raise
                continue
            with closing(obj["Body"]) as stream:
                return stream.read()
        return None

    def _write_pr_index(self: S3ArbiterReportStore, key: str, revision: str, report: dict) -> Index:
        index = build_pr_index(report)
        self.client.put_object(
            Bucket=self.bucket,
            Key=f"{key}.pr-index-v1/{revision}.json",
            Body=json.dumps(index, separators=(",", ":"), ensure_ascii=False).encode(),
            ContentType="application/json",
        )
        return index

    def _get_pr_index(self: S3ArbiterReportStore, key: str, revision: str) -> Index | None:
        try:
            obj = self.client.get_object(
                Bucket=self.bucket,
                Key=f"{key}.pr-index-v1/{revision}.json",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in {"NoSuchKey", "404"}:
                raise
            return None

        with closing(obj["Body"]) as stream:
            return json.load(stream)

    def _read_pr_index(self: S3ArbiterReportStore, key: str, revision: str, etag: str) -> Index:
        index = self._get_pr_index(key, revision)
        if index is not None:
            return index

        # Limit concurrent full report reads on a newly deployed task.
        with self._pr_index_backfill:
            index = self._get_pr_index(key, revision)
            if index is not None:
                return index
            # The conditional read prevents writing a new report under a stale index key.
            obj = self.client.get_object(Bucket=self.bucket, Key=key, IfMatch=etag)
            with closing(obj["Body"]) as stream:
                report = json.load(stream)
            return self._write_pr_index(key, revision, report)

    def fetch_pr_index(self: S3ArbiterReportStore, org: str, repo: str) -> Index | None:
        """Load the compact index for the same current version as fetch()."""
        org, repo = report_slug(org, repo)
        for version in REPORT_VERSIONS:
            key = f"arbiter/reports/{version}/{org}/{repo}.json"
            try:
                obj = self.client.head_object(Bucket=self.bucket, Key=key)
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in {"NoSuchKey", "404", "NotFound"}:
                    raise
                continue
            etag = obj["ETag"]
            index_revision = (
                obj.get("Metadata", {}).get("pr-index") or sha256(etag.encode()).hexdigest()
            )
            return self._load_pr_index(key, index_revision, etag)
        return None
