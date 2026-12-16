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
    Integer,
    String,
    UniqueConstraint,
    Uuid,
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
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
