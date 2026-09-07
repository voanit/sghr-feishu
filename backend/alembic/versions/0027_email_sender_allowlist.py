"""add sender_allowlist to email_accounts

Revision ID: 0027
Revises: 0026
Create Date: 2026-09-07
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "email_accounts",
        sa.Column("sender_allowlist", sa.Text(), nullable=True,
                   comment="发件人白名单，逗号分隔，支持 @domain 通配"),
    )


def downgrade() -> None:
    op.drop_column("email_accounts", "sender_allowlist")