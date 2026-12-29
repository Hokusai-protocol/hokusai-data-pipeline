"""record training grants and the PRs contributed under them

A repo can get free scores in exchange for training on its PRs (HOK-3646).
Additive only: three new tables and one nullable column. Nothing writes to them
while REWORK_TRAINING_ENABLED is off.

Revision ID: 020
Revises: 019
Create Date: 2026-12-28
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "020"
down_revision = "019"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
REQUESTS = "rework_risk_score_requests"
GRANT_FK = "fk_rework_risk_score_requests_training_grant_id"


def _time(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "rework_training_grants",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("github_installation_id", sa.BigInteger(), nullable=False),
        sa.Column("repo", sa.String(140), nullable=False),
        sa.Column("terms_version", sa.String(32), nullable=False),
        sa.Column("granted_by", sa.String(255), nullable=False),
        _time("granted_at"),
        _time("withdrawn_at", nullable=True),
        _time("created_at"),
    )
    op.create_index(
        "uq_rework_training_grants_active",
        "rework_training_grants",
        ["github_installation_id", "repo"],
        unique=True,
        postgresql_where=sa.text("withdrawn_at IS NULL"),
    )
    op.create_table(
        "rework_training_contributions",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("grant_id", UUID, sa.ForeignKey("rework_training_grants.id"), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("head_sha", sa.String(40), nullable=False),
        sa.Column("base_sha", sa.String(40), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("drop_reason", sa.String(64), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        _time("next_check_at"),
        _time("created_at"),
        _time("stored_at", nullable=True),
        sa.UniqueConstraint("grant_id", "pr_number", name="uq_rework_training_contributions_pr"),
    )
    op.create_index(
        "ix_rework_training_contributions_due",
        "rework_training_contributions",
        ["status", "next_check_at"],
    )
    op.create_table(
        "rework_training_uses",
        sa.Column(
            "contribution_id",
            UUID,
            sa.ForeignKey("rework_training_contributions.id"),
            primary_key=True,
        ),
        sa.Column("run_id", sa.String(128), primary_key=True),
        _time("used_at"),
    )
    op.create_index("ix_rework_training_uses_run_id", "rework_training_uses", ["run_id"])
    op.add_column(REQUESTS, sa.Column("training_grant_id", UUID, nullable=True))
    op.create_foreign_key(
        GRANT_FK, REQUESTS, "rework_training_grants", ["training_grant_id"], ["id"]
    )


def downgrade() -> None:
    op.drop_constraint(GRANT_FK, REQUESTS, type_="foreignkey")
    op.drop_column(REQUESTS, "training_grant_id")
    op.drop_table("rework_training_uses")
    op.drop_table("rework_training_contributions")
    op.drop_table("rework_training_grants")
