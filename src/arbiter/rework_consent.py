"""Validate the minimum private-repository consent record for Rework Risk."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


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
        record = json.loads(path.read_text())
        if not isinstance(record, dict):
            raise ValueError
        if any(
            not isinstance(record.get(k), str) or not record[k].strip()
            for k in ("who", "repo", "when", "disclosure_version")
        ):
            raise ValueError
        if record["repo"].casefold() != repo.casefold():
            raise ValueError
        when = datetime.fromisoformat(record["when"].replace("Z", "+00:00"))
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid consent file for private repository") from exc
