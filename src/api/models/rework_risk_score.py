"""Rework Risk live scores and the requests that asked for them (HOK-3643).

A score is shared: one row per repository, PR, pinned head and model version,
whoever asked. A request is per caller: the API key or GitHub App installation
that asked, and the usage charge that bills them. Keeping the two apart lets the App and the API
reuse one provider read while each caller is authorized and charged on its own.

Rows hold identifiers, statuses and the allowlisted result only: no PR text.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .db_base import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Postgres in production; the generic types keep the tables usable in SQLite tests.
_JSON = JSON().with_variant(JSONB(), "postgresql")


class ReworkRiskScore(Base):
    """One revision's shared score, whoever asked for it."""

    __tablename__ = "rework_risk_scores"
    __table_args__ = (
        UniqueConstraint(
            "repo", "pr_number", "head_sha", "model_version", name="uq_rework_risk_scores_revision"
        ),
    )

    id: Mapped[str] = mapped_column(Uuid, primary_key=True, default=uuid4)
    repo: Mapped[str] = mapped_column(String(140), nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    model_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # pending -> running -> scored | abstained | failed. A retryable failure may run again.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retryable: Mapped[bool | None] = mapped_column(nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    result: Mapped[dict | None] = mapped_column(_JSON, nullable=True)
    provider_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )


class ReworkRiskScoreRequest(Base):
    """One caller's request for a score, and the usage charge that bills it."""

    __tablename__ = "rework_risk_score_requests"
    __table_args__ = (
        CheckConstraint(
            "(api_key_id IS NULL) <> (github_installation_id IS NULL)",
            name="ck_rework_risk_score_requests_one_caller",
        ),
    )

    # Also the inference_log_id returned to the caller.
    id: Mapped[str] = mapped_column(Uuid, primary_key=True, default=uuid4)
    score_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("rework_risk_scores.id"), nullable=False, index=True
    )
    # Exactly one of these two says who asked.
    api_key_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    github_installation_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, index=True
    )
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    charge_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # reserved | committed | released | not_owner | unbilled | settle_failed
    charge_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The consent that allowed a private read (HOK-3734). The worker checks it again.
    consent_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("rework_risk_consents.id"), nullable=True
    )
    # The training grant this free score was given for (HOK-3646).
    training_grant_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("rework_training_grants.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReworkRiskConsent(Base):
    """A private repo's consent to scoring, recorded by the website (HOK-3734).

    An admin of the repo agreed to one version of the disclosure (who reads the
    PR and what Hokusai keeps). A score request for a private repo names one of
    these; the API checks it names the same installation and repo and the current
    disclosure before it reads anything from GitHub. Withdrawing keeps the row,
    so past scores stay explained, and stops new reads.
    """

    __tablename__ = "rework_risk_consents"

    id: Mapped[str] = mapped_column(Uuid, primary_key=True, default=uuid4)
    github_installation_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    repo: Mapped[str] = mapped_column(String(140), nullable=False)
    disclosure_version: Mapped[str] = mapped_column(String(32), nullable=False)
    # Who agreed, as the website names them (a GitHub login or its own user id).
    consented_by: Mapped[str] = mapped_column(String(255), nullable=False)
    consented_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )


class ReworkTrainingGrant(Base):
    """One repo's agreement to train on its PRs in exchange for free scores (HOK-3646).

    Separate from ``ReworkRiskConsent``: agreeing to a score is not agreeing to
    training. Withdrawing keeps the row, as the record of what was agreed and
    when it ended. PRs no training run used are then deleted.
    """

    __tablename__ = "rework_training_grants"
    __table_args__ = (
        # A repo has one grant in force at a time.
        Index(
            "uq_rework_training_grants_active",
            "github_installation_id",
            "repo",
            unique=True,
            postgresql_where=text("withdrawn_at IS NULL"),
            sqlite_where=text("withdrawn_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(Uuid, primary_key=True, default=uuid4)
    github_installation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    repo: Mapped[str] = mapped_column(String(140), nullable=False)  # lowercased
    terms_version: Mapped[str] = mapped_column(String(32), nullable=False)
    granted_by: Mapped[str] = mapped_column(String(255), nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )


class ReworkTrainingContribution(Base):
    """A scored PR that a grant lets us learn from. Identifiers only, never text.

    ``waiting`` until 30 days after the merge, then ``stored`` (its text, without
    secrets, is in the training bucket under this row's id) or ``dropped``.
    """

    __tablename__ = "rework_training_contributions"
    __table_args__ = (
        UniqueConstraint("grant_id", "pr_number", name="uq_rework_training_contributions_pr"),
        Index("ix_rework_training_contributions_due", "status", "next_check_at"),
    )

    id: Mapped[str] = mapped_column(Uuid, primary_key=True, default=uuid4)
    grant_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("rework_training_grants.id"), nullable=False
    )
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    # The last commit scored. Only a PR merged at this commit is used.
    head_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    base_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="waiting")
    drop_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    stored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReworkTrainingUse(Base):
    """A training run that used a contributed PR. A PR with no use is deleted on withdrawal."""

    __tablename__ = "rework_training_uses"

    contribution_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("rework_training_contributions.id"), primary_key=True
    )
    run_id: Mapped[str] = mapped_column(String(128), primary_key=True, index=True)
    used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
