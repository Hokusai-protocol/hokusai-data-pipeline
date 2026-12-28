"""Label merged PRs with ``cr-0.2.0``: a later change reverted or explicitly repaired it.

A port of the two rules that definition admits, P1 (revert) and P2 (repair
reference), from hokusai-sdk ``packages/scan/src/corpus/corrective.ts``. The SDK
labels whole public repos from a corpus on disk. This labels single PRs that
contributing repos let us learn from (HOK-3646), from a short read of the repo.

``tests/unit/test_rework_outcome.py`` runs the SDK's own cases, and
``scripts/arbiter/rework_outcome_parity.py`` compares both on random histories.
Change them together: a different rule here would train on a different target.

Pure: nothing is read or logged here. Text goes in, one boolean comes out.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

import regex

from src.arbiter.rework_live.jsre import WS

DEFINITION = "cr-0.2.0"
HORIZON_DAYS = 30
# How far back to read merged PRs, so that text naming an older one resolves to it.
LOOKBACK_DAYS = 60
MAX_ORIGINALS_PER_ISSUE = 3

A = regex.ASCII
AI = regex.ASCII | regex.IGNORECASE
AIM = AI | regex.MULTILINE

_TAG = rf"(?:\[[^\]]*\]{WS}*)"
_REVERT_TITLE = regex.compile(rf'^{WS}*{_TAG}?revert\b|\brevert(?:ed|s)?{WS}+"', AI)
_REVERTS_COMMIT = regex.compile(rf"^{WS}*this reverts commit ([0-9a-f]{{7,40}})", AIM)
_REVERTS_REFERENCE = regex.compile(rf"^{WS}*reverts [\w.-]+/[\w.-]+#\d+", AIM)
_REVERT_OF_REVERT = regex.compile(
    rf'^{WS}*{_TAG}?(?:revert{WS}+"revert\b|re-?land\b|reapply\b|re-?apply\b)', AI
)
_FIX_TITLE = regex.compile(
    rf"^{WS}*{_TAG}*(?:[\w.-]+(?:\([^)]*\))?!?:{WS}*)?(?:hot)?fix(?:e[sd])?\b"
    rf"|^{WS}*{_TAG}*bug ?fix\b",
    AI,
)
_FIX_LABEL = regex.compile(
    r"\b(?:bug|regression|hotfix)\b|^fix\Z|^type: ?fix\Z|^kind/(?:bug|regression)\Z", AI
)
_REGRESSION_CONTEXT = regex.compile(
    rf"\b(?:(?:regress(?:ion|ed)?|broke(?:n)?|breakage|bug|crash\w*|fail\w*){WS}+"
    r"(?:in|from|by|after|since|introduced|caused)|caused by|introduced (?:in|by))\b"
    r"[^.\n]{0,25}\Z",
    AI,
)
_BACKPORT = regex.compile(
    rf"^{WS}*{_TAG}*\[?(?:backport|cherry[- ]?pick)\b"
    r"|\(cherry picked from commit [0-9a-f]{7,40}\)",
    AIM,
)
_REVERT_REASON = regex.compile(r"\bdue to\b([^\n]*)", AI)
_NON_DEFECT_REASON = regex.compile(
    r"merge conflict|conflicts? with|(?:to|in order to)(?: be able to)? (?:cleanly )?revert"
    r"|dependen(?:cy|t) (?:of|on)|depends on|land ?race"
    r"|stack (?:is )?in a (?:weird|bad|broken) state"
    r"|wait(?:ing)? for .{0,40}(?:confirm|approv|review)|before merging"
    r"|needs? to (?:be )?land(?:ed)? internally|ghfirst|diff train",
    AI,
)
_DEPENDENCY_BOT = regex.compile(
    r"^(?:dependabot(?:-preview)?|renovate(?:-bot)?|greenkeeper|pyup-bot|snyk-bot|depfu)"
    r"(?:\[bot\])?\Z",
    AI,
)
_QUOTED_REVERT = regex.compile(rf'^{WS}*{_TAG}?revert{WS}+"(.*)"', AI)
_SHA_TOKEN = regex.compile(r"\b([0-9a-f]{7,40})\b", A)

# What ``git log --grep`` reads as a revert, as in ``readRevertCommits``.
REVERT_GREPS = (r"^revert\b", "^this reverts commit", "^reverted https://")


@dataclass(frozen=True)
class MergedPr:
    """A merged PR: one that may be repaired, or may be the repair."""

    number: int
    merged_epoch: int
    merge_sha: str
    head_sha: str | None
    title: str
    body: str = ""
    labels: tuple[str, ...] = ()
    closing_issues: tuple[int, ...] = ()
    author_login: str | None = None


@dataclass(frozen=True)
class RevertCommit:
    """A revert-shaped commit on the default branch's first-parent history."""

    sha: str
    epoch: int
    subject: str
    body: str


@dataclass(frozen=True)
class IssueText:
    """What an issue said and when: its body first, then its comments."""

    posts: tuple[tuple[int, str], ...]


@dataclass
class _Event:
    number: int | None
    epoch: int
    title: str
    body: str
    labels: tuple[str, ...] = ()
    closing_issues: tuple[int, ...] = ()
    author_login: str | None = None

    @property
    def text(self) -> str:  # noqa: ANN101
        return f"{self.title}\n{self.body}"


@dataclass
class _Index:
    """PRs that text can name, by number and by commit."""

    prs: Sequence[MergedPr]
    by_number: dict[int, MergedPr] = field(init=False)

    def __post_init__(self) -> None:  # noqa: ANN101
        self.by_number = {pr.number: pr for pr in self.prs}
        self._by_prefix: dict[str, list[tuple[str, MergedPr]]] = {}
        for pr in self.prs:
            for sha in {pr.merge_sha, pr.head_sha} - {None, ""}:
                self._by_prefix.setdefault(sha[:7], []).append((sha, pr))

    def by_sha(self, token: str) -> MergedPr | None:  # noqa: ANN101
        hits = {
            pr.number: pr for sha, pr in self._by_prefix.get(token[:7], []) if sha.startswith(token)
        }
        return next(iter(hits.values())) if len(hits) == 1 else None


def is_dependency_bot(login: str | None) -> bool:
    """Tell whether an account only updates dependencies."""
    return bool(login and _DEPENDENCY_BOT.search(login))


def is_fix_shaped(title: str, labels: Iterable[str]) -> bool:
    """Tell whether a change calls itself a fix. Only then do the issues it closes count."""
    return bool(_FIX_TITLE.search(title)) or any(_FIX_LABEL.search(name) for name in labels)


def issues_to_read(prs: Iterable[MergedPr]) -> set[int]:
    """Return the closed issues whose text can decide a label."""
    return {n for pr in prs if is_fix_shaped(pr.title, pr.labels) for n in pr.closing_issues}


def cited_numbers(text: str, repo: str) -> list[tuple[int, int]]:
    """Return (number, position) for each PR or issue of this repo that the text names."""
    name = regex.escape(repo)
    pattern = regex.compile(
        rf"https://github\.com/{name}/(?:pull|issues)/(\d+)|\b{name}#(\d+)\b"
        r"|(?:^|[^\w/.#-])#(\d+)\b",
        AI,
    )
    return [(int(m[1] or m[2] or m[3]), m.start()) for m in pattern.finditer(text)]


def _sha_tokens(text: str) -> list[tuple[str, int]]:
    return [
        (m[1], m.start()) for m in _SHA_TOKEN.finditer(text) if any(c in "abcdef" for c in m[1])
    ]


def _events(prs: Sequence[MergedPr], commits: Iterable[RevertCommit]) -> list[_Event]:
    """One event per PR, plus one per revert commit that landed no known PR."""
    events, by_sha = [], {}
    for pr in prs:
        event = _Event(
            pr.number,
            pr.merged_epoch,
            pr.title,
            pr.body,
            pr.labels,
            pr.closing_issues,
            pr.author_login,
        )
        events.append(event)
        by_sha[pr.merge_sha] = event
    for commit in commits:
        landed = by_sha.get(commit.sha)
        if landed is not None:
            landed.body = f"{landed.body}\n{commit.subject}\n{commit.body}"
        else:
            events.append(_Event(None, commit.epoch, commit.subject, commit.body))
    return events


def _is_revert(event: _Event) -> bool:
    return bool(
        _REVERT_TITLE.search(event.title)
        or _REVERTS_COMMIT.search(event.body)
        or _REVERTS_REFERENCE.search(event.body)
    )


def _excluded(event: _Event) -> bool:
    return is_dependency_bot(event.author_login) or bool(_BACKPORT.search(event.text))


def _revert_excluded(event: _Event) -> bool:
    if _REVERT_OF_REVERT.search(event.title):
        return True
    reason = _REVERT_REASON.search(event.body)
    return bool(reason and reason[1] and _NON_DEFECT_REASON.search(reason[1]))


def _reverted(event: _Event, repo: str, index: _Index) -> set[int]:
    """Return the PRs a revert names, trying looser wording only when stricter finds none."""
    text, out = event.text, set()
    for match in _REVERTS_COMMIT.finditer(text):
        if (hit := index.by_sha(match[1])) is not None:
            out.add(hit.number)
    name = regex.escape(repo)
    reference = regex.compile(
        rf"^{WS}*reverts? {name}#(\d+)|^{WS}*reverted https://github\.com/{name}/pull/(\d+)", AIM
    )
    for match in reference.finditer(text):
        if (number := int(match[1] or match[2])) in index.by_number:
            out.add(number)
    if not out:
        for token, _ in _sha_tokens(text):
            if (hit := index.by_sha(token)) is not None:
                out.add(hit.number)
    if not out and (quoted := _QUOTED_REVERT.search(event.title)):
        out = {n for n, _ in cited_numbers(quoted[1], repo) if n in index.by_number}
    return out


def _reported_by(issue: IssueText, repo: str, index: _Index) -> set[int]:
    """Return PRs the issue first named after they merged. An earlier mention is planning."""
    first: dict[int, int] = {}
    for epoch, text in issue.posts:
        for number, _ in cited_numbers(text, repo):
            if number in index.by_number:
                first[number] = min(epoch, first.get(number, epoch))
    return {n for n, epoch in first.items() if epoch > index.by_number[n].merged_epoch}


def _repaired(
    event: _Event, repo: str, index: _Index, reported: Mapping[int, set[int]]
) -> set[int]:
    """Return the PRs a change says it repairs."""
    text = event.text

    def blamed(at: int) -> bool:
        return bool(_REGRESSION_CONTEXT.search(text[max(0, at - 60) : at]))

    out = {n for n, at in cited_numbers(text, repo) if n in index.by_number and blamed(at)}
    for token, at in _sha_tokens(text):
        if (hit := index.by_sha(token)) is not None and blamed(at):
            out.add(hit.number)
    if is_fix_shaped(event.title, event.labels):
        for issue in event.closing_issues:
            named = reported.get(issue, set())
            if len(named) <= MAX_ORIGINALS_PER_ISSUE:
                out |= named
    return out


def corrected_prs(
    repo: str,
    prs: Sequence[MergedPr],
    commits: Iterable[RevertCommit],
    issues: Mapping[int, IssueText],
    *,
    horizon_days: int = HORIZON_DAYS,
) -> set[int]:
    """Return the PRs that were reverted or explicitly repaired within the horizon.

    ``prs`` must hold every PR merged into the default branch from the first PR
    in question until its horizon ends, and ``issues`` every one that
    ``issues_to_read`` names. A PR whose horizon has not ended has no label yet;
    the caller must not read its absence here as one.
    """
    index = _Index(prs)
    reported = {number: _reported_by(issue, repo, index) for number, issue in issues.items()}
    out: set[int] = set()
    for event in _events(prs, commits):
        if _excluded(event):
            continue
        if _is_revert(event):
            if _revert_excluded(event):
                continue
            named = {
                n
                for n in _reverted(event, repo, index)
                if not _REVERT_TITLE.search(index.by_number[n].title)
            }
        else:
            named = _repaired(event, repo, index, reported)
        for number in named - {event.number}:
            lag = event.epoch - index.by_number[number].merged_epoch
            if 1 <= lag <= horizon_days * 86_400:
                out.add(number)
    return out
