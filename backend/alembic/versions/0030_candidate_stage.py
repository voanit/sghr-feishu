"""candidates 增加招聘阶段 stage(人工维护的面试/录用进度)

Revision ID: 0030
Revises: 0029
Create Date: 2026-09-10

背景:人才库需要展示并在列表/详情手动设置"面试状态"。该进度是 HR 的人工
判断,与以下既有字段语义独立,不复用、不覆盖:
- ``candidates.status`` — 账号/档案生命周期(active / archived)
- ``interviews.status`` — 单场面试的客观事实(in_progress / done / abandoned)
- ``interview_rounds.status`` — 按岗位轮次的排期状态

取值(8 档,前端展示中文标签):
pending_contact 待沟通 / contacted 已沟通 / scheduled 已约面 /
interviewing 面试中 / passed 已通过 / rejected 已淘汰 /
offer_pending 待入职 / onboarded 已入职

历史行统一回填 ``pending_contact``,不代表真实进度,仅作为初始值。
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "candidates",
        sa.Column(
            "stage",
            sa.String(24),
            nullable=False,
            server_default="pending_contact",
        ),
    )
    op.create_index("ix_candidates_stage", "candidates", ["stage"])


def downgrade() -> None:
    op.drop_index("ix_candidates_stage", table_name="candidates")
    op.drop_column("candidates", "stage")
