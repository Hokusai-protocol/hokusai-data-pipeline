"""let a GitHub App installation ask for a rework risk score

A score request belongs to an API key or to an installation, never both.

Revision ID: 018
Revises: 017
Create Date: 2026-12-16
"""

import sqlalchemy as sa
from alembic import op

revision = "018"
down_revision = "017"
branch_labels = None
depends_on = None

TABLE = "rework_risk_score_requests"
CALLER_CHECK = "ck_rework_risk_score_requests_one_caller"
INSTALLATION_INDEX = "ix_rework_risk_score_requests_github_installation_id"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("github_installation_id", sa.BigInteger(), nullable=True))
    op.alter_column(TABLE, "api_key_id", existing_type=sa.String(255), nullable=True)
    op.create_check_constraint(
        CALLER_CHECK, TABLE, "(api_key_id IS NULL) <> (github_installation_id IS NULL)"
    )
    op.create_index(INSTALLATION_INDEX, TABLE, ["github_installation_id"])


def downgrade() -> None:
    op.drop_index(INSTALLATION_INDEX, TABLE)
    op.drop_constraint(CALLER_CHECK, TABLE, type_="check")
    # Keep installation requests so their charges can still be reconciled.
    op.execute(
        f"UPDATE {TABLE} SET api_key_id = 'github_installation:' || github_installation_id "  # noqa: S608
        "WHERE api_key_id IS NULL"
    )
    op.alter_column(TABLE, "api_key_id", existing_type=sa.String(255), nullable=False)
    op.drop_column(TABLE, "github_installation_id")
