"""The diff a live score reads runs from the PR's own base branch."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.arbiter.rework_live import scorer
from src.arbiter.rework_live.clones import CloneCache
from src.arbiter.rework_live.github import ResolvedPr


def _git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    done = subprocess.run(  # noqa: S603
        ["git", *identity, *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,  # noqa: S607
    )
    return done.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(f"{name}\n")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def shas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Serve a repo whose integration branch is ahead of main, with one PR on it."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    out = {"main": _commit(origin, "root")}
    _git(origin, "checkout", "-q", "-b", "auto/integration")
    out["integration"] = _commit(origin, "landed-earlier")
    _git(origin, "checkout", "-q", "-b", "task")
    out["head"] = _commit(origin, "this-pr")
    _git(origin, "update-ref", "refs/pull/5/head", out["head"])
    _git(origin, "config", "uploadpack.allowFilter", "true")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/octo/hello.git")
    return out


@pytest.mark.parametrize("base_ref", ["auto/integration", "main"])
def test_diff_starts_at_the_prs_base_branch(
    base_ref: str, shas: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def git_columns(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {}  # stops scoring here, as diff_unavailable

    monkeypatch.setattr(scorer.rf, "git_columns", git_columns)
    monkeypatch.setattr(scorer.rf, "author_emails", lambda *_: frozenset())
    resolved = ResolvedPr(
        repo="octo/hello",
        pr_number=5,
        head_sha=shas["head"],
        state="OPEN",
        is_draft=False,
        created_at="2026-01-01T00:00:00Z",
        base_ref=base_ref,
        default_branch="main",
        default_branch_sha=shas["main"],
        author_login="dev",
        author_type="User",
        disk_usage_kb=1,
    )

    with pytest.raises(scorer.ScoreError, match="diff_unavailable"):
        scorer.score_revision(
            resolved,
            SimpleNamespace(),
            as_of=datetime(2026, 1, 2, tzinfo=timezone.utc),
            clones=CloneCache(tmp_path / "clones"),
            model=SimpleNamespace(),
        )

    assert seen["base_sha"] == shas["integration" if base_ref == "auto/integration" else "main"]
    # History is still counted on the default branch.
    assert seen["history_base_sha"] == shas["main"]
