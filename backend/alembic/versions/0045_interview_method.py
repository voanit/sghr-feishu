"""Persist the explicitly selected interview method.

Revision ID: 0045
Revises: 0044
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 历史记录保留空值，由既有会议链接规则读取，不批量重写历史排期。
    op.add_column("interview_rounds", sa.Column("interview_method", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("interview_rounds", "interview_method")
