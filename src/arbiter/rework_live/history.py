"""What happened in a repo after a PR merged, read once its 30 days are over (HOK-3646).

Three reads: how each PR ended, every PR merged into the default branch since,
and the issues that fixes closed. All text stays in memory. Nothing here logs.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.arbiter.rework_live.clones import CloneError, _run
from src.arbiter.rework_live.github import SHA_PATTERN, GitHubClient, GitHubError
from src.arbiter.rework_outcome import REVERT_GREPS, IssueText, MergedPr, RevertCommit

MAX_PAGES = 100
_PAGE = "pageInfo{ hasNextPage endCursor }"
_END_FIELDS = """defaultBranchRef{ name }
  pullRequest(number:$number){ state mergedAt headRefOid baseRefName author{ login __typename } }"""
_MERGED = f"""pullRequests(states:MERGED,baseRefName:$base,first:50,after:$after,
    orderBy:{{field:UPDATED_AT,direction:DESC}}){{ {_PAGE} nodes{{
    number updatedAt mergedAt title body headRefOid mergeCommit{{ oid }}
    author{{ login }} labels(first:30){{ nodes{{ name }} }}
    closingIssuesReferences(first:10){{ nodes{{ number repository{{ nameWithOwner }} }} }} }} }}"""
_ISSUE = f"""issue(number:$number){{ createdAt body
    comments(first:100,after:$after){{ {_PAGE} nodes{{ createdAt body }} }} }}"""


@dataclass(frozen=True)
class PrEnd:
    """How a PR ended. No text."""

    state: str
    merged_at: str | None
    head_sha: str
    on_default_branch: bool
    default_branch: str
    author_login: str | None
    is_bot: bool


def epoch(stamp: str) -> int:
    """Return a GitHub timestamp in whole seconds."""
    return int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp())


def _nodes(connection: Any) -> list[dict[str, Any]]:  # noqa: ANN401 - parsed JSON
    """Return a connection's nodes, refusing a gap: a missing fix would read as "no fix"."""
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    if not isinstance(nodes, list) or any(node is None for node in nodes):
        raise GitHubError("incomplete_evidence", retryable=True)
    return nodes


def _next(connection: dict[str, Any], cursor: str | None) -> str | None:
    page = connection.get("pageInfo") or {}
    if not page.get("hasNextPage"):
        return None
    following = page.get("endCursor")
    if not following or following == cursor:
        raise GitHubError("incomplete_evidence", retryable=True)
    return following


async def pr_end(client: GitHubClient, repo: str, number: int) -> PrEnd:
    """Return how a PR ended."""
    found = await client._repository(repo, _END_FIELDS, ",$number:Int!", number=number)
    pr, branch = found.get("pullRequest"), (found.get("defaultBranchRef") or {}).get("name")
    if not pr or not branch:
        raise GitHubError("not_found", retryable=False)
    author = pr.get("author") or {}
    login = author.get("login")
    return PrEnd(
        state=pr["state"],
        merged_at=pr.get("mergedAt"),
        head_sha=pr.get("headRefOid") or "",
        on_default_branch=pr.get("baseRefName") == branch,
        default_branch=branch,
        author_login=login,
        is_bot=author.get("__typename") == "Bot" or str(login or "").endswith("[bot]"),
    )


async def merged_since(
    client: GitHubClient, repo: str, branch: str, since: datetime
) -> list[MergedPr]:
    """Return every PR merged into ``branch`` since then.

    PRs come newest update first, and a PR is never updated before it merges, so
    reading stops at the first one last updated before ``since``.
    """
    out: dict[int, MergedPr] = {}
    after: str | None = None
    floor = since.timestamp()
    for _ in range(MAX_PAGES):
        found = await client._repository(
            repo, _MERGED, ",$base:String!,$after:String", base=branch, after=after
        )
        connection = found.get("pullRequests") or {}
        nodes = _nodes(connection)
        for pr in nodes:
            if epoch(pr["mergedAt"]) < floor:
                continue
            merge_sha = (pr.get("mergeCommit") or {}).get("oid") or ""
            out[pr["number"]] = MergedPr(
                number=pr["number"],
                merged_epoch=epoch(pr["mergedAt"]),
                merge_sha=merge_sha,
                head_sha=pr.get("headRefOid"),
                title=pr["title"],
                body=pr.get("body") or "",
                labels=tuple(n["name"] for n in _nodes(pr["labels"])),
                closing_issues=tuple(
                    n["number"]
                    for n in _nodes(pr["closingIssuesReferences"])
                    if n["repository"]["nameWithOwner"].casefold() == repo.casefold()
                ),
                author_login=(pr.get("author") or {}).get("login"),
            )
        after = _next(connection, after)
        if after is None or (nodes and epoch(nodes[-1]["updatedAt"]) < floor):
            return list(out.values())
    raise GitHubError("too_many_pull_requests", retryable=False)


async def read_issues(
    client: GitHubClient, repo: str, numbers: Iterable[int]
) -> dict[int, IssueText]:
    """Return what each issue said. Needs the App's Issues read permission."""
    out = {}
    for number in sorted(numbers):
        posts: list[tuple[int, str]] = []
        after: str | None = None
        for _ in range(MAX_PAGES):
            found = await client._repository(
                repo, _ISSUE, ",$number:Int!,$after:String", number=number, after=after
            )
            issue = found.get("issue")
            if not issue:
                raise GitHubError("incomplete_evidence", retryable=True)
            if not posts:
                posts.append((epoch(issue["createdAt"]), issue.get("body") or ""))
            comments = issue["comments"]
            posts += [(epoch(c["createdAt"]), c.get("body") or "") for c in _nodes(comments)]
            after = _next(comments, after)
            if after is None:
                break
        else:
            raise GitHubError("incomplete_evidence", retryable=False)
        out[number] = IssueText(tuple(posts))
    return out


def revert_commits(git_dir: Path, branch: str, since: datetime) -> list[RevertCommit]:
    """Return revert-shaped commits on the branch's first-parent history."""
    output = _run(
        [
            "-C",
            str(git_dir),
            "log",
            "--first-parent",
            "--reverse",
            "-i",
            "-E",
            *(f"--grep={pattern}" for pattern in REVERT_GREPS),
            f"--since={since.astimezone(timezone.utc).isoformat()}",
            "--pretty=format:%H%x1f%ct%x1f%s%x1f%b%x1e",
            f"refs/heads/{branch}",
        ],
        60,
    ).decode("utf-8", errors="replace")
    out = []
    for entry in output.split("\x1e"):
        parts = entry.lstrip("\n").split("\x1f")
        if len(parts) != 4:
            if entry.strip():
                raise CloneError("clone_failed", retryable=True)
            continue
        sha, stamp, subject, body = parts
        if not SHA_PATTERN.fullmatch(sha):
            raise CloneError("clone_failed", retryable=True)
        if int(stamp) >= since.timestamp():
            out.append(RevertCommit(sha, int(stamp), subject, body))
    return out
