"""WorkBuddy 面试日程个人令牌与操作锁

Revision ID: 0034
Revises: 0033
Create Date: 2026-09-16
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mcp_personal_tokens",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.String(36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_mcp_personal_tokens_tenant_id", "mcp_personal_tokens", ["tenant_id"]
    )
    op.create_index(
        "ix_mcp_personal_tokens_user_id", "mcp_personal_tokens", ["user_id"]
    )
    op.add_column(
        "interview_rounds", sa.Column("calendar_source", sa.String(16), nullable=True)
    )
    op.add_column(
        "interview_rounds",
        sa.Column("calendar_operation_id", sa.String(36), nullable=True),
    )
    op.add_column(
        "interview_rounds",
        sa.Column("calendar_operation_started_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_interview_rounds_calendar_operation_id",
        "interview_rounds",
        ["calendar_operation_id"],
    )
    # 已存在的日程均由旧自建应用创建，保留来源后才能安全区分后续处理链路。
    op.execute(
        "UPDATE interview_rounds SET calendar_source = 'legacy_app' "
        "WHERE wecom_schedule_id_encrypted IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_index("ix_interview_rounds_calendar_operation_id", table_name="interview_rounds")
    op.drop_column("interview_rounds", "calendar_operation_started_at")
    op.drop_column("interview_rounds", "calendar_operation_id")
    op.drop_column("interview_rounds", "calendar_source")
    op.drop_index("ix_mcp_personal_tokens_user_id", table_name="mcp_personal_tokens")
    op.drop_index("ix_mcp_personal_tokens_tenant_id", table_name="mcp_personal_tokens")
    op.drop_table("mcp_personal_tokens")
