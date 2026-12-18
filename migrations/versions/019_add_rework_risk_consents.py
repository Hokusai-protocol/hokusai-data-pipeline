"""record private-repo consent for rework risk scoring

A score request for a private repo names the consent that allowed it (HOK-3734).

Revision ID: 019
Revises: 018
Create Date: 2026-12-18
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "019"
down_revision = "018"
branch_labels = None
depends_on = None

REQUESTS = "rework_risk_score_requests"
CONSENT_FK = "fk_rework_risk_score_requests_consent_id"


def upgrade() -> None:
    op.create_table(
        "rework_risk_consents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("github_installation_id", sa.BigInteger(), nullable=False),
        sa.Column("repo", sa.String(140), nullable=False),
        sa.Column("disclosure_version", sa.String(32), nullable=False),
        sa.Column("consented_by", sa.String(255), nullable=False),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_rework_risk_consents_github_installation_id",
        "rework_risk_consents",
        ["github_installation_id"],
    )
    op.add_column(REQUESTS, sa.Column("consent_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(CONSENT_FK, REQUESTS, "rework_risk_consents", ["consent_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint(CONSENT_FK, REQUESTS, type_="foreignkey")
    op.drop_column(REQUESTS, "consent_id")
    op.drop_index("ix_rework_risk_consents_github_installation_id", "rework_risk_consents")
    op.drop_table("rework_risk_consents")
