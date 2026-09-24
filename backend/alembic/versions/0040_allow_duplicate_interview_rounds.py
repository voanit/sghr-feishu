"""允许候选人同岗位同阶段创建多个面试轮次

Revision ID: 0040
Revises: 0039
Create Date: 2026-09-24
"""
from __future__ import annotations

from alembic import op

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        "uq_round_cand_job_stage",
        "interview_rounds",
        type_="unique",
    )


def downgrade() -> None:
    op.create_unique_constraint(
        "uq_round_cand_job_stage",
        "interview_rounds",
        ["candidate_id", "job_id", "stage"],
    )
