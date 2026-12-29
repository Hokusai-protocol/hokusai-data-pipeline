# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""Rework Risk live scoring: requests, the score job and billing (HOK-3643).

A request names a public PR and, optionally, the head the caller expects.

1. The PR is resolved once: its visibility is checked before any text is read,
   and its current head is pinned. A different expected head is refused.
2. The caller's usage is reserved with the auth service, per payer and
   revision (``subject_key``), so a caller who asks twice pays once. A refused
   request stops here and stores nothing.
3. The revision (repo, PR, head, model version) maps to one shared score row,
   so retries and concurrent App and API calls buy one provider read.
4. A worker scores the revision, then commits each waiting reservation for a
   score and releases it for an abstention or a failure.

The caller polls ``GET /api/v1/models/rework-risk/scores/{inference_log_id}``.

A caller is an API key or a GitHub App installation. Installations are asked
for by the website with its service token; everything after that is shared.

Reading GitHub (HOK-3734). An API key reads public repos with the shared token.
An installation reads with a short-lived token for itself and the one repo,
and may read a private repo only with a consent record the website created
here: it must name the installation, the repo and the current disclosure, and
not be withdrawn. That check runs before anything is read from GitHub, and the
worker runs it again before it reads the PR. A private repo's clone lives only
for its job, and nothing from its PR but the score is kept or logged.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.api.models.rework_risk_score import (
    ReworkRiskConsent,
    ReworkRiskScore,
    ReworkRiskScoreRequest,
)
from src.api.services.contributor_logger import ContributorLogger
from src.api.services.rework_training import ReworkTraining, active_grant
from src.api.services.usage_charges import UsageChargeClient, UsageChargeError
from src.arbiter.rework_consent import (
    CURRENT_DISCLOSURE_VERSION,
    ConsentError,
    check_consent_record,
)
from src.arbiter.rework_live.clones import CloneCache, PrivateCloneCache
from src.arbiter.rework_live.github import (
    SHA_PATTERN,
    GitHubClient,
    GitHubError,
    ResolvedPr,
    parse_repo,
)
from src.arbiter.rework_live.github_app import GitHubAppTokens
from src.arbiter.rework_live.scorer import MODEL_ID, ScoreError, load_live_model, score_revision
from src.arbiter.rework_live.watch import watch_loop

logger = logging.getLogger(__name__)

JOB_DEADLINE = timedelta(seconds=float(os.getenv("REWORK_RISK_JOB_DEADLINE_SECONDS", "900")))
WORKERS = int(os.getenv("REWORK_RISK_WORKERS", "1"))
MAX_REPO_KB = int(os.getenv("REWORK_RISK_MAX_REPO_KB", "2000000"))
RETRY_AFTER_SECONDS = 5
TERMINAL = ("scored", "abstained")
# The auth service's name for scores the training budget pays for (HOK-3646).
CONTRIBUTING = "contributing"
ENDPOINT = "/api/v1/models/rework-risk/predict"


class ReworkRiskError(Exception):
    """A request that cannot be served. Rendered as ``{"error", "message", ...details}``."""

    def __init__(self, status: int, error: str, message: str, **details: Any) -> None:
        super().__init__(error)
        self.status = status
        self.error = error
        self.message = message
        self.details = details

    def body(self) -> dict[str, Any]:
        return {"error": self.error, "message": self.message, **self.details}


_GITHUB_ERRORS: dict[str, tuple[int, str]] = {
    "private_repository": (403, "Private repositories are not supported in this release"),
    "not_found": (404, "Repository or pull request not found"),
    "github_timeout": (504, "GitHub did not answer in time; retry"),
    "github_unavailable": (503, "GitHub is unavailable; retry"),
    "github_rate_limited": (503, "GitHub rate limit reached; retry later"),
    "github_unconfigured": (503, "Rework Risk scoring is not configured"),
    "github_error": (502, "GitHub returned an unexpected answer"),
    "repository_not_accessible": (404, "The installation cannot read this repository"),
    "github_app_unconfigured": (503, "The GitHub App is not configured for scoring"),
    "github_app_rejected": (503, "GitHub refused the App's credentials"),
}


# Minting an installation token failed in a way that says nothing about the repo: the App
# is not set up, GitHub refused its key, or GitHub is down. A public repo is then read with
# the shared token, as before HOK-3734; a private one is refused with the error.
# ``repository_not_accessible`` is not here: the installation does not have the repo.
_SHARED_FALLBACK = frozenset(
    {
        "github_app_unconfigured",
        "github_app_rejected",
        "github_timeout",
        "github_unavailable",
        "github_rate_limited",
        "github_error",
    }
)


def consent_required(reason: str) -> ReworkRiskError:
    """Refuse a private repo without a consent that holds. ``reason`` says what to fix."""
    return ReworkRiskError(
        403,
        "consent_required",
        "This private repository needs a current consent to be scored",
        reason=reason,
        disclosure_version=CURRENT_DISCLOSURE_VERSION,
    )


@dataclass(frozen=True)
class ConsentClaim:
    """The consent the website says allows a private read, and the version it showed."""

    consent_id: UUID
    disclosure_version: str


# Which limit refused a score, so the caller can say it in words.
_LIMIT_DETAILS = ("scope", "period", "limit_count", "resets_at", "held_for_first_scores")


def _billing_error(error: UsageChargeError) -> ReworkRiskError:
    # No status code means the auth service could not be reached.
    code = error.status_code
    status = code if code is not None and 400 <= code < 500 else 503
    limit = {k: error.details[k] for k in _LIMIT_DETAILS if error.details.get(k) is not None}
    return ReworkRiskError(status, error.error, error.message, retryable=error.retryable, **limit)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _subject_key(repo: str, pr_number: int, head_sha: str, model_version: str) -> str:
    return f"github:{repo.lower()}#{pr_number}@{head_sha}:{model_version}"


@dataclass
class _Job:
    """What one score job learned: whether the repo is private, and its private clone."""

    private: bool = False
    clones: PrivateCloneCache | None = None


@dataclass(frozen=True)
class _Reader:
    """How a worker reads: the client, a token for a private clone, and for whom."""

    client: GitHubClient
    clone_token: str | None
    for_installation: bool
    # Why a consented installation could not read; reported if the repo is private.
    private_error: GitHubError | None = None


@dataclass(frozen=True)
class ScoreInput:
    """A validated request: the PR and, optionally, the head the caller expects."""

    repo: str
    pr_number: int
    expected_head_sha: str | None = None


def parse_inputs(inputs: dict[str, Any]) -> ScoreInput:
    """Validate the typed input: a public ``owner/name``, a PR number, an optional head."""
    allowed = {"repo", "pr_number", "expected_head_sha"}
    unknown = sorted(set(inputs) - allowed)
    if unknown:
        raise ReworkRiskError(422, "unsupported_input", "Unknown input fields", fields=unknown)
    repo = inputs.get("repo")
    number = inputs.get("pr_number")
    expected = inputs.get("expected_head_sha")
    try:
        parse_repo(repo if isinstance(repo, str) else "")
    except ValueError:
        raise ReworkRiskError(
            422, "unsupported_input", "repo must be a GitHub owner/name"
        ) from None
    if isinstance(number, bool) or not isinstance(number, int) or not 0 < number < 10**9:
        raise ReworkRiskError(422, "unsupported_input", "pr_number must be a positive integer")
    if expected is not None and (
        not isinstance(expected, str) or not SHA_PATTERN.fullmatch(expected.lower())
    ):
        raise ReworkRiskError(422, "unsupported_input", "expected_head_sha must be a 40-hex SHA")
    return ScoreInput(repo, number, expected.lower() if expected else None)


@dataclass(frozen=True)
class Caller:
    """Who asked for a score: an API key, or a GitHub App installation."""

    api_key_id: str | None = None
    user_id: str | None = None
    github_installation_id: int | None = None

    def __post_init__(self) -> None:
        if (self.api_key_id is None) == (self.github_installation_id is None):
            raise ValueError("A caller is an API key or an installation, not both")

    def asked_for(self, request: ReworkRiskScoreRequest) -> bool:
        """Return whether this caller made the request, and so may read it."""
        return (request.api_key_id, request.github_installation_id) == (
            self.api_key_id,
            self.github_installation_id,
        )

    def poll_url(self, request_id: UUID) -> str:
        base = f"/api/v1/models/{MODEL_ID}"
        if self.github_installation_id is not None:
            base += f"/installations/{self.github_installation_id}"
        return f"{base}/scores/{request_id}"


class ReworkRiskService:
    """Own the score queue for one process."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        github: GitHubClient | None = None,
        billing: UsageChargeClient | None = None,
        clones: CloneCache | None = None,
        scorer: Callable[..., Any] = score_revision,
        model_loader: Callable[[], Any] = load_live_model,
        contributor_logger: ContributorLogger | None = None,
        app_tokens: GitHubAppTokens | None = None,
        private_clones: Callable[[str], PrivateCloneCache] = PrivateCloneCache,
        training: ReworkTraining | None = None,
    ) -> None:
        self._logger = contributor_logger or ContributorLogger()
        self._session_factory = session_factory
        self.github = github or GitHubClient()
        self.app_tokens = app_tokens or GitHubAppTokens.from_env()
        self._private_clones = private_clones
        self.training = training or ReworkTraining(
            session=self._session,
            github=self.github,
            app_tokens=self.app_tokens,
            private_clones=private_clones,
        )
        self.billing = billing or UsageChargeClient.from_env(timeout=10.0)
        self.clones = clones or CloneCache()
        self._scorer = scorer
        self._model_loader = model_loader
        self._queue: asyncio.Queue[UUID] | None = None
        self._workers: list[asyncio.Task] = []

    # ------------------------------------------------------------------ sessions

    def _session(self) -> Session:
        factory = self._session_factory or self._logger._get_session_factory()
        if factory is None:
            raise ReworkRiskError(503, "storage_unavailable", "Score storage is unavailable")
        return factory()

    async def _db(self, function: Callable[[Session], Any]) -> Any:
        def run() -> Any:
            session = self._session()
            try:
                return function(session)
            finally:
                session.close()

        return await asyncio.to_thread(run)

    # ------------------------------------------------------------------ requests

    async def request_score(
        self,
        inputs: dict[str, Any],
        *,
        caller: Caller,
        options: dict[str, Any] | None = None,
        consent: ConsentClaim | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Return (HTTP status, body): 200 with a result, or 202 while it is computed."""
        wanted = parse_inputs(inputs)
        installation_id = caller.github_installation_id
        if consent is not None and installation_id is None:
            raise ReworkRiskError(422, "unsupported_input", "Only installations send consent")
        try:
            model = await asyncio.to_thread(self._model_loader)  # the first load takes seconds
        except ScoreError:
            raise ReworkRiskError(
                503, "model_unavailable", "The Rework Risk model is not loaded"
            ) from None
        pinned_version = (options or {}).get("model_version")
        if pinned_version is not None and pinned_version != model.version:
            raise ReworkRiskError(
                409,
                "model_version_unavailable",
                "Only the current model version is served",
                model_version=model.version,
            )
        if not self.billing.configured:
            raise ReworkRiskError(503, "billing_unavailable", "Billing is not configured")
        resolved = await self._resolve(wanted, installation_id, consent)
        if resolved.state != "OPEN":
            raise ReworkRiskError(422, "pr_not_open", "Only open pull requests are scored")
        if resolved.disk_usage_kb is not None and resolved.disk_usage_kb > MAX_REPO_KB:
            raise ReworkRiskError(
                422, "repository_too_large", "This repository is too large for live scoring"
            )
        if wanted.expected_head_sha and wanted.expected_head_sha != resolved.head_sha:
            raise ReworkRiskError(
                409,
                "head_sha_mismatch",
                "The pull request head is not the expected SHA",
                expected_head_sha=wanted.expected_head_sha,
                current_head_sha=resolved.head_sha,
            )

        # Reserve first: a refused request must leave no score row behind for a worker to run.
        request_id = uuid4()
        charge = await self._authorize(request_id, caller, resolved, model.version)
        grant_id = await self._training_grant(request_id, caller, resolved.repo, charge)
        score = await self._db(
            lambda s: _get_or_create_score(s, resolved.repo, resolved.pr_number,
                                           resolved.head_sha, model.version)
        )  # fmt: skip
        consent_id = consent.consent_id if consent is not None else None
        status = await self._db(
            lambda s: _add_request(s, request_id, score.id, caller, charge, consent_id, grant_id)
        )
        if status in TERMINAL:
            await self._settle(score.id)
        elif status == "failed":
            await self._settle(score.id)
            row = await self._db(lambda s: s.get(ReworkRiskScore, score.id))
            raise ReworkRiskError(
                502, row.error_code or "score_failed", "Scoring this revision failed"
            )
        else:
            self.enqueue(score.id)
        return await self.read_request(request_id, caller)

    async def _resolve(
        self, wanted: ScoreInput, installation_id: int | None, consent: ConsentClaim | None
    ) -> ResolvedPr:
        """Pin the PR's head with the caller's own reader. Reads no PR text."""
        # Consent first: nothing is asked of GitHub, not even a token, before it holds.
        if consent is not None:
            await self._check_consent(
                consent.consent_id, installation_id, wanted.repo, consent.disclosure_version
            )
        try:
            reader = await self._request_reader(wanted.repo, installation_id, consent is not None)
            return await reader.resolve_pr(wanted.repo, wanted.pr_number)
        except GitHubError as error:
            if error.code == "private_repository" and installation_id is not None:
                raise consent_required("missing") from None
            status, message = _GITHUB_ERRORS.get(error.code, (502, "GitHub read failed"))
            raise ReworkRiskError(status, error.code, message) from None

    async def _request_reader(
        self, repo: str, installation_id: int | None, private_ok: bool
    ) -> GitHubClient:
        """Return the client a request reads with: the installation's own token if it can.

        Without consent, a failed mint that says nothing about the repo falls back to the
        shared token, which reads public repos only. With consent there is no fallback.
        """
        if installation_id is None:
            return self.github
        try:
            token = await self.app_tokens.token(installation_id, repo, contents=private_ok)
        except GitHubError as error:
            if private_ok or error.code not in _SHARED_FALLBACK:
                raise
            logger.warning("rework risk: reading with the shared token: %s", error.code)
            return self.github
        return self.github.with_token(token, allow_private=private_ok)

    async def _authorize(
        self, request_id: UUID, caller: Caller, resolved: Any, model_version: str
    ) -> dict[str, Any]:
        try:
            return await self.billing.authorize(
                model_id=MODEL_ID,
                idempotency_key=f"{request_id}:authorize",
                request_id=str(request_id),
                api_key_id=caller.api_key_id,
                github_installation_id=caller.github_installation_id,
                subject_key=_subject_key(
                    resolved.repo, resolved.pr_number, resolved.head_sha, model_version
                ),
                repo_key=resolved.repo.lower(),
                pr_key=f"{resolved.repo.lower()}#{resolved.pr_number}",
                model_version=model_version,
                endpoint=ENDPOINT,
                expires_in_seconds=int(JOB_DEADLINE.total_seconds()) + 300,
            )
        except UsageChargeError as error:
            raise _billing_error(error) from None

    async def _training_grant(
        self, request_id: UUID, caller: Caller, repo: str, charge: dict[str, Any]
    ) -> UUID | None:
        """Return the grant a contributing repo's free score is given for (HOK-3646).

        The auth service says whether the training budget paid. Such a score is free only
        while the grant is in force, so a withdrawal ends it even before the auth service
        hears of it. A score anyone else paid for is never linked to a grant.
        """
        if charge.get("program") != CONTRIBUTING:
            return None
        grant = await self._db(lambda s: active_grant(s, caller.github_installation_id or 0, repo))
        if grant is not None:
            return grant.id
        if charge.get("status") == "reserved" and not charge.get("deduplicated"):
            try:
                await self.billing.release(
                    str(charge["id"]),
                    idempotency_key=f"{request_id}:release",
                    reason="training_grant_required",
                )
            except UsageChargeError as error:  # the reservation expires by itself
                logger.warning("rework risk: releasing a charge failed: %s", error.error)
        raise ReworkRiskError(
            403,
            "training_grant_required",
            "Free scores for this repo need a training grant that is in force",
        )

    async def read_request(self, request_id: UUID, caller: Caller) -> tuple[int, dict[str, Any]]:
        def read(session: Session) -> tuple[ReworkRiskScoreRequest, ReworkRiskScore] | None:
            request = session.get(ReworkRiskScoreRequest, request_id)
            if request is None or not caller.asked_for(request):
                return None
            return request, session.get(ReworkRiskScore, request.score_id)

        found = await self._db(read)
        if found is None:
            raise ReworkRiskError(404, "score_not_found", "No such score request for this caller")
        request, score = found
        body: dict[str, Any] = {
            "model_id": MODEL_ID,
            "inference_log_id": str(request.id),
            "status": score.status,
            "repo": score.repo,
            "pr_number": score.pr_number,
            "head_sha": score.head_sha,
            "model_version": score.model_version,
        }
        if score.status in TERMINAL:
            body["result"] = score.result
            return 200, body
        if score.status == "failed" and not score.retryable:
            body["error"] = score.error_code
            return 200, body
        body.update(
            {
                "status": "pending",
                "poll_url": caller.poll_url(request.id),
                "retry_after_seconds": RETRY_AFTER_SECONDS,
            }
        )
        if score.status == "failed":
            body["last_error"] = score.error_code
        return 202, body

    # ------------------------------------------------------------------ consent

    async def _check_consent(
        self,
        consent_id: UUID,
        installation_id: int,
        repo: str,
        claimed_version: str | None,
    ) -> None:
        """Raise ``consent_required`` unless the record allows this installation to read repo."""
        try:
            await self._db(
                lambda s: _verify_consent(s, consent_id, installation_id, repo, claimed_version)
            )
        except ConsentError as error:
            raise consent_required(error.reason) from None

    async def record_consent(
        self,
        installation_id: int,
        *,
        repo: str,
        disclosure_version: str,
        consented_by: str,
        consented_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Store an admin's consent for one private repo. Asks nothing of GitHub.

        The website has already checked that the person administers the repo.
        Only the current disclosure is accepted.
        """
        try:
            parse_repo(repo)
        except ValueError:
            raise ReworkRiskError(
                422, "unsupported_input", "repo must be a GitHub owner/name"
            ) from None
        if disclosure_version != CURRENT_DISCLOSURE_VERSION:
            raise ReworkRiskError(
                409,
                "disclosure_outdated",
                "Consent must be to the current disclosure",
                disclosure_version=CURRENT_DISCLOSURE_VERSION,
            )
        when = consented_at or _now()
        if when.tzinfo is None:
            raise ReworkRiskError(422, "unsupported_input", "consented_at needs a time zone")

        def add(session: Session) -> ReworkRiskConsent:
            row = ReworkRiskConsent(
                github_installation_id=installation_id,
                repo=repo,
                disclosure_version=disclosure_version,
                consented_by=consented_by,
                consented_at=when,
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            session.expunge(row)
            return row

        row = await self._db(add)
        return _consent_body(row)

    async def withdraw_consent(self, installation_id: int, consent_id: UUID) -> dict[str, Any]:
        """Withdraw a consent. Safe to repeat. Scores already queued on it are not read."""

        def withdraw(session: Session) -> ReworkRiskConsent | None:
            row = session.get(ReworkRiskConsent, consent_id)
            if row is None or row.github_installation_id != installation_id:
                return None
            if row.withdrawn_at is None:
                row.withdrawn_at = _now()
                session.commit()
                session.refresh(row)
            session.expunge(row)
            return row

        row = await self._db(withdraw)
        if row is None:
            raise ReworkRiskError(404, "consent_not_found", "No such consent for this installation")
        return _consent_body(row)

    async def _worker_reader(self, score_id: UUID, repo: str) -> _Reader:
        """Choose how the worker reads.

        An installation whose consent still holds reads, private or public. Else a waiting
        installation reads public only, with its own token, or the shared token when its
        token cannot be had for a reason that says nothing about the repo (as requests do).
        Else the shared token, for API keys.
        """
        waiting = await self._db(lambda s: _waiting_callers(s, score_id))
        consent_error: GitHubError | None = None
        for installation_id, consent_id, _ in waiting:
            if installation_id is None or consent_id is None:
                continue
            try:
                await self._check_consent(consent_id, installation_id, repo, None)
                token = await self.app_tokens.token(installation_id, repo, contents=True)
            except ReworkRiskError:
                continue
            except GitHubError as error:
                consent_error = error
                continue
            return _Reader(self.github.with_token(token, allow_private=True), token, True)
        last_error: GitHubError | None = None
        shared_ok = not waiting or any(api_key_id is not None for _, _, api_key_id in waiting)
        for installation_id, _, _ in waiting:
            if installation_id is None:
                continue
            try:
                token = await self.app_tokens.token(installation_id, repo)
            except GitHubError as error:
                if error.code in _SHARED_FALLBACK:
                    shared_ok = True
                else:
                    last_error = error
                continue
            return _Reader(self.github.with_token(token), None, True, consent_error)
        if shared_ok:
            installation = any(i is not None for i, _, _ in waiting)
            return _Reader(self.github, None, installation, consent_error)
        raise last_error or consent_error or GitHubError("github_error", retryable=False)

    # ------------------------------------------------------------- installations

    async def set_sponsorship(
        self, installation_id: int, *, active: bool, account_login: str | None = None
    ) -> dict[str, Any]:
        """Enrol an installation in sponsored scoring, or withdraw it.

        The auth service decides who pays. Withdrawing also refuses new scores.
        """
        if not active:
            # An uninstall ends every training grant too, whatever billing answers.
            await self.training.withdraw_installation(installation_id)
        try:
            if active:
                link = await self.billing.link_sponsored_installation(
                    installation_id, account_login=account_login
                )
            else:
                link = await self.billing.deactivate_sponsored_installation(installation_id)
        except UsageChargeError as error:
            raise _billing_error(error) from None
        return {"installation_id": installation_id, "active": bool(link["is_active"])}

    # ------------------------------------------------------------------ worker

    def start(self) -> None:
        if self._queue is not None:
            return
        self._queue = asyncio.Queue()
        self._workers = [
            *(asyncio.create_task(self._work()) for _ in range(WORKERS)),
            asyncio.create_task(watch_loop(self._model_loader, self.github, self.clones)),
            asyncio.create_task(self.training.loop()),
        ]
        asyncio.create_task(self._resume())

    async def stop(self) -> None:
        for task in self._workers:
            task.cancel()
        self._workers = []
        self._queue = None

    def enqueue(self, score_id: UUID) -> None:
        if self._queue is None:
            self.start()
        if self._queue is not None:
            self._queue.put_nowait(score_id)

    async def _resume(self) -> None:
        """Requeue scores that a previous process left pending or running.

        Only scores with an unsettled request run: a score nobody reserved usage
        for would buy a provider read that no charge or cap accounts for.
        """
        try:
            ids = await self._db(
                lambda s: [
                    row.id
                    for row in s.query(ReworkRiskScore.id).filter(
                        ReworkRiskScore.status.in_(("pending", "running")),
                        s.query(ReworkRiskScoreRequest.id)
                        .filter(
                            ReworkRiskScoreRequest.score_id == ReworkRiskScore.id,
                            ReworkRiskScoreRequest.settled_at.is_(None),
                        )
                        .exists(),
                    )
                ]
            )
        except Exception:  # noqa: BLE001 - a cold start without storage just skips this
            logger.warning("rework risk: could not resume pending scores")
            return
        for score_id in ids:
            self.enqueue(score_id)

    async def _work(self) -> None:
        queue = self._queue
        while queue is not None:
            score_id = await queue.get()
            try:
                await self.run_score(score_id)
            except Exception:  # noqa: BLE001 - one bad score must not stop the worker
                logger.exception(
                    "rework risk: score job crashed", extra={"score_id": str(score_id)}
                )
            finally:
                queue.task_done()

    async def run_score(self, score_id: UUID) -> None:
        claimed = await self._db(lambda s: _claim(s, score_id))
        if claimed is None:
            return
        started = time.perf_counter()
        job = _Job()
        try:
            outcome = await self._read_and_score(claimed, job)
        except (GitHubError, ScoreError) as error:
            # head_moved from GitHub means the head changed after this job was queued.
            code, retryable = error.code, error.retryable and error.code != "head_moved"
            await self._db(lambda s: _fail(s, score_id, code, retryable))
        except asyncio.TimeoutError:
            await self._db(lambda s: _fail(s, score_id, "score_timeout", True))
        except Exception as error:
            if not job.private:
                raise
            # A traceback, or an error tracker's copy of its frames, could hold the PR's text.
            logger.error("rework risk: a private score crashed: %s", type(error).__name__)
            await self._db(lambda s: _fail(s, score_id, "score_failed", True))
        else:
            latency = int((time.perf_counter() - started) * 1000)
            await self._db(lambda s: _finish(s, score_id, outcome, latency))
            logger.info(
                "rework risk scored",
                extra={
                    "score_id": str(score_id),
                    "status": outcome.result["score_status"],
                    "latency_ms": latency,
                    "provider_cost_usd": outcome.provider_cost_usd,
                    **{f"stage_{k}": v for k, v in outcome.timings_ms.items()},
                },
            )
        finally:
            if job.clones is not None:
                await asyncio.to_thread(job.clones.close)
        await self._settle(score_id)

    async def _read_and_score(self, claimed: ReworkRiskScore, job: _Job) -> Any:  # noqa: ANN401
        model = await asyncio.to_thread(self._model_loader)
        if model.version != claimed.model_version:
            # Queued before the served model changed. A new request scores the current one.
            raise ScoreError("model_version_changed", retryable=True)
        chosen = await self._worker_reader(claimed.id, claimed.repo)
        reader, clone_token = chosen.client, chosen.clone_token
        try:
            resolved = await reader.resolve_pr(claimed.repo, claimed.pr_number)
        except GitHubError as error:
            if error.code == "private_repository" and chosen.private_error is not None:
                # A consent holds, but its token could not be had (say, the App is not set up).
                raise chosen.private_error from None
            if error.code == "private_repository" and chosen.for_installation:
                # The consent was withdrawn, or went out of date, after the request.
                raise GitHubError("consent_required", retryable=False) from None
            raise
        job.private = resolved.is_private
        if resolved.head_sha != claimed.head_sha:
            raise ScoreError("head_moved", retryable=False)
        clones = self.clones
        if job.private:
            if clone_token is None:
                raise GitHubError("consent_required", retryable=False)
            job.clones = clones = self._private_clones(clone_token)
        evidence = await reader.capture_evidence(resolved)
        return await asyncio.wait_for(
            asyncio.to_thread(
                self._scorer,
                resolved,
                evidence,
                as_of=claimed.as_of,
                clones=clones,
            ),
            timeout=JOB_DEADLINE.total_seconds(),
        )

    # ------------------------------------------------------------------ billing

    async def _settle(self, score_id: UUID) -> None:
        """Commit reservations for a score; release them for an abstention or a failure.

        Every request still unsettled is closed here, and each one that has a
        result gets its own inference log under its ``inference_log_id``.
        """
        score, waiting = await self._db(lambda s: _waiting(s, score_id))
        if score.status in ("pending", "running"):
            return
        billable = score.status == "scored"
        for request in waiting:
            if request.charge_status != "reserved":
                outcome = request.charge_status or "unbilled"
                await self._db(lambda s, r=request.id, o=outcome: _mark_settled(s, r, o))
                if score.status in TERMINAL:
                    self._log_inference(request, score)
                continue
            try:
                if billable:
                    await self.billing.commit(
                        request.charge_id,
                        idempotency_key=f"{request.id}:commit",
                        model_version=score.model_version,
                    )
                    outcome = "committed"
                else:
                    await self.billing.release(
                        request.charge_id,
                        idempotency_key=f"{request.id}:release",
                        reason=score.error_code or "abstained",
                    )
                    outcome = "released"
            except UsageChargeError as error:
                logger.error(
                    "rework risk: settling a usage charge failed",
                    extra={"charge_id": request.charge_id, "error": error.error},
                )
                outcome = "settle_failed"
            await self._db(lambda s, r=request.id, o=outcome: _mark_settled(s, r, o))
            if score.status in TERMINAL:
                self._log_inference(request, score)
            if outcome == "committed" and request.training_grant_id is not None:
                await self._contribute(request.training_grant_id, score)

    async def _contribute(self, grant_id: UUID, score: ReworkRiskScore) -> None:
        """Remember a free score's PR for training. Never fails the score."""
        try:
            await self.training.contribute(
                grant_id, score.pr_number, score.head_sha, (score.result or {}).get("base_sha")
            )
        except Exception as error:  # noqa: BLE001 - the score is already done and billed
            logger.error("rework training: recording a PR failed: %s", type(error).__name__)

    def _log_inference(self, request: ReworkRiskScoreRequest, score: ReworkRiskScore) -> None:
        self._logger.log_inference(
            api_token_id=request.api_key_id
            or f"github_installation:{request.github_installation_id}",
            model_name=MODEL_ID,
            model_version=score.model_version,
            input_payload={
                "repo": score.repo,
                "pr_number": score.pr_number,
                "head_sha": score.head_sha,
            },
            output_payload=score.result,
            trace_metadata={
                "model_id": MODEL_ID,
                "score_id": str(score.id),
                "latency_ms": score.latency_ms,
                "provider_cost_usd": score.provider_cost_usd,
            },
            inference_log_id=request.id,
        )


# ---------------------------------------------------------------------- database steps


def _get_or_create_score(
    session: Session, repo: str, pr_number: int, head_sha: str, model_version: str
) -> ReworkRiskScore:
    """Return the revision's shared row. Two requests racing to create it end with one."""
    revision = {
        "repo": repo,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "model_version": model_version,
    }
    found = session.query(ReworkRiskScore).filter_by(**revision).first()
    if found is not None:
        return found
    session.add(ReworkRiskScore(**revision, status="pending", attempts=0, as_of=_now()))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
    return session.query(ReworkRiskScore).filter_by(**revision).one()


def _add_request(
    session: Session,
    request_id: UUID,
    score_id: UUID,
    caller: Caller,
    charge: dict[str, Any],
    consent_id: UUID | None = None,
    training_grant_id: UUID | None = None,
) -> str:
    owner = charge.get("status") == "reserved" and not charge.get("deduplicated")
    session.add(
        ReworkRiskScoreRequest(
            id=request_id,
            score_id=score_id,
            api_key_id=caller.api_key_id,
            github_installation_id=caller.github_installation_id,
            user_id=caller.user_id,
            charge_id=str(charge["id"]) if owner else None,
            charge_status="reserved" if owner else "not_owner",
            consent_id=consent_id,
            training_grant_id=training_grant_id,
        )
    )
    # A retryable failure runs again for a new request.
    session.execute(
        update(ReworkRiskScore)
        .where(
            ReworkRiskScore.id == score_id,
            ReworkRiskScore.status == "failed",
            ReworkRiskScore.retryable.is_(True),
        )
        .values(status="pending", updated_at=_now())
    )
    session.commit()
    return session.get(ReworkRiskScore, score_id, populate_existing=True).status


def _claim(session: Session, score_id: UUID) -> ReworkRiskScore | None:
    """Move one score to running, unless another worker holds a live claim."""
    now = _now()
    claimed = session.execute(
        update(ReworkRiskScore)
        .where(
            ReworkRiskScore.id == score_id,
            or_(
                ReworkRiskScore.status == "pending",
                and_(
                    ReworkRiskScore.status == "running",
                    ReworkRiskScore.started_at < now - JOB_DEADLINE,
                ),
            ),
        )
        .values(
            status="running",
            started_at=now,
            attempts=ReworkRiskScore.attempts + 1,
            error_code=None,
            retryable=None,
            updated_at=now,
        )
        .returning(ReworkRiskScore.id)
    ).first()
    session.commit()
    if claimed is None:
        return None
    row = session.get(ReworkRiskScore, score_id, populate_existing=True)
    session.expunge(row)
    return row


def _fail(session: Session, score_id: UUID, code: str, retryable: bool) -> None:
    session.execute(
        update(ReworkRiskScore)
        .where(ReworkRiskScore.id == score_id)
        .values(
            status="failed",
            error_code=code,
            retryable=retryable,
            finished_at=_now(),
            updated_at=_now(),
        )
    )
    session.commit()


def _finish(session: Session, score_id: UUID, outcome: Any, latency_ms: int) -> None:
    session.execute(
        update(ReworkRiskScore)
        .where(ReworkRiskScore.id == score_id)
        .values(
            status=outcome.result["score_status"],
            result=outcome.result,
            provider_cost_usd=outcome.provider_cost_usd,
            latency_ms=latency_ms,
            finished_at=_now(),
            updated_at=_now(),
        )
    )
    session.commit()


def _waiting(
    session: Session, score_id: UUID
) -> tuple[ReworkRiskScore, list[ReworkRiskScoreRequest]]:
    score = session.get(ReworkRiskScore, score_id)
    waiting = (
        session.query(ReworkRiskScoreRequest)
        .filter(
            ReworkRiskScoreRequest.score_id == score_id,
            ReworkRiskScoreRequest.settled_at.is_(None),
        )
        .all()
    )
    for row in (score, *waiting):
        session.expunge(row)
    return score, waiting


def _mark_settled(session: Session, request_id: UUID, outcome: str) -> None:
    session.execute(
        update(ReworkRiskScoreRequest)
        .where(
            ReworkRiskScoreRequest.id == request_id,
            ReworkRiskScoreRequest.settled_at.is_(None),
        )
        .values(charge_status=outcome, settled_at=_now())
    )
    session.commit()


def _verify_consent(
    session: Session,
    consent_id: UUID,
    installation_id: int,
    repo: str,
    claimed_version: str | None,
) -> None:
    """Raise ``ConsentError`` unless the stored record allows this read.

    ``claimed_version`` None means the record's own version: the worker checks
    that it is still current, the website's claim having been checked already.
    """
    row = session.get(ReworkRiskConsent, consent_id)
    # Another installation's record is reported as unknown, like one that does not exist.
    if row is None or row.github_installation_id != installation_id:
        raise ConsentError("unknown")
    if row.withdrawn_at is not None:
        raise ConsentError("withdrawn")
    when = row.consented_at
    if when.tzinfo is None:  # SQLite drops the zone; the column is UTC
        when = when.replace(tzinfo=timezone.utc)
    check_consent_record(
        {
            "who": row.consented_by,
            "repo": row.repo,
            "when": when.isoformat(),
            "disclosure_version": row.disclosure_version,
        },
        repo,
        claimed_version=row.disclosure_version if claimed_version is None else claimed_version,
    )


def _consent_body(row: ReworkRiskConsent) -> dict[str, Any]:
    def stamp(value: datetime | None) -> str | None:
        if value is None:
            return None
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()

    return {
        "consent_id": str(row.id),
        "installation_id": row.github_installation_id,
        "repo": row.repo,
        "disclosure_version": row.disclosure_version,
        "consented_at": stamp(row.consented_at),
        "withdrawn_at": stamp(row.withdrawn_at),
    }


def _waiting_callers(session: Session, score_id: UUID) -> list[tuple[int | None, Any, Any]]:
    """Return (installation, consent, API key) for each unsettled request, oldest first."""
    rows = (
        session.query(
            ReworkRiskScoreRequest.github_installation_id,
            ReworkRiskScoreRequest.consent_id,
            ReworkRiskScoreRequest.api_key_id,
        )
        .filter(
            ReworkRiskScoreRequest.score_id == score_id,
            ReworkRiskScoreRequest.settled_at.is_(None),
        )
        .order_by(ReworkRiskScoreRequest.created_at)
        .all()
    )
    return [tuple(row) for row in rows]


_service: ReworkRiskService | None = None


def get_rework_risk_service() -> ReworkRiskService:
    """Return the process-wide service, which owns the score queue."""
    global _service
    if _service is None:
        _service = ReworkRiskService()
    return _service
