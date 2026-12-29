# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""Learn from the PRs of repos that agreed to it, in exchange for free scores (HOK-3646).

The life of a contributed PR:

1. A free score under a training grant records the PR's number and commits. No text.
2. Thirty days after the merge, the repo is read once. The outcome is worked out
   (``rework_outcome``), secrets are removed (``secret_scrub``), and the text the
   model reads is stored with its label in the training bucket.
3. ``export`` hands stored PRs to one training run and records that it used them.

Withdrawing a grant deletes every PR that no run has used, at once. A PR that a
run has used stays and can be used again; the consent text says so.

Storing, exporting and withdrawing all lock the grant's row first, so a PR cannot
be stored or handed to a run after its grant is withdrawn. ``REWORK_TRAINING_ENABLED``
turns collection and export on. Withdrawal and deletion work with it off.

Logs hold ids, counts and reasons: never a repo's name or any PR text.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.api.models.rework_risk_score import (
    ReworkTrainingContribution as Contribution,
)
from src.api.models.rework_risk_score import (
    ReworkTrainingGrant as Grant,
)
from src.api.models.rework_risk_score import (
    ReworkTrainingUse as Use,
)
from src.arbiter import jev_state as js
from src.arbiter import rework_outcome as outcome
from src.arbiter.rework_live import features as rf
from src.arbiter.rework_live import history
from src.arbiter.rework_live.clones import CloneError, PrivateCloneCache
from src.arbiter.rework_live.github import GitHubClient, GitHubError
from src.arbiter.rework_live.github_app import GitHubAppTokens
from src.arbiter.secret_scrub import VERSION as SCRUB_VERSION
from src.arbiter.secret_scrub import is_secret_file, scrub, scrub_value

logger = logging.getLogger(__name__)

# What the admin agreed to. It must equal TRAINING_TERMS_VERSION in the website's
# packages/web/src/lib/rework-check/training-terms.ts. An older grant stays in force
# on the terms it was given; only new ones must name the current version.
CURRENT_TERMS_VERSION = "2026-12-28.2"
ENABLED_VARIABLE = "REWORK_TRAINING_ENABLED"
BUCKET_VARIABLE = "REWORK_TRAINING_BUCKET"
OBJECT_SCHEMA = "rework-contribution/v1"
# Repos the model is tested on, as a JSON list of ``repo_digest``. They never enter training.
HELD_OUT_KEY = "held-out.json"

# Training keeps every positive and this share of the rest, weighted to stand for all of
# them (``rework_risk_v2_arm.NEGATIVE_FRACTION``). The others are never stored.
NEGATIVE_FRACTION = 0.025

HORIZON = timedelta(days=outcome.HORIZON_DAYS)
SETTLE = timedelta(hours=1)
STILL_OPEN_RECHECK = timedelta(days=7)
GIVE_UP_AFTER = timedelta(days=180)  # still open, or never readable
RETRY = timedelta(days=1)
CLAIM = timedelta(hours=6)
MAX_ATTEMPTS = 14
BATCH = 200
LOOP_SECONDS = 3600.0
FIRST_DELAY_SECONDS = 300.0


def enabled() -> bool:
    """Tell whether PRs may be collected and exported. Off unless set."""
    return os.getenv(ENABLED_VARIABLE, "false").lower() == "true"


def repo_digest(repo: str) -> str:
    """Name a repo without writing its name (as ``rework_model.repo_digest``)."""
    return hashlib.sha256(repo.casefold().encode()).hexdigest()


def sampled(contribution_id: UUID) -> bool:
    """Tell whether a PR with no repair is kept. Decided by its random id alone."""
    draw = int(hashlib.sha256(f"negative\x00{contribution_id}".encode()).hexdigest()[:13], 16)
    return draw / 16**13 < NEGATIVE_FRACTION


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)  # SQLite drops it


class TrainingError(Exception):
    """A request the caller can act on. ``code`` is safe to return."""

    def __init__(self, status: int, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


class Store(Protocol):
    """Where contributed text is kept."""

    def put(self, key: str, body: bytes) -> None: ...

    def get(self, key: str) -> bytes | None: ...

    def delete(self, key: str) -> None: ...


class S3Store:
    """The training bucket. It keeps no versions, so a delete is final."""

    def __init__(self, bucket: str, client: Any = None) -> None:  # noqa: ANN401
        if client is None:
            import boto3

            client = boto3.client("s3")
        self._bucket, self._client = bucket, client

    @classmethod
    def from_env(cls) -> S3Store | None:
        bucket = os.getenv(BUCKET_VARIABLE, "").strip()
        return cls(bucket) if bucket else None

    def put(self, key: str, body: bytes) -> None:
        self._client.put_object(
            Bucket=self._bucket, Key=key, Body=body, ContentType="application/json"
        )

    def get(self, key: str) -> bytes | None:
        try:
            return self._client.get_object(Bucket=self._bucket, Key=key)["Body"].read()
        except self._client.exceptions.NoSuchKey:
            return None

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=key)


def object_key(contribution_id: UUID) -> str:
    """Return where a PR's text is stored. The key names no repo."""
    return f"contributions/{contribution_id}.json"


def export_key(run_id: str) -> str:
    """Return where one run's PRs are written."""
    return f"exports/{run_id}.jsonl"


@dataclass(frozen=True)
class _Due:
    """One waiting PR, detached from its session."""

    id: UUID  # noqa: A003
    grant_id: UUID
    pr_number: int
    head_sha: str
    base_sha: str
    created_at: datetime


@dataclass
class _Ready:
    """A merged PR whose 30 days are over."""

    due: _Due
    end: history.PrEnd
    merged_at: datetime


@dataclass
class HarvestCounts:
    """What one pass did. Counts only."""

    stored: int = 0
    dropped: int = 0
    waiting: int = 0
    failed: int = 0
    reasons: dict[str, int] = field(default_factory=dict)


class ReworkTraining:
    """Grants, contributed PRs and the text stored for them."""

    def __init__(
        self,
        *,
        session: Callable[[], Session],
        github: GitHubClient,
        app_tokens: GitHubAppTokens,
        store: Store | None = None,
        private_clones: Callable[[str], PrivateCloneCache] = PrivateCloneCache,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._session = session
        self._github = github
        self._app_tokens = app_tokens
        self._store = store
        self._private_clones = private_clones
        self._now = clock

    @property
    def store(self) -> Store | None:
        if self._store is None:
            self._store = S3Store.from_env()
        return self._store

    async def _db(self, function: Callable[[Session], Any]) -> Any:  # noqa: ANN401
        def run() -> Any:  # noqa: ANN401
            session = self._session()
            try:
                return function(session)
            finally:
                session.close()

        return await asyncio.to_thread(run)

    # ------------------------------------------------------------------ grants

    async def record_grant(
        self,
        installation_id: int,
        *,
        repo: str,
        terms_version: str,
        granted_by: str,
        granted_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Record an admin's agreement for one repo. Safe to repeat."""
        if not enabled() or self.store is None:
            raise TrainingError(503, "training_unavailable", "Training grants are not offered")
        if terms_version != CURRENT_TERMS_VERSION:
            raise TrainingError(
                409,
                "terms_outdated",
                "A grant must name the current terms",
                terms_version=CURRENT_TERMS_VERSION,
            )
        when = granted_at or self._now()
        if when.tzinfo is None:
            raise TrainingError(422, "unsupported_input", "granted_at needs a time zone")

        def add(session: Session) -> dict[str, Any]:
            if (row := active_grant(session, installation_id, repo)) is None:
                session.add(
                    Grant(
                        github_installation_id=installation_id,
                        repo=repo.lower(),
                        terms_version=terms_version,
                        granted_by=granted_by,
                        granted_at=when,
                    )
                )
                try:
                    session.commit()
                except IntegrityError:  # another request recorded it first
                    session.rollback()
                row = active_grant(session, installation_id, repo)
            return _grant_body(row)

        return await self._db(add)

    async def withdraw_grant(self, installation_id: int, grant_id: UUID) -> dict[str, Any]:
        """End a grant and delete every PR no run has used. Safe to repeat."""

        def end(session: Session) -> dict[str, Any] | None:
            row = _lock_grant(session, grant_id)
            if row is None or row.github_installation_id != installation_id:
                return None
            if row.withdrawn_at is None:
                row.withdrawn_at = self._now()
            session.commit()
            return _grant_body(row)

        body = await self._db(end)
        if body is None:
            raise TrainingError(404, "grant_not_found", "No such grant for this installation")
        return {**body, **await self.purge(grant_id)}

    async def withdraw_installation(self, installation_id: int) -> None:
        """End every grant of an installation, after an uninstall."""
        ids = await self._db(
            lambda s: list(
                s.scalars(
                    select(Grant.id).where(
                        Grant.github_installation_id == installation_id,
                        Grant.withdrawn_at.is_(None),
                    )
                )
            )
        )
        for grant_id in ids:
            await self.withdraw_grant(installation_id, grant_id)

    async def purge(self, grant_id: UUID | None = None) -> dict[str, int]:
        """Delete the PRs of withdrawn grants that no run has used.

        The object goes first and its row last, so a failed delete is found and tried
        again by the hourly pass. An object is looked for even when the row says none
        was stored, in case a process stopped between the two.
        """
        used = exists().where(Use.contribution_id == Contribution.id)
        withdrawn = exists().where(
            Grant.id == Contribution.grant_id, Grant.withdrawn_at.is_not(None)
        )
        chosen = select(Contribution.id).where(withdrawn, ~used)
        kept_query = select(Contribution.id).where(withdrawn, used)
        if grant_id is not None:
            chosen = chosen.where(Contribution.grant_id == grant_id)
            kept_query = kept_query.where(Contribution.grant_id == grant_id)

        def run(session: Session) -> dict[str, int]:
            ids = list(session.scalars(chosen))
            kept = len(list(session.scalars(kept_query)))
            deleted = 0
            for contribution_id in ids:
                try:
                    if self.store is None:
                        raise RuntimeError("no training bucket")
                    self.store.delete(object_key(contribution_id))
                except Exception as error:  # noqa: BLE001 - the hourly pass tries again
                    logger.error(
                        "REWORK_RISK_ALERT rework training: a withdrawn PR was not deleted: %s",
                        type(error).__name__,
                    )
                    continue
                row = session.get(Contribution, contribution_id)
                if row is not None:
                    session.delete(row)
                    session.commit()
                deleted += 1
            return {
                "deleted": deleted,
                "pending_deletion": len(ids) - deleted,
                "kept_in_training": kept,
            }

        return await self._db(run)

    # ----------------------------------------------------------- after a score

    async def contribute(
        self, grant_id: UUID, pr_number: int, head_sha: str, base_sha: str | None
    ) -> None:
        """Remember a PR scored free under a grant. A later commit replaces an earlier one."""
        if not enabled() or base_sha is None:
            return
        due = self._now() + HORIZON

        def add(session: Session) -> None:
            grant = _lock_grant(session, grant_id)
            if grant is None or grant.withdrawn_at is not None:
                session.rollback()
                return
            row = session.scalars(
                select(Contribution).where(
                    Contribution.grant_id == grant_id, Contribution.pr_number == pr_number
                )
            ).first()
            if row is None:
                row = Contribution(
                    id=uuid4(), grant_id=grant_id, pr_number=pr_number, attempts=0
                )  # fmt: skip
                session.add(row)
            elif row.status == "stored":
                session.rollback()
                return
            row.head_sha, row.base_sha = head_sha, base_sha
            row.status, row.drop_reason, row.next_check_at = "waiting", None, due
            session.commit()

        await self._db(add)

    # ------------------------------------------------------- 30 days after merge

    async def harvest(self) -> HarvestCounts:
        """Label and store every PR whose 30 days are over."""
        counts = HarvestCounts()
        if not enabled() or self.store is None:
            return counts
        held_out = await self._held_out()
        groups = await self._db(self._claim)
        for (installation_id, repo), due in groups.items():
            try:
                if repo_digest(repo) in held_out:
                    await self._drop(due, "held_out_repo", counts)
                    continue
                await self._harvest_repo(installation_id, repo, due, counts)
            except (GitHubError, CloneError) as error:
                await self._retry(due, error.code, counts)
            except Exception as error:  # noqa: BLE001 - its text could hold the PR's
                logger.error("rework training: a harvest crashed: %s", type(error).__name__)
                await self._retry(due, "harvest_failed", counts)
        if groups:
            logger.info(
                "rework training harvest: stored=%s dropped=%s waiting=%s failed=%s reasons=%s",
                counts.stored,
                counts.dropped,
                counts.waiting,
                counts.failed,
                json.dumps(counts.reasons, sort_keys=True),
            )
        return counts

    async def _held_out(self) -> set[str]:
        """Return the repos we test on. Without the list nothing is stored."""
        body = await asyncio.to_thread(self.store.get, HELD_OUT_KEY)
        digests = json.loads(body) if body else None
        if (
            not isinstance(digests, list)
            or not digests
            or any(not isinstance(d, str) or len(d) != 64 for d in digests)
        ):
            raise TrainingError(503, "held_out_list_missing", "The held-out repo list is missing")
        return set(digests)

    def _claim(self, session: Session) -> dict[tuple[int, str], list[_Due]]:
        """Take due PRs for this process, grouped by repo."""
        now = self._now()
        rows = session.execute(
            select(Contribution, Grant.github_installation_id, Grant.repo)
            .join(Grant, Grant.id == Contribution.grant_id)
            .where(
                Contribution.status == "waiting",
                Contribution.next_check_at <= now,
                Grant.withdrawn_at.is_(None),
            )
            .order_by(Contribution.next_check_at)
            .limit(BATCH)
            .with_for_update(of=Contribution, skip_locked=True)
        ).all()
        groups: dict[tuple[int, str], list[_Due]] = {}
        for row, installation_id, repo in rows:
            row.next_check_at = now + CLAIM
            groups.setdefault((installation_id, repo), []).append(
                _Due(
                    row.id,
                    row.grant_id,
                    row.pr_number,
                    row.head_sha,
                    row.base_sha,
                    _utc(row.created_at),
                )
            )
        session.commit()
        return groups

    async def _token(self, installation_id: int, repo: str) -> str:
        """Return a token that reads the repo and its issues.

        GitHub answers alike for a repo it won't show and a permission the App lacks, so
        ask again without the permission to tell them apart. Without issues a repair
        could be missed and a PR labelled wrongly, so nothing is labelled.
        """
        try:
            return await self._app_tokens.token(installation_id, repo, issues=True)
        except GitHubError as error:
            if error.code != "repository_not_accessible":
                raise
        await self._app_tokens.token(installation_id, repo, contents=True)
        logger.error("REWORK_RISK_ALERT rework training: the App cannot read issues")
        raise GitHubError("issues_permission_missing", retryable=True)

    async def _harvest_repo(
        self, installation_id: int, repo: str, due: list[_Due], counts: HarvestCounts
    ) -> None:
        token = await self._token(installation_id, repo)
        client = self._github.with_token(token, allow_private=True)
        ready = []
        for item in due:
            try:
                found = await self._ending(client, repo, item, counts)
            except GitHubError as error:
                await self._retry([item], error.code, counts)
                continue
            if found is not None:
                ready.append(found)
        if not ready:
            return
        branch = ready[0].end.default_branch
        since = min(r.merged_at for r in ready) - timedelta(days=outcome.LOOKBACK_DAYS)
        merged = await history.merged_since(client, repo, branch, since)
        last = max(r.merged_at for r in ready) + HORIZON
        window = [pr for pr in merged if pr.merged_epoch <= last.timestamp()]
        issues = await history.read_issues(client, repo, outcome.issues_to_read(window))
        clones = self._private_clones(token)
        try:
            for item in ready:
                await self._harvest_pr(client, repo, item, window, issues, clones, since, counts)
        finally:
            await asyncio.to_thread(clones.close)

    async def _ending(
        self, client: GitHubClient, repo: str, item: _Due, counts: HarvestCounts
    ) -> _Ready | None:
        """Return the PR if it is merged and its 30 days are over. Reads no text."""
        end = await history.pr_end(client, repo, item.pr_number)
        now = self._now()
        if end.state == "OPEN":
            if now - item.created_at > GIVE_UP_AFTER:
                await self._drop([item], "still_open", counts)
            else:
                await self._wait(item, now + STILL_OPEN_RECHECK, counts)
            return None
        reason = None
        if end.state != "MERGED" or end.merged_at is None:
            reason = "not_merged"
        elif end.head_sha != item.head_sha:
            reason = "final_commit_not_scored"
        elif not end.on_default_branch:
            reason = "not_default_branch"
        elif end.is_bot or outcome.is_dependency_bot(end.author_login):
            reason = "bot_author"
        if reason:
            await self._drop([item], reason, counts)
            return None
        merged_at = datetime.fromisoformat(end.merged_at.replace("Z", "+00:00"))
        if now < merged_at + HORIZON + SETTLE:
            await self._wait(item, merged_at + HORIZON + SETTLE, counts)
            return None
        return _Ready(item, end, merged_at)

    async def _harvest_pr(
        self,
        client: GitHubClient,
        repo: str,
        item: _Ready,
        merged: Sequence[outcome.MergedPr],
        issues: dict[int, outcome.IssueText],
        clones: PrivateCloneCache,
        since: datetime,
        counts: HarvestCounts,
    ) -> None:
        due, branch = item.due, item.end.default_branch
        if due.pr_number not in {pr.number for pr in merged}:
            raise GitHubError("incomplete_evidence", retryable=True)

        def label() -> bool:
            with clones.locked(repo) as git_dir:
                clones.refresh(repo, git_dir, (branch,), due.pr_number)
                commits = history.revert_commits(git_dir, branch, since)
            return due.pr_number in outcome.corrected_prs(repo, merged, commits, issues)

        corrected = await asyncio.to_thread(label)
        if not corrected and not sampled(due.id):
            await self._drop([due], "not_sampled", counts)
            return
        resolved = await client.resolve_pr(repo, due.pr_number)
        evidence = await client.capture_evidence(resolved)

        def build() -> dict[str, Any] | str:
            with clones.locked(repo) as git_dir:
                clones.prefetch_diff(git_dir, due.base_sha, due.head_sha)
                return contributed_state(repo, evidence, item, git_dir)

        built = await asyncio.to_thread(build)
        if isinstance(built, str):
            await self._drop([due], built, counts)
            return
        body = {
            "schema": OBJECT_SCHEMA,
            "contribution_id": str(due.id),
            "label": int(corrected),
            "label_definition": outcome.DEFINITION,
            "horizon_days": outcome.HORIZON_DAYS,
            "weight": 1.0 if corrected else 1 / NEGATIVE_FRACTION,
            "state_version": js.STATE_VERSION,
            "scrub_version": SCRUB_VERSION,
            "state": built,
        }
        if await self._db(lambda s: self._save(s, due, body)):
            counts.stored += 1

    def _save(self, session: Session, due: _Due, body: dict[str, Any]) -> bool:
        """Store the text while holding the grant, so it cannot be withdrawn meanwhile."""
        grant = _lock_grant(session, due.grant_id)
        row = session.get(Contribution, due.id, populate_existing=True)
        if (
            grant is None
            or grant.withdrawn_at is not None
            or row is None
            or row.status != "waiting"
            or row.head_sha != due.head_sha
        ):
            session.rollback()
            return False
        self.store.put(object_key(due.id), json.dumps(body, ensure_ascii=False).encode())
        row.status, row.stored_at = "stored", self._now()
        session.commit()
        return True

    # ---------------------------------------------------------- waiting PRs

    async def _set(self, ids: Iterable[UUID], **values: Any) -> None:  # noqa: ANN401
        def run(session: Session) -> None:
            session.execute(
                update(Contribution)
                .where(Contribution.id.in_(list(ids)), Contribution.status == "waiting")
                .values(**values)
            )
            session.commit()

        await self._db(run)

    async def _drop(self, items: Sequence[_Due], reason: str, counts: HarvestCounts) -> None:
        await self._set([i.id for i in items], status="dropped", drop_reason=reason)
        counts.dropped += len(items)
        counts.reasons[reason] = counts.reasons.get(reason, 0) + len(items)

    async def _wait(self, item: _Due, until: datetime, counts: HarvestCounts) -> None:
        await self._set([item.id], next_check_at=until)
        counts.waiting += 1

    async def _retry(self, items: Sequence[_Due], reason: str, counts: HarvestCounts) -> None:
        """Try again tomorrow, and give up after two weeks of failures."""
        ids, now = [i.id for i in items], self._now()

        def run(session: Session) -> None:
            for row in session.scalars(
                select(Contribution).where(
                    Contribution.id.in_(ids), Contribution.status == "waiting"
                )
            ):
                row.attempts += 1
                row.drop_reason = reason
                row.next_check_at = now + RETRY
                if row.attempts >= MAX_ATTEMPTS:
                    row.status = "dropped"
            session.commit()

        await self._db(run)
        counts.failed += len(ids)
        counts.reasons[reason] = counts.reasons.get(reason, 0) + len(ids)

    # ------------------------------------------------------------ training runs

    async def export(self, run_id: str) -> dict[str, int]:
        """Hand every usable PR to one training run, and record that it used them.

        Run it when that run is about to start: from here on these PRs count as trained
        on. Includes PRs earlier runs used, because each model trains from the base model
        again. Repeating it for the same run writes the same set. ``release`` undoes it.
        """
        _check_run_id(run_id)
        if not enabled() or self.store is None:
            raise TrainingError(503, "training_unavailable", "Training is off")
        held_out = await self._held_out()

        def take(session: Session) -> list[tuple[UUID, str]]:
            mine = _used_by(session, run_id)
            if not mine:
                # Locking the grants stops a withdrawal until the uses are recorded.
                grants = {
                    g.id: g
                    for g in session.scalars(
                        select(Grant).order_by(Grant.id).with_for_update()
                    )
                }  # fmt: skip
                used = set(session.scalars(select(Use.contribution_id)))
                for row in session.scalars(
                    select(Contribution)
                    .where(Contribution.status == "stored")
                    .order_by(Contribution.id)
                ):
                    grant = grants[row.grant_id]
                    if grant.withdrawn_at is not None and row.id not in used:
                        continue
                    if repo_digest(grant.repo) in held_out:
                        continue
                    session.add(Use(contribution_id=row.id, run_id=run_id, used_at=self._now()))
                    mine.append((row.id, grant.repo))
                session.commit()
            return mine

        chosen = await self._db(take)

        def write() -> int:
            lines, positives = [], 0
            for contribution_id, repo in chosen:
                body = self.store.get(object_key(contribution_id))
                if body is None:
                    raise TrainingError(500, "object_missing", "A stored PR has no text")
                record = json.loads(body)
                positives += record["label"]
                lines.append(json.dumps({**record, "repo_digest": repo_digest(repo)}))
            self.store.put(export_key(run_id), "".join(f"{line}\n" for line in lines).encode())
            return positives

        positives = await asyncio.to_thread(write)
        return {
            "prs": len(chosen),
            "corrected": positives,
            "repos": len({repo for _, repo in chosen}),
        }

    async def release(self, run_id: str) -> dict[str, int]:
        """Undo an export whose run did not train. Withdrawn PRs it held are then deleted."""
        _check_run_id(run_id)
        if self.store is None:
            raise TrainingError(503, "training_unavailable", "Training is off")
        await asyncio.to_thread(self.store.delete, export_key(run_id))

        def run(session: Session) -> int:
            rows = list(session.scalars(select(Use).where(Use.run_id == run_id)))
            for row in rows:
                session.delete(row)
            session.commit()
            return len(rows)

        released = await self._db(run)
        return {"released": released, **await self.purge()}

    async def loop(self) -> None:
        """Delete what is due for deletion and harvest what is ready, every hour."""
        await asyncio.sleep(FIRST_DELAY_SECONDS)
        while True:
            try:
                await self.purge()
                await self.harvest()
            except TrainingError as error:
                logger.error("REWORK_RISK_ALERT rework training: %s", error.code)
            except Exception as error:  # noqa: BLE001 - one bad pass must not end the loop
                logger.error("rework training: a pass failed: %s", type(error).__name__)
            await asyncio.sleep(LOOP_SECONDS)


def contributed_state(
    repo: str, evidence: rf.PrEvidence, item: _Ready, git_dir: Path
) -> dict[str, Any] | str:
    """Return the text the model read for the final commit, without secrets, or why not.

    The same builder and the same two commits as the score. Secrets go first, so that
    cutting a long diff cannot leave half of one, and again at the end for file names.
    """
    as_of = item.end.merged_at
    title, body = rf.title_at(evidence, as_of), rf.body_at(evidence, as_of)
    if title is None or body is None:
        return "text_unavailable"
    try:
        files, patches = js.read_diff(git_dir, item.due.base_sha, item.due.head_sha)
    except js.StateUnavailableError:
        raise GitHubError("diff_unavailable", retryable=True) from None
    if not files:
        return "empty_diff"
    built = js.build_state(
        repo=repo,
        title=scrub(title),
        body=scrub(body),
        files=files,
        patches={path: scrub(patch) for path, patch in patches.items() if not is_secret_file(path)},
    )
    return scrub_value(built.state)


def active_grant(session: Session, installation_id: int, repo: str) -> Grant | None:
    """Return the grant in force for a repo."""
    return session.scalars(
        select(Grant).where(
            Grant.github_installation_id == installation_id,
            Grant.repo == repo.lower(),
            Grant.withdrawn_at.is_(None),
        )
    ).first()


def _lock_grant(session: Session, grant_id: UUID) -> Grant | None:
    return session.scalars(
        select(Grant)
        .where(Grant.id == grant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()


def _used_by(session: Session, run_id: str) -> list[tuple[UUID, str]]:
    rows = session.execute(
        select(Contribution.id, Grant.repo)
        .join(Use, Use.contribution_id == Contribution.id)
        .join(Grant, Grant.id == Contribution.grant_id)
        .where(Use.run_id == run_id)
        .order_by(Contribution.id)
    )
    return [tuple(row) for row in rows]


def _check_run_id(run_id: str) -> None:
    allowed = run_id.replace("-", "").replace("_", "").replace(".", "")
    if not allowed.isascii() or not allowed.isalnum() or len(run_id) > 128:
        raise TrainingError(422, "unsupported_input", "Bad run id")


def _grant_body(row: Grant) -> dict[str, Any]:
    return {
        "grant_id": str(row.id),
        "installation_id": row.github_installation_id,
        "repo": row.repo,
        "terms_version": row.terms_version,
        "granted_at": _utc(row.granted_at).isoformat(),
        "withdrawn_at": _utc(row.withdrawn_at).isoformat() if row.withdrawn_at else None,
    }
