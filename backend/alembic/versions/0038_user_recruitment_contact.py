"""按用户保存招聘联系人姓名和电话

Revision ID: 0038
Revises: 0037
Create Date: 2026-09-23
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("contact_name", sa.String(length=64), nullable=True))
    op.add_column("users", sa.Column("contact_phone", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "contact_phone")
    op.drop_column("users", "contact_name")
