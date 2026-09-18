"""为 MCP 个人令牌增加可查看的加密存储

Revision ID: 0035
Revises: 0034
Create Date: 2026-09-17
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "mcp_personal_tokens",
        sa.Column("token_encrypted", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("mcp_personal_tokens", "token_encrypted")
