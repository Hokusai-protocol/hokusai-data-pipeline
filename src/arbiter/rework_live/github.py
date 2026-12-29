# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""GitHub reads for one PR: a port of the SDK's single-PR capture.

``resolve_pr`` reads identity and visibility only, never PR text, so a private
repository is refused before anything private is fetched, unless the client
was made for a consented private read (``allow_private``, HOK-3734). ``capture_evidence``
then reads the PR's text, reviews, edits, commits and timeline with the SDK's
GraphQL fields and its strict pagination (``capturePrEvidence`` in
``feature-capture.ts``).

Nothing here logs a response body: bodies hold PR text.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

from src.arbiter.rework_live.features import EvidenceCommit, PrEvidence

GRAPHQL_URL = "https://api.github.com/graphql"
TOKEN_VARIABLE = "REWORK_RISK_GITHUB_TOKEN"
REPO_PATTERN = re.compile(
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/(?P<name>[A-Za-z0-9_.-]{1,100})"
)
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")

_PAGE = "pageInfo{ hasNextPage endCursor }"
_REVIEWS = f"{_PAGE} nodes{{ id state submittedAt author{{ login }} }}"
_TIMELINE = f"""{_PAGE} nodes{{ __typename
  ... on LabeledEvent{{ createdAt label{{ name }} }}
  ... on UnlabeledEvent{{ createdAt label{{ name }} }}
  ... on RenamedTitleEvent{{ createdAt previousTitle currentTitle }}
  ... on ReviewDismissedEvent{{ createdAt previousReviewState review{{ id }} }} }}"""
_TIMELINE_TYPES = (
    "itemTypes:[LABELED_EVENT,UNLABELED_EVENT,RENAMED_TITLE_EVENT,REVIEW_DISMISSED_EVENT]"
)
_EDITS = f"{_PAGE} nodes{{ editedAt diff }}"
_COMMITS = f"{_PAGE} nodes{{ commit{{ oid message author{{ name email user{{ login }} }} }} }}"
_EVIDENCE_FIELDS = f"""number createdAt mergedAt title body lastEditedAt headRefName headRefOid
  reviews(first:100){{ {_REVIEWS} }}
  userContentEdits(first:100){{ {_EDITS} }}
  commits(first:100){{ {_COMMITS} }}"""
_TIMELINE_FIELDS = f"number timelineItems(first:100,{_TIMELINE_TYPES}){{ {_TIMELINE} }}"
_FOLLOW_UPS = {
    "reviews": ("", _REVIEWS),
    "userContentEdits": ("", _EDITS),
    "commits": ("", _COMMITS),
}
_TIMELINE_FOLLOW_UP = {"timelineItems": (f"{_TIMELINE_TYPES},", _TIMELINE)}
_RESOLVE_FIELDS = """isPrivate visibility diskUsage
  defaultBranchRef{ name target{ oid } }
  pullRequest(number:$number){
    number state isDraft createdAt headRefOid baseRefName
    author{ login __typename }
  }"""
# GitHub returns at most this many commits on a PR; past it the commit list is incomplete.
MAX_PR_COMMITS = 250


def _is_refused_edit(error: dict[str, Any]) -> bool:
    """GitHub hides a private repo's description edits from a GitHub App: each one is null.

    ``lastEditedAt`` stays readable, so ``body_at`` still knows whether today's body is the old one.
    """
    return error.get("type") == "FORBIDDEN" and "userContentEdits" in (error.get("path") or [])


class GitHubError(Exception):
    """A GitHub read failed. ``code`` is safe to return to the caller."""

    def __init__(self, code: str, *, retryable: bool, status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.status = status


@dataclass(frozen=True)
class ResolvedPr:
    """A PR pinned to one head, with nothing but identity and visibility."""

    repo: str
    pr_number: int
    head_sha: str
    state: str
    is_draft: bool
    created_at: str
    base_ref: str
    default_branch: str
    default_branch_sha: str
    author_login: str | None
    author_type: str | None
    disk_usage_kb: int | None
    is_private: bool = False


def parse_repo(repo: str) -> tuple[str, str]:
    """Split ``owner/name``, refusing anything else."""
    match = REPO_PATTERN.fullmatch(repo or "")
    if not match or match["name"] in {".", ".."} or match["name"].endswith(".git"):
        raise ValueError("repo must be a GitHub owner/name")
    return match["owner"], match["name"]


class GitHubClient:
    """Async GraphQL reads with a token from ``REWORK_RISK_GITHUB_TOKEN``.

    That shared token reads public repos only. ``with_token`` makes a client for an
    installation's token; only one made with ``allow_private`` reads a private repo.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        allow_private: bool = False,
    ) -> None:
        self._token = token if token is not None else os.getenv(TOKEN_VARIABLE, "")
        self._timeout = timeout
        self._transport = transport
        self.allow_private = allow_private

    def with_token(self, token: str, *, allow_private: bool = False) -> GitHubClient:
        """Return a client like this one that reads with ``token``."""
        return GitHubClient(
            token, timeout=self._timeout, transport=self._transport, allow_private=allow_private
        )

    @property
    def configured(self) -> bool:
        return bool(self._token)

    async def _graphql(  # noqa: C901 - one branch per GitHub failure shape
        self, query: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        if not self._token:
            raise GitHubError("github_unconfigured", retryable=False)
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "hokusai-rework-risk",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(
                    GRAPHQL_URL, json={"query": query, "variables": variables}, headers=headers
                )
        except httpx.TimeoutException as error:
            raise GitHubError("github_timeout", retryable=True) from error
        except httpx.HTTPError as error:
            raise GitHubError("github_unavailable", retryable=True) from error
        if response.status_code in (403, 429):
            raise GitHubError("github_rate_limited", retryable=True, status=response.status_code)
        if response.status_code >= 500:
            raise GitHubError("github_unavailable", retryable=True, status=response.status_code)
        if response.status_code != 200:
            raise GitHubError("github_error", retryable=False, status=response.status_code)
        try:
            payload = response.json()
        except json.JSONDecodeError as error:
            raise GitHubError("github_unavailable", retryable=True) from error
        errors = [e for e in payload.get("errors") or [] if not _is_refused_edit(e)]
        if any(e.get("type") == "NOT_FOUND" for e in errors):
            raise GitHubError("not_found", retryable=False)
        if any(e.get("type") == "RATE_LIMITED" for e in errors):
            raise GitHubError("github_rate_limited", retryable=True)
        if errors or not isinstance(payload.get("data"), dict):
            raise GitHubError("github_error", retryable=False)
        return payload["data"]

    async def _repository(self, repo: str, fields: str, extra: str = "", **variables: Any) -> dict:
        owner, name = parse_repo(repo)
        query = (
            f"query($owner:String!,$name:String!{extra}){{ "
            f"repository(owner:$owner,name:$name){{ {fields} }} }}"
        )
        data = await self._graphql(query, {"owner": owner, "name": name, **variables})
        repository = data.get("repository")
        if repository is None:
            raise GitHubError("not_found", retryable=False)
        return repository

    async def resolve_pr(self, repo: str, pr_number: int) -> ResolvedPr:
        """Identity, visibility and the current head. Reads no PR text."""
        found = await self._repository(repo, _RESOLVE_FIELDS, ",$number:Int!", number=pr_number)
        private = bool(found.get("isPrivate")) or found.get("visibility") != "PUBLIC"
        if private and not self.allow_private:
            raise GitHubError("private_repository", retryable=False)
        pr = found.get("pullRequest")
        branch = found.get("defaultBranchRef") or {}
        if not pr:
            raise GitHubError("not_found", retryable=False)
        head = pr.get("headRefOid") or ""
        tip = (branch.get("target") or {}).get("oid") or ""
        if not SHA_PATTERN.fullmatch(head) or not SHA_PATTERN.fullmatch(tip):
            raise GitHubError("github_error", retryable=False)
        author = pr.get("author") or {}
        return ResolvedPr(
            repo=repo,
            pr_number=pr_number,
            head_sha=head,
            state=pr["state"],
            is_draft=bool(pr.get("isDraft")),
            created_at=pr["createdAt"],
            base_ref=pr.get("baseRefName") or "",
            default_branch=branch.get("name") or "",
            default_branch_sha=tip,
            author_login=author.get("login"),
            author_type=author.get("__typename"),
            disk_usage_kb=found.get("diskUsage"),
            is_private=private,
        )

    async def _drain(
        self, repo: str, pr: dict[str, Any], follow_ups: dict[str, tuple[str, str]]
    ) -> None:
        """Fetch every further page, refusing gaps and broken cursors."""
        number = pr["number"]
        for key, (args, nodes) in follow_ups.items():
            first = pr.get(key)
            if not isinstance(first, dict):
                raise GitHubError("incomplete_evidence", retryable=True)
            page = first
            seen: set[str] = set()
            while True:
                info = page.get("pageInfo") or {}
                if (
                    not isinstance(info.get("hasNextPage"), bool)
                    or not isinstance(page.get("nodes"), list)
                    or (key != "userContentEdits" and any(node is None for node in page["nodes"]))
                ):
                    raise GitHubError("incomplete_evidence", retryable=True)
                if not info["hasNextPage"]:
                    break
                cursor = info.get("endCursor")
                if not cursor or cursor in seen:
                    raise GitHubError("incomplete_evidence", retryable=True)
                seen.add(cursor)
                found = await self._repository(
                    repo,
                    f"pr: pullRequest(number:{number}){{ {key}({args}first:100,"
                    f"after:{json.dumps(cursor)}){{ {nodes} }} }}",
                )
                following = (found.get("pr") or {}).get(key)
                if not isinstance(following, dict) or not isinstance(following.get("nodes"), list):
                    raise GitHubError("incomplete_evidence", retryable=True)
                first["nodes"] = [*first["nodes"], *following["nodes"]]
                page = following

    async def capture_evidence(self, resolved: ResolvedPr) -> PrEvidence:
        """Return the PR's evidence. Raise ``head_moved`` if the head changed since resolving."""
        number = resolved.pr_number
        pr = (
            await self._repository(
                resolved.repo, f"pr: pullRequest(number:{number}){{ {_EVIDENCE_FIELDS} }}"
            )
        ).get("pr")
        timeline = (
            await self._repository(
                resolved.repo, f"pr: pullRequest(number:{number}){{ {_TIMELINE_FIELDS} }}"
            )
        ).get("pr")
        if not pr or not timeline:
            raise GitHubError("not_found", retryable=False)
        if pr.get("headRefOid") != resolved.head_sha:
            raise GitHubError("head_moved", retryable=True)
        await self._drain(resolved.repo, pr, _FOLLOW_UPS)
        await self._drain(resolved.repo, timeline, _TIMELINE_FOLLOW_UP)
        if not isinstance(pr.get("title"), str) or not (
            pr.get("body") is None or isinstance(pr["body"], str)
        ):
            raise GitHubError("incomplete_evidence", retryable=True)
        events = timeline["timelineItems"]["nodes"]
        if any(
            e["__typename"] == "RenamedTitleEvent"
            and not (
                isinstance(e.get("previousTitle"), str) and isinstance(e.get("currentTitle"), str)
            )
            for e in events
        ):
            raise GitHubError("incomplete_evidence", retryable=True)
        commits = [node["commit"] for node in pr["commits"]["nodes"]]
        if len(commits) >= MAX_PR_COMMITS:
            raise GitHubError("too_many_commits", retryable=False)
        if commits and commits[-1]["oid"] != resolved.head_sha:
            raise GitHubError("head_moved", retryable=True)
        return PrEvidence(
            pr_number=number,
            created_at=pr["createdAt"],
            merged_at=pr.get("mergedAt"),
            title=pr["title"],
            body=pr.get("body"),
            head_ref=pr.get("headRefName"),
            reviews=[
                {
                    "id": r["id"],
                    "state": r["state"],
                    "submitted_at": r.get("submittedAt"),
                    "author": (r.get("author") or {}).get("login"),
                }
                for r in pr["reviews"]["nodes"]
            ],
            dismissals=[
                {
                    "at": e["createdAt"],
                    "previous_state": e.get("previousReviewState"),
                    "review_id": (e.get("review") or {}).get("id"),
                }
                for e in events
                if e["__typename"] == "ReviewDismissedEvent"
            ],
            label_events=[
                {
                    "at": e["createdAt"],
                    "action": "added" if e["__typename"] == "LabeledEvent" else "removed",
                    "label": (e.get("label") or {}).get("name"),
                }
                for e in events
                if e["__typename"] in ("LabeledEvent", "UnlabeledEvent")
            ],
            renames=[
                {"at": e["createdAt"], "from": e["previousTitle"], "to": e["currentTitle"]}
                for e in events
                if e["__typename"] == "RenamedTitleEvent"
            ],
            body_edits=[
                {"at": edit["editedAt"], "body": edit.get("diff")}
                for edit in pr["userContentEdits"]["nodes"]
                if edit is not None
            ],
            last_edited_at=pr.get("lastEditedAt"),
            commits=[
                EvidenceCommit(
                    oid=c["oid"],
                    message=c["message"],
                    author_name=(c.get("author") or {}).get("name"),
                    author_email=(c.get("author") or {}).get("email"),
                    author_login=((c.get("author") or {}).get("user") or {}).get("login"),
                )
                for c in commits
            ],
        )
