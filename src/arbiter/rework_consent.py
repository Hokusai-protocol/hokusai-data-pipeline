"""Validate the minimum private-repository consent record for Rework Risk.

The command-line scanner reads a record from a file (``require_consent``). The
live API keeps records in its database and checks each one against the repo
asked for and the current disclosure (``check_consent_record``, HOK-3734).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

# The disclosure a private repo's admin agreed to: who reads the PR (Tinker) and what
# Hokusai keeps. It must equal DISCLOSURE_VERSION in the website's
# packages/web/src/lib/rework-check/disclosure.ts. Bump both together; a record for an
# older version no longer allows scoring, so the admin is asked again.
CURRENT_DISCLOSURE_VERSION = "2026-12-18"

_FIELDS = ("who", "repo", "when", "disclosure_version")


class ConsentError(ValueError):
    """A record does not allow scoring this repo. ``reason`` is safe to return."""

    def __init__(self, reason: str) -> None:  # noqa: ANN101
        super().__init__(reason)
        self.reason = reason


def _check_fields(record: Any, repo: str) -> None:  # noqa: ANN401 - parsed JSON
    """Raise ``ConsentError`` unless the record is complete, dated and names ``repo``."""
    if not isinstance(record, Mapping) or any(
        not isinstance(record.get(k), str) or not record[k].strip() for k in _FIELDS
    ):
        raise ConsentError("incomplete")
    if record["repo"].casefold() != repo.casefold():
        raise ConsentError("repo_mismatch")
    try:
        when = datetime.fromisoformat(record["when"].replace("Z", "+00:00"))
    except ValueError:
        raise ConsentError("incomplete") from None
    if when.tzinfo is None or when.utcoffset() is None:
        raise ConsentError("incomplete")


def check_consent_record(
    record: Mapping[str, Any],
    repo: str,
    *,
    claimed_version: str | None,
    current_version: str = CURRENT_DISCLOSURE_VERSION,
) -> None:
    """Refuse unless the record names ``repo`` and the current disclosure.

    ``claimed_version`` is the version the caller says the admin agreed to; it
    must match the stored record, so a caller cannot upgrade an old consent.
    """
    _check_fields(record, repo)
    if record["disclosure_version"] != current_version:
        raise ConsentError("disclosure_outdated")
    if claimed_version != record["disclosure_version"]:
        raise ConsentError("disclosure_mismatch")


def require_consent(repo: str, visibility: str, path: Path | None) -> None:
    """Refuse private scoring unless the supplied record identifies this repo and disclosure.

    HOK-3550 owns consent collection, disclosure version policy, and withdrawal.
    """
    if visibility == "public":
        return
    if visibility != "private":
        raise ValueError("Visibility must be public or private")
    if path is None:
        raise ValueError("Private repository scoring requires a consent file")
    try:
        _check_fields(json.loads(path.read_text()), repo)
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError("Invalid consent file for private repository") from exc
