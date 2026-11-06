"""Separate manual demands, standard jobs and monthly targets.

Revision ID: 0046
Revises: 0045
"""
from __future__ import annotations

import uuid

import sqlalchemy as sa

from alembic import op

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("is_standard", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("jobs", sa.Column("aliases", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("jobs", sa.Column("demand_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("jobs", sa.Column("merged_into_job_id", sa.String(36), nullable=True))
    # PostgreSQL正式库支持约束变更；SQLite定向验证通过batch重建表。
    with op.batch_alter_table("jobs") as batch:
        batch.create_foreign_key("fk_jobs_merged_into", "jobs", ["merged_into_job_id"], ["id"], ondelete="RESTRICT")
        batch.create_index("ix_jobs_merged_into_job_id", ["merged_into_job_id"])
    op.create_table(
        "job_monthly_targets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False, index=True),
        sa.Column("month", sa.String(7), nullable=False),
        sa.Column("target", sa.Integer(), nullable=False),
        sa.UniqueConstraint("job_id", "month", name="uq_job_monthly_target"),
    )
    # 只有真实的自动建岗版本记录才作为历史来源依据，不按名称或空JD猜测。
    op.execute(sa.text("UPDATE jobs SET is_standard = false WHERE id IN "
                       "(SELECT job_id FROM job_versions WHERE change_kind = 'auto_create_from_resume')"))
    # 历史审计只有入职标记时间，没有岗位证据；保留为待补归属，绝不猜最近简历岗位。
    bind = op.get_bind()
    logs = sa.table("audit_logs", sa.column("id"), sa.column("tenant_id"), sa.column("entity_id"), sa.column("entity_type"),
                    sa.column("action"), sa.column("result"), sa.column("created_at", sa.DateTime()), sa.column("detail", sa.JSON()))
    candidates = sa.table("candidates", sa.column("id"), sa.column("tenant_id"))
    stages = sa.table("interview_stages", sa.column("id"), sa.column("tenant_id"), sa.column("candidate_id"),
                      sa.column("job_id"), sa.column("stage"), sa.column("entered_at", sa.DateTime()), sa.column("result"), sa.column("note"))
    # 审计不级联删除，需跳过已删除候选人；稳定ID保证回退后再升级也不会重复回填。
    history = sa.select(logs).join(candidates, (candidates.c.id == logs.c.entity_id) &
                                   (candidates.c.tenant_id == logs.c.tenant_id)).where(
        logs.c.entity_type == "candidate", logs.c.action == "update_stage", logs.c.result == "success")
    for row in bind.execute(history).mappings():
        detail = row["detail"] or {}
        # 新版审计对应已有明确岗位/日期的流水，不再按审计时间另造一次入职。
        if detail.get("after") != "onboarded" or detail.get("onboard_job_id"):
            continue
        stage_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"freeaihr:historical-onboard:{row['id']}"))
        exists = bind.execute(sa.select(stages.c.id).where(sa.or_(
            stages.c.id == stage_id,
            sa.and_(stages.c.tenant_id == row["tenant_id"], stages.c.candidate_id == row["entity_id"],
                    stages.c.stage == "onboard", stages.c.result == "passed", stages.c.entered_at == row["created_at"]),
        )).limit(1)).first()
        if exists is None:
            bind.execute(stages.insert().values(id=stage_id, tenant_id=row["tenant_id"], candidate_id=row["entity_id"],
                         job_id=None, stage="onboard", entered_at=row["created_at"], result="passed", note="历史入职审计，待HR确认实际岗位"))


def downgrade() -> None:
    op.drop_table("job_monthly_targets")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_index("ix_jobs_merged_into_job_id")
        batch.drop_constraint("fk_jobs_merged_into", type_="foreignkey")
        for name in ("merged_into_job_id", "demand_enabled", "aliases", "is_standard"):
            batch.drop_column(name)
