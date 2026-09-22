"""保存简历邮件接收时间与来源邮箱快照

Revision ID: 0037
Revises: 0036
Create Date: 2026-09-22
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "resumes",
        sa.Column("received_at", sa.DateTime(), nullable=True, comment="邮件接收时间"),
    )
    op.add_column(
        "resumes",
        sa.Column(
            "source_email",
            sa.String(length=256),
            nullable=True,
            comment="接收邮箱地址快照",
        ),
    )
    op.create_index("ix_resumes_received_at", "resumes", ["received_at"])


def downgrade() -> None:
    op.drop_index("ix_resumes_received_at", table_name="resumes")
    op.drop_column("resumes", "source_email")
    op.drop_column("resumes", "received_at")
