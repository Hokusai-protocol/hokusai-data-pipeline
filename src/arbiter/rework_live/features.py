# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""``rr-merge-features/1.0.0`` columns for one PR: a port of the SDK's feature code.

Ported from hokusai-sdk ``packages/scan/src/corpus/features.ts`` and
``feature-git.ts``, with ``isTestFile``, ``isFixSubject`` and
``fileComplexity``. Only the 28 columns the fitted model reads are produced;
content hashes and segments are left out.

Evidence is read as of ``as_of``. For a merged PR that is the merge time, as
in training. For an open PR it is the moment the head was resolved, and the
PR's diff is taken from the merge base to the head (see ``live.py``).

The SDK and this file must agree byte for byte on every row they both
produce. ``scripts/arbiter/rework_live_parity.py`` recomputes rows from a
corpus and compares them with the SDK's ``features.jsonl.gz``.
"""

from __future__ import annotations

import bisect
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import regex

from src.arbiter.rework_live.jsre import DOT, WS, js_length, to_fixed, trim
from src.arbiter.rework_live.markers import MarkerCommit, detect_agent_markers

A = regex.ASCII
AI = regex.ASCII | regex.IGNORECASE

MANIFEST_VERSION = "rr-merge-features/1.0.0"
MODEL_COLUMNS: tuple[str, ...] = (
    "feature.shape.files_touched",
    "feature.shape.lines_added",
    "feature.shape.lines_deleted",
    "feature.shape.loc_touched",
    "feature.shape.tests_changed",
    "feature.shape.diff_uncertain",
    "feature.shape.member_commits",
    "feature.shape.complexity_delta",
    "feature.history.file_commits_90d",
    "feature.history.file_authors_90d",
    "feature.history.file_fix_commits_90d",
    "feature.history.newest_file_age_days",
    "feature.history.new_files",
    "feature.author.repo_commits_prior",
    "feature.author.touched_file_commits_prior",
    "feature.author.is_bot",
    "feature.agent.marker_present",
    "feature.agent.tool_family",
    "feature.agent.marked_commit_share",
    "feature.process.review_count",
    "feature.process.approvals",
    "feature.process.changes_requested",
    "feature.process.distinct_reviewers",
    "feature.process.hours_open",
    "feature.process.hours_to_first_review",
    "feature.process.github_label_count",
    "feature.process.title_chars",
    "feature.process.body_chars",
)

DAY_MS = 86_400_000
WINDOW_MS = 90 * DAY_MS
MAX_COMPLEXITY_FILE_BYTES = 2 * 1024**2
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
DIFF_FLAGS = ("--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--full-index")

_TEST_FILE = regex.compile(
    r"(^|/)(__tests__|tests?)/|(\.|-)(test|spec)\.[cm]?[jt]sx?\Z|_test\.(go|py)\Z", AI
)
_FIX_TITLE = regex.compile(
    rf"^{WS}*(?:\[[^\]]*\]{WS}*)*(?:[\w.-]+(?:\([^)]*\))?!?:{WS}*)?(?:hot)?fix(?:e[sd])?\b"
    rf"|^{WS}*(?:\[[^\]]*\]{WS}*)*bug ?fix\b",
    AI,
)
_MERGE_SUBJECT = regex.compile(
    r"^Merge (?:branch|remote-tracking branch|pull request|tag|commit)\b"
    rf"|^Merge {DOT}+ into {DOT}+",
    A,
)
_COMPLEXITY_EXTENSIONS = frozenset(
    {
        ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".go", ".rs", ".java", ".rb",
        ".php", ".c", ".h", ".cpp", ".hpp", ".cs", ".swift", ".kt", ".sh", ".bash",
    }
)  # fmt: skip
_BRANCH_TOKENS = tuple(
    regex.compile(pattern, A)
    for pattern in (
        r"\bif\b",
        rf"\belse{WS}+if\b",
        r"\belif\b",
        r"\bfor\b",
        r"\bwhile\b",
        r"\bcase\b",
        r"\bwhen\b",
        r"\bcatch\b",
        r"\bexcept\b",
        r"\brescue\b",
        r"\?[^:]",
        r"&&",
        r"\|\|",
    )
)


def is_test_file(path: str) -> bool:
    """``isTestFile``: a path under a test directory or named like a test."""
    return bool(_TEST_FILE.search(path))


def is_fix_subject(subject: str) -> bool:
    """``isFixSubject``: a commit subject shaped like a fix."""
    return bool(_FIX_TITLE.search(subject))


# --------------------------------------------------------------------------- evidence


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def ms(at: str) -> int:
    """``Date.parse`` for the ISO timestamps GitHub returns, in whole milliseconds."""
    stamp = datetime.fromisoformat(at.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timestamp has no time zone")
    return (stamp - _EPOCH) // timedelta(milliseconds=1)


@dataclass(frozen=True)
class EvidenceCommit:
    """One of the PR's commits as GitHub reports it."""

    oid: str
    message: str
    author_name: str | None
    author_email: str | None
    author_login: str | None


@dataclass
class PrEvidence:
    """Everything captured for one PR. Holds raw text: never log or store it."""

    pr_number: int
    created_at: str
    merged_at: str | None
    title: str
    body: str | None
    head_ref: str | None
    reviews: list[dict[str, Any]] = field(default_factory=list)
    dismissals: list[dict[str, Any]] = field(default_factory=list)
    label_events: list[dict[str, Any]] = field(default_factory=list)
    renames: list[dict[str, Any]] = field(default_factory=list)
    body_edits: list[dict[str, Any]] = field(default_factory=list)
    commits: list[EvidenceCommit] = field(default_factory=list)
    # Known even when GitHub hides the edits themselves, as it does from an App on a private repo.
    last_edited_at: str | None = None

    @classmethod
    def from_capture(cls, value: Mapping[str, Any]) -> PrEvidence:  # noqa: ANN102
        """Read the SDK's captured evidence, with timeline events merged in."""
        return cls(
            pr_number=value["pr_number"],
            created_at=value["created_at"],
            merged_at=value.get("merged_at"),
            title=value["title"],
            body=value.get("body"),
            head_ref=value.get("head_ref"),
            reviews=list(value.get("reviews") or []),
            dismissals=list(value.get("dismissals") or []),
            label_events=list(value.get("label_events") or []),
            renames=list(value.get("renames") or []),
            body_edits=list(value.get("body_edits") or []),
            last_edited_at=value.get("last_edited_at"),
            commits=[
                EvidenceCommit(
                    oid=c["oid"],
                    message=c["message"],
                    author_name=c.get("author_name"),
                    author_email=c.get("author_email"),
                    author_login=c.get("author_login"),
                )
                for c in value.get("commits") or []
            ],
        )


def _by_time(events: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted(events, key=lambda event: ms(event["at"]))  # sorted() is stable


def title_at(evidence: PrEvidence, as_of: str) -> str:
    renames = _by_time(evidence.renames)
    if not renames:
        return evidence.title
    cutoff = ms(as_of)
    seen = [r for r in renames if ms(r["at"]) <= cutoff]
    return seen[-1]["to"] if seen else renames[0]["from"]


def body_at(evidence: PrEvidence, as_of: str) -> str | None:
    cutoff = ms(as_of)
    if not evidence.body_edits:
        if evidence.last_edited_at is not None and ms(evidence.last_edited_at) > cutoff:
            return None
        return evidence.body if evidence.body is not None else ""
    seen = [e for e in _by_time(evidence.body_edits) if ms(e["at"]) <= cutoff]
    return seen[-1]["body"] if seen else None


def labels_at(evidence: PrEvidence, as_of: str) -> list[str] | None:
    cutoff = ms(as_of)
    labels: set[str] = set()
    for event in _by_time(evidence.label_events):
        if ms(event["at"]) > cutoff:
            continue
        if event["label"] is None:
            return None
        if event["action"] == "added":
            labels.add(event["label"])
        else:
            labels.discard(event["label"])
    return sorted(labels)


def reviews_at(evidence: PrEvidence, as_of: str) -> list[dict[str, Any]]:
    cutoff = ms(as_of)
    dismissed_later = {
        e["review_id"]: e["previous_state"]
        for e in evidence.dismissals
        if ms(e["at"]) > cutoff and e.get("review_id")
    }
    return [
        {
            "state": dismissed_later.get(r["id"]) or r["state"],
            "submitted_at": r["submitted_at"],
            "author": r.get("author"),
        }
        for r in evidence.reviews
        if r.get("submitted_at") is not None and ms(r["submitted_at"]) <= cutoff
    ]


def _check_timestamps(evidence: PrEvidence) -> None:
    """Fail on an unreadable timestamp, as ``assertReadableEvidence`` does."""
    stamps = [evidence.created_at]
    stamps += [r["submitted_at"] for r in evidence.reviews if r.get("submitted_at")]
    for events in (
        evidence.dismissals,
        evidence.label_events,
        evidence.renames,
        evidence.body_edits,
    ):
        stamps += [e["at"] for e in events]
    for stamp in stamps:
        try:
            ms(stamp)
        except (TypeError, ValueError) as error:
            raise ValueError("pr evidence: unreadable timestamp") from error


def _hours(milliseconds: int) -> float:
    return to_fixed(milliseconds / 3_600_000, 4)


def process_columns(evidence: PrEvidence | None, as_of: str) -> dict[str, Any]:
    if evidence is None:
        return {}
    reviews = reviews_at(evidence, as_of)
    created = ms(evidence.created_at)
    opened = ms(as_of) - created
    first = min((ms(r["submitted_at"]) for r in reviews), default=None)
    labels = labels_at(evidence, as_of)
    title = title_at(evidence, as_of)
    body = body_at(evidence, as_of)
    return {
        "feature.process.review_count": len(reviews),
        "feature.process.approvals": sum(r["state"] == "APPROVED" for r in reviews),
        "feature.process.changes_requested": sum(
            r["state"] == "CHANGES_REQUESTED" for r in reviews
        ),
        "feature.process.distinct_reviewers": len({r["author"] for r in reviews if r["author"]}),
        "feature.process.hours_open": _hours(opened) if opened >= 0 else None,
        "feature.process.hours_to_first_review": (
            _hours(first - created) if first is not None and first >= created else None
        ),
        "feature.process.github_label_count": None if labels is None else len(labels),
        "feature.process.title_chars": js_length(title),
        "feature.process.body_chars": None if body is None else js_length(body),
    }


def marker_commits(evidence: PrEvidence | None) -> list[MarkerCommit] | None:
    """Return the PR's commits, less merges from its base, which say nothing about authorship."""
    if evidence is None:
        return None
    return [
        MarkerCommit(c.message, c.author_name or None, c.author_email or None)
        for c in evidence.commits
        if not _MERGE_SUBJECT.search(c.message)
    ]


def author_emails(author_login: str | None, evidence: PrEvidence | None) -> list[str] | None:
    """Emails on the PR author's own commits. None when the PR's commits are unknown."""
    if evidence is None:
        return None
    emails: list[str] = []
    for commit in evidence.commits:
        if (
            commit.author_login is not None
            and commit.author_login == author_login
            and commit.author_email
            and commit.author_email not in emails
        ):
            emails.append(commit.author_email)
    return emails or None


# --------------------------------------------------------------------------- git


def git(git_dir: Path, *args: str, stdin: bytes | None = None, lazy_fetch: bool = False) -> bytes:
    """Run git on ``git_dir``. A corpus clone holds every blob, so it never fetches."""
    command = ["git", *(() if lazy_fetch else ("--no-lazy-fetch",)), "-C", str(git_dir), *args]
    result = subprocess.run(  # noqa: S603 - fixed git argv, no shell
        command, input=stdin, capture_output=True, check=False
    )
    if result.returncode != 0:
        raise GitError(f"git {args[0]} failed")
    return result.stdout


class GitError(RuntimeError):
    """A git command failed. The message never holds repository content."""


def _records(output: Iterator[bytes], separator: bytes) -> Iterator[str]:
    carry = b""
    for chunk in output:
        data = carry + chunk
        parts = data.split(separator)
        carry = parts.pop()
        for part in parts:
            if part:
                yield part.decode("utf-8", "replace")
    if carry:
        yield carry.decode("utf-8", "replace")


def _stream(
    git_dir: Path, args: Sequence[str], separator: bytes, lazy_fetch: bool
) -> Iterator[str]:
    command = ["git", *(() if lazy_fetch else ("--no-lazy-fetch",)), "-C", str(git_dir), *args]
    with tempfile.TemporaryFile() as out:
        result = subprocess.run(  # noqa: S603 - fixed git argv, no shell
            command, stdout=out, stderr=subprocess.DEVNULL, check=False
        )
        if result.returncode != 0:
            raise GitError(f"git {args[0]} failed")
        out.seek(0)
        yield from _records(iter(lambda: out.read(32 * 1024**2), b""), separator)


class HistoryIndex:
    """The default branch's history, indexed once: ``HistoryIndex`` in ``feature-git.ts``.

    The leakage gate is position on the first-parent line, never commit dates.
    """

    def __init__(self) -> None:
        self.first_parent_position: dict[str, int] = {}
        self.landing_position: dict[str, int] = {}
        self.landing_times: list[int] = []
        self.landing_messages: dict[str, str] = {}
        self.tip: str | None = None
        self._commit_position: list[int] = []
        self._commit_author: list[int] = []
        self._commit_is_fix: list[bool] = []
        self._author_ids: dict[str, int] = {}
        self._author_commits: list[list[int]] = []
        self._files: dict[str, list[int]] = {}
        self._commit_ids: dict[str, int] = {}

    def add_landing_line(self, line: Sequence[tuple[str, int]]) -> None:
        latest = 0
        for position, (sha, epoch_seconds) in enumerate(line):
            self.first_parent_position[sha] = position
            latest = max(latest, epoch_seconds * 1000)
            self.landing_times.append(latest)

    def add_commit(self, sha: str, email: str, subject: str, paths: Sequence[str]) -> None:
        position = self.landing_position.get(sha)
        if position is None:
            return
        key = trim(email).lower()
        author = self._author_ids.get(key)
        if author is None:
            author = len(self._author_ids)
            self._author_ids[key] = author
            self._author_commits.append([])
        commit = len(self._commit_position)
        self._commit_ids[sha] = commit
        self._commit_position.append(position)
        self._commit_author.append(author)
        self._commit_is_fix.append(is_fix_subject(subject))
        self._author_commits[author].append(position)
        for path in paths:
            self._files.setdefault(path, []).append(commit)

    def seal(self) -> None:
        for commits in self._files.values():
            commits.sort(key=self._commit_position.__getitem__)
        for positions in self._author_commits:
            positions.sort()

    def base_position(self, base_sha: str) -> int | None:
        if base_sha == EMPTY_TREE_SHA:
            return -1
        direct = self.first_parent_position.get(base_sha)
        if direct is not None:
            return direct
        landed = self.landing_position.get(base_sha)
        return None if landed is None else landed - 1

    def _first_at_or_after(self, commits: Sequence[int], position: int) -> int:
        return bisect.bisect_left(commits, position, key=self._commit_position.__getitem__)

    def history_columns(
        self,
        *,
        base_position: int,
        as_of_ms: int,
        changed_files: Sequence[str],
        existing_files: Sequence[str],
        emails: Sequence[str] | None,
    ) -> dict[str, Any]:
        window_start = bisect.bisect_left(self.landing_times, as_of_ms - WINDOW_MS)
        recent: set[int] = set()
        for path in changed_files:
            commits = self._files.get(path)
            if not commits:
                continue
            start = self._first_at_or_after(commits, window_start)
            stop = self._first_at_or_after(commits, base_position + 1)
            recent.update(commits[start:stop])

        newest: int | None = None
        for path in existing_files:
            commits = self._files.get(path)
            if not commits or self._commit_position[commits[0]] > base_position:
                continue
            created = self.landing_times[self._commit_position[commits[0]]]
            newest = created if newest is None else max(newest, created)

        authors = [
            self._author_ids[trim(email).lower()]
            for email in emails or ()
            if trim(email).lower() in self._author_ids
        ]
        repo_commits = sum(
            bisect.bisect_left(self._author_commits[a], base_position + 1) for a in authors
        )
        touched: set[int] = set()
        if authors:
            wanted = set(authors)
            for path in changed_files:
                commits = self._files.get(path)
                if not commits:
                    continue
                stop = self._first_at_or_after(commits, base_position + 1)
                touched.update(c for c in commits[:stop] if self._commit_author[c] in wanted)

        return {
            "feature.history.file_commits_90d": len(recent),
            "feature.history.file_authors_90d": len({self._commit_author[c] for c in recent}),
            "feature.history.file_fix_commits_90d": sum(self._commit_is_fix[c] for c in recent),
            "feature.history.newest_file_age_days": (
                None if newest is None else to_fixed(max(0, as_of_ms - newest) / DAY_MS, 2)
            ),
            "feature.author.repo_commits_prior": None if emails is None else repo_commits,
            "feature.author.touched_file_commits_prior": None if emails is None else len(touched),
        }

    def commit_email(self, sha: str) -> str | None:
        commit = self._commit_ids.get(sha)
        if commit is None:
            return None
        author = self._commit_author[commit]
        return next((email for email, value in self._author_ids.items() if value == author), None)


def build_history_index(
    git_dir: Path, tip: str, messages_for: frozenset[str] = frozenset(), lazy_fetch: bool = False
) -> HistoryIndex:
    """Three passes over the default branch, as ``buildHistoryIndex`` does."""
    index = HistoryIndex()
    index.tip = tip
    line: list[tuple[str, int]] = []
    for record in _stream(
        git_dir,
        ["log", "--first-parent", "--reverse", "--format=%H%x1f%ct%x1f%B%x1e", tip],
        b"\x1e",
        lazy_fetch,
    ):
        sha, epoch, message = ([*record.removeprefix("\n").split("\x1f"), "", ""])[:3]
        line.append((sha, int(epoch or 0)))
        if sha in messages_for:
            index.landing_messages[sha] = trim(message)
    index.add_landing_line(line)

    parents: dict[str, list[str]] = {}
    for record in _stream(git_dir, ["rev-list", "--parents", tip], b"\n", lazy_fetch):
        sha, *rest = record.split(" ")
        parents[sha] = rest
    for position, (sha, _) in enumerate(line):
        stack = [sha]
        while stack:
            current = stack.pop()
            if current in index.landing_position:
                continue
            index.landing_position[current] = position
            stack.extend(parents.get(current, ()))
    parents.clear()

    for record in _stream(
        git_dir,
        [
            "log",
            "--no-merges",
            "--no-renames",
            "-z",
            "--name-only",
            "--format=%x1e%H%x1f%ae%x1f%s%x1f",
            tip,
        ],
        b"\x1e",
        lazy_fetch,
    ):
        sha, email, subject, files = ([*record.split("\x1f"), "", "", ""])[:4]
        paths = [path.removeprefix("\n") for path in files.split("\0")]
        index.add_commit(sha, email, subject, [path for path in paths if path])
    index.seal()
    return index


@dataclass(frozen=True)
class ChangedFile:
    """One path in ``git diff --raw --numstat``."""

    path: str
    status: str
    old_oid: str
    new_oid: str
    added: int
    deleted: int


def parse_raw_numstat(output: str) -> list[ChangedFile]:
    """Parse ``git diff --raw --numstat -z``. Binary files count as zero lines."""
    tokens = output.split("\0")
    files: dict[str, dict[str, Any]] = {}
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.startswith(":"):
            fields = token[1:].split(" ")
            i += 1
            path = tokens[i] if i < len(tokens) else ""
            files[path] = {
                "path": path,
                "status": (fields[4] if len(fields) > 4 else "")[:1],
                "old_oid": fields[2] if len(fields) > 2 else "",
                "new_oid": fields[3] if len(fields) > 3 else "",
                "added": 0,
                "deleted": 0,
            }
        elif token:
            parts = token.split("\t")
            found = files.get("\t".join(parts[2:]))
            if found is not None:
                found["added"] = _js_number(parts[0])
                found["deleted"] = _js_number(parts[1] if len(parts) > 1 else "0")
        i += 1
    return [ChangedFile(**f) for f in files.values()]


def _js_number(text: str) -> int:
    """``Number(text) || 0`` for numstat counts (``-`` for binary files)."""
    return int(text) if text.isdigit() else 0


def read_diff(
    git_dir: Path, base_sha: str, head_sha: str, lazy_fetch: bool = False
) -> list[ChangedFile]:
    raw = git(
        git_dir,
        "diff",
        *DIFF_FLAGS,
        "--abbrev=40",
        "--raw",
        "--numstat",
        "-z",
        base_sha,
        head_sha,
        lazy_fetch=lazy_fetch,
    )
    return parse_raw_numstat(raw.decode("utf-8", "replace"))


def extension(path: str) -> str:
    base = path[path.rfind("/") + 1 :]
    dot = base.rfind(".")
    return "" if dot <= 0 else base[dot:].lower()


def _strip_comments_and_strings(source: str, ext: str) -> str:  # noqa: C901 - a line-for-line port
    is_hash = ext in {".py", ".rb", ".sh", ".bash"}
    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        c = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if not is_hash and c == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                i += 1
            continue
        if is_hash and c == "#":
            while i < n and source[i] != "\n":
                i += 1
            continue
        if c == "/" and nxt == "*":
            i += 2
            while i < n and not (source[i] == "*" and i + 1 < n and source[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if c in "\"'`":
            if ext == ".py" and source[i + 1 : i + 2] == c and source[i + 2 : i + 3] == c:
                i += 3
                while i < n and not (source[i : i + 3] == c * 3):
                    i += 1
                i += 3
                continue
            i += 1
            while i < n and source[i] != c:
                i += 2 if source[i] == "\\" else 1
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def file_complexity(source: str, ext: str) -> int | None:
    """``wavemill-cyclomatic/v1``: one plus the branch tokens left after stripping."""
    if ext not in _COMPLEXITY_EXTENSIONS:
        return None
    stripped = _strip_comments_and_strings(source, ext)
    return 1 + sum(len(pattern.findall(stripped)) for pattern in _BRANCH_TOKENS)


_ZERO_OID = regex.compile(r"^0+\Z", A)
_MISSING = object()


def complexity_delta(
    git_dir: Path, files: Sequence[ChangedFile], lazy_fetch: bool = False
) -> int | None:
    measured = [f for f in files if extension(f.path) in _COMPLEXITY_EXTENSIONS]
    if not measured:
        return None
    oids = list(
        dict.fromkeys(
            oid for f in measured for oid in (f.old_oid, f.new_oid) if not _ZERO_OID.search(oid)
        )
    )
    if not oids:
        return None
    try:
        output = git(
            git_dir, "cat-file", "--batch", stdin=("\n".join(oids) + "\n").encode(),
            lazy_fetch=lazy_fetch,
        )  # fmt: skip
    except GitError:
        return None
    blobs: dict[str, bytes | str] = {}
    offset = 0
    while offset < len(output):
        newline = output.find(b"\n", offset)
        if newline == -1:
            return None
        header = output[offset:newline].decode("utf-8", "replace").split(" ")
        oid, kind, size = ([*header, "", "", ""])[:3]
        if kind == "missing" or kind not in ("blob", "commit"):
            return None
        length = int(size)
        body = output[newline + 1 : newline + 1 + length]
        blobs[oid] = "oversized" if length > MAX_COMPLEXITY_FILE_BYTES else body
        offset = newline + 1 + length + 1

    delta = 0
    found = False
    for f in measured:
        ext = extension(f.path)
        old = None if _ZERO_OID.search(f.old_oid) else blobs.get(f.old_oid, _MISSING)
        new = None if _ZERO_OID.search(f.new_oid) else blobs.get(f.new_oid, _MISSING)
        if old == "oversized" or new == "oversized":
            continue
        if old is _MISSING or new is _MISSING:
            return None
        delta += _complexity_of(new, ext) - _complexity_of(old, ext)
        found = True
    return delta if found else None


def _complexity_of(blob: Any, ext: str) -> int:
    # A JavaScript Buffer is truthy even when empty: only an absent side counts as zero.
    if blob is None:
        return 0
    return file_complexity(blob.decode("utf-8", "replace"), ext) or 0


def git_columns(
    *,
    index: HistoryIndex,
    git_dir: Path,
    base_sha: str,
    head_sha: str,
    as_of: str,
    emails: Sequence[str] | None,
    history_base_sha: str | None = None,
    email_fallback_sha: str | None = None,
    lazy_fetch: bool = False,
) -> dict[str, Any]:
    """Shape, history and author columns: ``gitColumns`` in ``feature-git.ts``.

    ``history_base_sha`` places the PR on the first-parent line when it differs
    from the diff base: for an open PR the diff starts at the merge base while
    the history counts everything on the branch at ``as_of``.
    """
    try:
        files = read_diff(git_dir, base_sha, head_sha, lazy_fetch)
    except GitError:
        return {}
    shape = {
        "feature.shape.files_touched": len(files),
        "feature.shape.lines_added": sum(f.added for f in files),
        "feature.shape.lines_deleted": sum(f.deleted for f in files),
        "feature.shape.loc_touched": sum(f.added + f.deleted for f in files),
        "feature.shape.tests_changed": any(is_test_file(f.path) for f in files),
        "feature.shape.complexity_delta": complexity_delta(git_dir, files, lazy_fetch),
        "feature.history.new_files": sum(f.status == "A" for f in files),
    }
    position = index.base_position(history_base_sha or base_sha)
    if position is None:
        return shape
    if emails is None and email_fallback_sha is not None:
        fallback = index.commit_email(email_fallback_sha)
        emails = [fallback] if fallback else None
    return {
        **shape,
        **index.history_columns(
            base_position=position,
            as_of_ms=ms(as_of),
            changed_files=[f.path for f in files],
            existing_files=[f.path for f in files if f.status != "A"],
            emails=emails,
        ),
    }


# --------------------------------------------------------------------------- rows


@dataclass(frozen=True)
class PrIdentity:
    """What enumeration knows about a PR, independent of its evidence."""

    pr_number: int
    author_login: str | None
    author_type: str | None
    member_commits: int | None
    batched: bool | None


def extract_features(
    *,
    identity: PrIdentity,
    evidence: PrEvidence | None,
    as_of: str,
    git: Mapping[str, Any],
    landing_message: str | None = None,
) -> dict[str, Any]:
    """Return the model's columns for one PR: ``extractPrFeatures`` less hashes and segments."""
    if evidence is not None:
        _check_timestamps(evidence)
        if evidence.pr_number != identity.pr_number:
            raise ValueError("evidence is for another PR")
    body = body_at(evidence, as_of) if evidence is not None else None
    markers = detect_agent_markers(
        author_login=identity.author_login,
        author_type=identity.author_type,
        head_ref=evidence.head_ref if evidence is not None else None,
        commits=marker_commits(evidence),
        body=body,
        body_unavailable=body is None,
        landing_message=landing_message,
    )
    features: dict[str, Any] = dict.fromkeys(MODEL_COLUMNS)
    features.update(
        {
            "feature.shape.member_commits": identity.member_commits,
            "feature.shape.diff_uncertain": identity.batched,
            "feature.author.is_bot": (
                None if identity.author_type is None else identity.author_type == "Bot"
            ),
        }
    )
    features.update({k: v for k, v in git.items() if k in features})
    features.update(process_columns(evidence, as_of))
    features.update(
        {
            "feature.agent.marker_present": markers.present,
            "feature.agent.tool_family": markers.family,
            "feature.agent.marked_commit_share": markers.marked_commit_share,
        }
    )
    return features


__all__ = [
    "MANIFEST_VERSION",
    "MODEL_COLUMNS",
    "ChangedFile",
    "EvidenceCommit",
    "GitError",
    "HistoryIndex",
    "PrEvidence",
    "PrIdentity",
    "author_emails",
    "build_history_index",
    "extract_features",
    "file_complexity",
    "git_columns",
    "is_fix_subject",
    "is_test_file",
    "ms",
    "parse_raw_numstat",
]
