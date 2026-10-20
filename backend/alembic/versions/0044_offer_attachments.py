"""Add per-offer email attachment metadata.

Revision ID: 0044
Revises: 0043
Create Date: 2026-10-20
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("offers", sa.Column("attachment_storage_key", sa.String(512), nullable=True))
    op.add_column("offers", sa.Column("attachment_file_name", sa.String(512), nullable=True))
    op.add_column("offers", sa.Column("attachment_content_type", sa.String(128), nullable=True))
    op.add_column("offers", sa.Column("attachment_size", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("offers", "attachment_size")
    op.drop_column("offers", "attachment_content_type")
    op.drop_column("offers", "attachment_file_name")
    op.drop_column("offers", "attachment_storage_key")
