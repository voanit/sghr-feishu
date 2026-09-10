"""add recruitment flow: job_owners, interview_rounds, stages, offers, schedules

Revision ID: 0028
Revises: 0027
Create Date: 2026-09-08
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ---- jobs 加面试轮次配置 ----
    op.add_column("jobs", sa.Column("interview_rounds", sa.JSON(), nullable=True))

    # ---- interviews 加所属面试阶段 ----
    op.add_column(
        "interviews", sa.Column("stage", sa.String(16), nullable=True)
    )

    # ---- 需求人 ----
    op.create_table(
        "job_owners",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("wecom_userid", sa.String(128), nullable=True),
        sa.Column("email", sa.String(256), nullable=True),
        sa.Column("phone", sa.String(64), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    # ---- 岗位↔需求人多对多 ----
    op.create_table(
        "job_owner_links",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("job_owners.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("job_id", "owner_id", name="uq_job_owner_link"),
    )

    # ---- 面试轮次 ----
    op.create_table(
        "interview_rounds",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("candidate_id", sa.String(36), sa.ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("interview_id", sa.String(36), sa.ForeignKey("interviews.id", ondelete="SET NULL"), nullable=True),
        sa.Column("stage", sa.String(16), nullable=False, server_default="initial"),
        sa.Column("round_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending", index=True),
        sa.Column("scheduled_at", sa.DateTime(), nullable=True),
        sa.Column("meeting_url", sa.String(512), nullable=True),
        sa.Column("meeting_no", sa.String(64), nullable=True),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("candidate_id", "job_id", "stage", name="uq_round_cand_job_stage"),
    )

    # ---- 环节流水 ----
    op.create_table(
        "interview_stages",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("candidate_id", sa.String(36), sa.ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=True),
        sa.Column("stage", sa.String(16), nullable=False, index=True),
        sa.Column("entered_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("exited_at", sa.DateTime(), nullable=True),
        sa.Column("result", sa.String(16), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    # ---- Offer ----
    op.create_table(
        "offers",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("candidate_id", sa.String(36), sa.ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("round_id", sa.String(36), sa.ForeignKey("interview_rounds.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("salary", sa.String(128), nullable=True),
        sa.Column("pay_date", sa.DateTime(), nullable=True),
        sa.Column("offer_letter_storage_key", sa.String(512), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("responded_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    # ---- 面试日程/会议占位 ----
    op.create_table(
        "interview_schedules",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("interview_id", sa.String(36), sa.ForeignKey("interviews.id", ondelete="CASCADE"), nullable=True),
        sa.Column("round_id", sa.String(36), sa.ForeignKey("interview_rounds.id", ondelete="CASCADE"), nullable=True),
        sa.Column("scheduled_at", sa.DateTime(), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False, server_default="manual"),
        sa.Column("external_id", sa.String(256), nullable=True),
        sa.Column("location", sa.String(256), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="scheduled"),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("interview_schedules")
    op.drop_table("offers")
    op.drop_table("interview_stages")
    op.drop_table("interview_rounds")
    op.drop_table("job_owner_links")
    op.drop_table("job_owners")
    op.drop_column("interviews", "stage")
    op.drop_column("jobs", "interview_rounds")