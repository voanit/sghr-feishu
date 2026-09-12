"""企业微信内部招聘协作基础

Revision ID: 0032
Revises: 0031
Create Date: 2026-09-11

新增租户级企微自建应用配置、系统用户企微成员绑定、内部面试群目录和发送记录。
候选人不会成为企微联系人、群成员或日程参与人；企微侧只携带候选人摘要与简历。
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("wecom_userid", sa.String(128), nullable=True))
    op.create_index("ix_users_wecom_userid", "users", ["wecom_userid"])
    op.create_unique_constraint(
        "uq_users_tenant_wecom_userid", "users", ["tenant_id", "wecom_userid"]
    )

    op.create_table(
        "wecom_integration_configs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("corp_id", sa.String(128), nullable=False),
        sa.Column("agent_id", sa.String(64), nullable=False),
        sa.Column("secret_encrypted", sa.Text(), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_tested_at", sa.DateTime(), nullable=True),
        sa.Column("last_status", sa.String(32), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", name="uq_wecom_integration_configs_tenant_id"),
    )

    op.create_table(
        "wecom_internal_groups",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False, server_default="webhook"),
        sa.Column("webhook_url_encrypted", sa.Text(), nullable=True),
        sa.Column("external_chat_id_encrypted", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_tested_at", sa.DateTime(), nullable=True),
        sa.Column("last_status", sa.String(32), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "name", name="uq_wecom_groups_tenant_name"),
    )
    op.create_index(
        "ix_wecom_internal_groups_tenant_id", "wecom_internal_groups", ["tenant_id"]
    )

    op.create_table(
        "wecom_send_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column(
            "candidate_id",
            sa.String(36),
            sa.ForeignKey("candidates.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "resume_id",
            sa.String(36),
            sa.ForeignKey("resumes.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "job_id",
            sa.String(36),
            sa.ForeignKey("jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "group_id",
            sa.String(36),
            sa.ForeignKey("wecom_internal_groups.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("external_reference_encrypted", sa.Text(), nullable=True),
        sa.Column("payload_summary", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "tenant_id",
            "action",
            "idempotency_key",
            name="uq_wecom_send_records_idempotency",
        ),
    )
    for column in (
        "tenant_id",
        "action",
        "status",
        "candidate_id",
        "resume_id",
        "job_id",
        "group_id",
        "created_at",
    ):
        op.create_index(
            f"ix_wecom_send_records_{column}", "wecom_send_records", [column]
        )


def downgrade() -> None:
    op.drop_table("wecom_send_records")
    op.drop_table("wecom_internal_groups")
    op.drop_table("wecom_integration_configs")
    op.drop_constraint("uq_users_tenant_wecom_userid", "users", type_="unique")
    op.drop_index("ix_users_wecom_userid", table_name="users")
    op.drop_column("users", "wecom_userid")
