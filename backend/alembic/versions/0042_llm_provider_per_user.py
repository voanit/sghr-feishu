"""LLM and SMTP configurations belong to the creating user.

Revision ID: 0042
Revises: 0041
Create Date: 2026-10-16

Existing rows already carry ``created_by``.  They stay owned by that user; no
tenant-level configuration is copied to other users.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_llm_providers_tenant_active", table_name="llm_providers")
    op.create_index(
        "uq_llm_providers_user_active",
        "llm_providers",
        ["tenant_id", "created_by"],
        unique=True,
        postgresql_where=sa.text("is_active = true AND created_by IS NOT NULL"),
    )
    # 0012 使用 ``unique=True, index=True`` 创建的是唯一索引，而不是约束；
    # 两种历史数据库形态都要移除，才能允许同租户不同用户各自保存 SMTP。
    op.execute("DROP INDEX IF EXISTS ix_smtp_accounts_tenant_id")
    op.execute(
        "ALTER TABLE smtp_accounts DROP CONSTRAINT IF EXISTS smtp_accounts_tenant_id_key"
    )
    op.create_unique_constraint(
        "uq_smtp_accounts_tenant_user",
        "smtp_accounts",
        ["tenant_id", "created_by"],
    )


def downgrade() -> None:
    # 降级前每个租户只保留一条激活配置，避免旧租户级唯一索引创建失败。
    op.execute(
        """
        WITH ranked AS (
            SELECT id,
                   row_number() OVER (
                       PARTITION BY tenant_id
                       ORDER BY updated_at DESC, created_at DESC, id DESC
                   ) AS position
            FROM llm_providers
            WHERE is_active = true
        )
        UPDATE llm_providers
        SET is_active = false
        WHERE id IN (SELECT id FROM ranked WHERE position > 1)
        """
    )
    op.drop_index("uq_llm_providers_user_active", table_name="llm_providers")
    op.create_index(
        "uq_llm_providers_tenant_active",
        "llm_providers",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )
    # 降级前每个租户只保留最近一条 SMTP，满足旧的租户级唯一约束。
    op.execute(
        """
        DELETE FROM smtp_accounts
        WHERE id IN (
            SELECT id
            FROM (
                SELECT id,
                       row_number() OVER (
                           PARTITION BY tenant_id
                           ORDER BY updated_at DESC, created_at DESC, id DESC
                       ) AS position
                FROM smtp_accounts
            ) ranked
            WHERE position > 1
        )
        """
    )
    op.drop_constraint(
        "uq_smtp_accounts_tenant_user", "smtp_accounts", type_="unique"
    )
    op.create_index("ix_smtp_accounts_tenant_id", "smtp_accounts", ["tenant_id"], unique=True)
