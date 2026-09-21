"""add initial sync start date to email accounts

Revision ID: 0036
Revises: 0035
Create Date: 2026-09-21
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "email_accounts",
        sa.Column(
            "sync_start_date",
            sa.Date(),
            nullable=True,
            comment="首次同步开始日期，留空表示全量",
        ),
    )
    op.execute(
        "UPDATE email_accounts "
        "SET sync_start_date = CURRENT_DATE - INTERVAL '90 days' "
        "WHERE sync_start_date IS NULL"
    )


def downgrade() -> None:
    op.drop_column("email_accounts", "sync_start_date")
