"""add rework risk live scores and score requests

Revision ID: 017
Revises: 016
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rework_risk_scores",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("repo", sa.String(140), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("head_sha", sa.String(40), nullable=False),
        sa.Column("model_version", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("provider_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "repo", "pr_number", "head_sha", "model_version", name="uq_rework_risk_scores_revision"
        ),
    )
    op.create_table(
        "rework_risk_score_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "score_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("rework_risk_scores.id"),
            nullable=False,
        ),
        sa.Column("api_key_id", sa.String(255), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=True),
        sa.Column("charge_id", sa.String(64), nullable=True),
        sa.Column("charge_status", sa.String(16), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_rework_risk_score_requests_score_id", "rework_risk_score_requests", ["score_id"]
    )
    op.create_index(
        "ix_rework_risk_score_requests_api_key_id", "rework_risk_score_requests", ["api_key_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_rework_risk_score_requests_api_key_id", "rework_risk_score_requests")
    op.drop_index("ix_rework_risk_score_requests_score_id", "rework_risk_score_requests")
    op.drop_table("rework_risk_score_requests")
    op.drop_table("rework_risk_scores")
