"""面试官职务、日程参与人和候选人邮件快照

Revision ID: 0039
Revises: 0038
Create Date: 2026-09-23
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("job_owners", sa.Column("title", sa.String(length=128), nullable=True))
    op.add_column("interview_rounds", sa.Column("calendar_attendee_emails", sa.JSON(), nullable=True))
    op.add_column("interview_rounds", sa.Column("candidate_email_subject", sa.String(length=256), nullable=True))
    op.add_column("interview_rounds", sa.Column("candidate_email_text", sa.Text(), nullable=True))
    op.add_column("interview_rounds", sa.Column("candidate_email_html", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("interview_rounds", "candidate_email_html")
    op.drop_column("interview_rounds", "candidate_email_text")
    op.drop_column("interview_rounds", "candidate_email_subject")
    op.drop_column("interview_rounds", "calendar_attendee_emails")
    op.drop_column("job_owners", "title")
