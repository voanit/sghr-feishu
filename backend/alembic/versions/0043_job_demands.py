"""Add recruitment demand metadata to jobs.

Revision ID: 0043
Revises: 0042
Create Date: 2026-10-20
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 既有岗位不猜测需求人数，保留原岗位 ID 和全部招聘关联。
    op.add_column("jobs", sa.Column("required_headcount", sa.Integer(), nullable=True))
    op.add_column(
        "jobs", sa.Column("salary_range", sa.String(128), nullable=False, server_default="")
    )
    op.add_column(
        "jobs", sa.Column("demand_note", sa.Text(), nullable=False, server_default="")
    )


def downgrade() -> None:
    op.drop_column("jobs", "demand_note")
    op.drop_column("jobs", "salary_range")
    op.drop_column("jobs", "required_headcount")
