"""业务邮件模板与面试邀请投递状态

Revision ID: 0033
Revises: 0032
Create Date: 2026-09-15
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_templates",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("subject_template", sa.String(256), nullable=False),
        sa.Column("text_template", sa.Text(), nullable=False),
        sa.Column("html_template", sa.Text(), nullable=True),
        sa.Column("updated_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "kind", name="uq_email_templates_tenant_kind"),
    )
    op.create_index("ix_email_templates_tenant_id", "email_templates", ["tenant_id"])

    op.add_column("interviews", sa.Column("invite_token_encrypted", sa.Text(), nullable=True))
    op.add_column(
        "interviews",
        sa.Column(
            "invite_email_status",
            sa.String(16),
            nullable=False,
            server_default="not_requested",
        ),
    )
    op.add_column("interviews", sa.Column("invite_email_error", sa.Text(), nullable=True))
    op.add_column(
        "interviews",
        sa.Column("invite_email_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "interviews",
        sa.Column("invite_email_last_attempt_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "interviews", sa.Column("invite_email_sent_at", sa.DateTime(), nullable=True)
    )
    op.create_index(
        "ix_interviews_invite_email_status", "interviews", ["invite_email_status"]
    )

    op.add_column("offers", sa.Column("work_location", sa.String(256), nullable=True))
    op.add_column("offers", sa.Column("probation", sa.String(128), nullable=True))
    op.add_column("offers", sa.Column("recipient_email", sa.String(256), nullable=True))
    op.add_column("offers", sa.Column("response_token_hash", sa.String(64), nullable=True))
    op.add_column("offers", sa.Column("response_token_encrypted", sa.Text(), nullable=True))
    op.add_column("offers", sa.Column("response_expires_at", sa.DateTime(), nullable=True))
    op.add_column("offers", sa.Column("offer_letter_sha256", sa.String(64), nullable=True))
    op.add_column("offers", sa.Column("subject_snapshot", sa.String(256), nullable=True))
    op.add_column("offers", sa.Column("text_snapshot", sa.Text(), nullable=True))
    op.add_column("offers", sa.Column("html_snapshot", sa.Text(), nullable=True))
    op.add_column(
        "offers",
        sa.Column(
            "delivery_status",
            sa.String(16),
            nullable=False,
            server_default="not_requested",
        ),
    )
    op.add_column("offers", sa.Column("delivery_error", sa.Text(), nullable=True))
    op.add_column(
        "offers",
        sa.Column("delivery_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "offers", sa.Column("delivery_last_attempt_at", sa.DateTime(), nullable=True)
    )
    op.add_column("offers", sa.Column("response_note", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_offers_response_token_hash", "offers", ["response_token_hash"]
    )
    op.create_index("ix_offers_response_token_hash", "offers", ["response_token_hash"])
    op.create_index("ix_offers_delivery_status", "offers", ["delivery_status"])

    for _name, column in (
        ("scheduled_end_at", sa.Column("scheduled_end_at", sa.DateTime(), nullable=True)),
        ("location", sa.Column("location", sa.String(256), nullable=True)),
        ("notify_email", sa.Column("notify_email", sa.String(256), nullable=True)),
        ("wecom_schedule_id_encrypted", sa.Column("wecom_schedule_id_encrypted", sa.Text(), nullable=True)),
        ("calendar_status", sa.Column("calendar_status", sa.String(16), nullable=False, server_default="not_requested")),
        ("calendar_error", sa.Column("calendar_error", sa.Text(), nullable=True)),
        ("group_notify_status", sa.Column("group_notify_status", sa.String(16), nullable=False, server_default="not_requested")),
        ("group_notify_error", sa.Column("group_notify_error", sa.Text(), nullable=True)),
        ("candidate_email_status", sa.Column("candidate_email_status", sa.String(16), nullable=False, server_default="not_requested")),
        ("candidate_email_error", sa.Column("candidate_email_error", sa.Text(), nullable=True)),
        ("notification_attempts", sa.Column("notification_attempts", sa.Integer(), nullable=False, server_default="0")),
        ("notification_last_attempt_at", sa.Column("notification_last_attempt_at", sa.DateTime(), nullable=True)),
    ):
        op.add_column("interview_rounds", column)
    op.add_column(
        "interview_rounds",
        sa.Column(
            "group_id",
            sa.String(36),
            sa.ForeignKey("wecom_internal_groups.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    for name in (
        "group_id",
        "notification_last_attempt_at",
        "notification_attempts",
        "candidate_email_error",
        "candidate_email_status",
        "group_notify_error",
        "group_notify_status",
        "calendar_error",
        "calendar_status",
        "wecom_schedule_id_encrypted",
        "notify_email",
        "location",
        "scheduled_end_at",
    ):
        op.drop_column("interview_rounds", name)
    op.drop_index("ix_offers_delivery_status", table_name="offers")
    op.drop_index("ix_offers_response_token_hash", table_name="offers")
    op.drop_constraint("uq_offers_response_token_hash", "offers", type_="unique")
    op.drop_column("offers", "response_note")
    op.drop_column("offers", "delivery_last_attempt_at")
    op.drop_column("offers", "delivery_attempts")
    op.drop_column("offers", "delivery_error")
    op.drop_column("offers", "delivery_status")
    op.drop_column("offers", "html_snapshot")
    op.drop_column("offers", "text_snapshot")
    op.drop_column("offers", "subject_snapshot")
    op.drop_column("offers", "offer_letter_sha256")
    op.drop_column("offers", "response_expires_at")
    op.drop_column("offers", "response_token_encrypted")
    op.drop_column("offers", "response_token_hash")
    op.drop_column("offers", "recipient_email")
    op.drop_column("offers", "probation")
    op.drop_column("offers", "work_location")
    op.drop_index("ix_interviews_invite_email_status", table_name="interviews")
    op.drop_column("interviews", "invite_email_sent_at")
    op.drop_column("interviews", "invite_email_last_attempt_at")
    op.drop_column("interviews", "invite_email_attempts")
    op.drop_column("interviews", "invite_email_error")
    op.drop_column("interviews", "invite_email_status")
    op.drop_column("interviews", "invite_token_encrypted")
    op.drop_table("email_templates")
