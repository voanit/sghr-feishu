"""区分面试轮次候选人邮件用途

Revision ID: 0041
Revises: 0040
Create Date: 2026-09-24
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "interview_rounds",
        sa.Column("candidate_email_kind", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("interview_rounds", "candidate_email_kind")
