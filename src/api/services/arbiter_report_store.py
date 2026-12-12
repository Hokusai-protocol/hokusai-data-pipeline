"""Validation and S3 persistence for hosted Arbiter report content."""

from __future__ import annotations

import json
import math
import re
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError
from jsonschema import Draft202012Validator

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


def validate_report(body: bytes) -> tuple[str, str, str]:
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
    return version, org, name


class S3ArbiterReportStore:
    """Store report versions independently so withdrawing a v2 can reveal its v1."""

    def __init__(self: S3ArbiterReportStore, *, bucket: str, client: Any) -> None:
        self.bucket = bucket
        self.client = client

    def store(self: S3ArbiterReportStore, body: bytes) -> None:
        """Save the original bytes after validation, under the report's own slug."""
        version, org, repo = validate_report(body)
        self.client.put_object(
            Bucket=self.bucket,
            Key=f"arbiter/reports/{version}/{org}/{repo}.json",
            Body=body,
            ContentType="application/json",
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
