"""真人面试候选人邮件草稿。"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models import (
    Candidate,
    InterviewRound,
    Job,
    JobOwner,
    JobOwnerLink,
    SMTPAccount,
)
from app.services.email_templates import (
    interview_schedule_kind,
    recruitment_contact_values,
    render_template,
)

_STAGE_LABELS = {"initial": "初试", "second": "复试", "final": "终试"}


def prepare_candidate_email_draft(
    db: Session,
    round_row: InterviewRound,
    *,
    candidate: Candidate | None = None,
    job: Job | None = None,
) -> None:
    """按当前排期和岗位面试官生成快照，后续发送只使用 HR 确认后的快照。"""
    candidate = candidate or db.get(Candidate, round_row.candidate_id)
    job = job or db.get(Job, round_row.job_id)
    if candidate is None or job is None:
        raise ValueError("候选人或岗位不存在")
    if round_row.scheduled_at is None or round_row.scheduled_end_at is None:
        raise ValueError("面试开始和结束时间不能为空")

    titles = db.scalars(
        select(JobOwner.title)
        .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
        .where(
            JobOwnerLink.job_id == job.id,
            JobOwner.tenant_id == round_row.tenant_id,
            JobOwner.title.is_not(None),
        )
        .order_by(JobOwner.created_at.asc())
    ).all()
    interviewer_title = "、".join(
        dict.fromkeys(title.strip() for title in titles if title and title.strip())
    )
    smtp = db.scalars(
        select(SMTPAccount).where(
            SMTPAccount.tenant_id == round_row.tenant_id,
            SMTPAccount.is_enabled.is_(True),
        )
    ).first()
    sender_name = (smtp.from_name if smtp else None) or "拾光伴学招聘团队"
    duration_minutes = max(
        1,
        round((round_row.scheduled_end_at - round_row.scheduled_at).total_seconds() / 60),
    )
    rendered = render_template(
        db,
        round_row.tenant_id,
        interview_schedule_kind(round_row.stage),
        {
            "candidate_name": candidate.name,
            "job_title": job.title,
            "interview_stage": _STAGE_LABELS.get(round_row.stage, round_row.stage),
            "start_time": round_row.scheduled_at.strftime("%Y-%m-%d %H:%M"),
            "end_time": round_row.scheduled_end_at.strftime("%Y-%m-%d %H:%M"),
            "location": round_row.location or "线上面试",
            "meeting_url": round_row.meeting_url or "无",
            "meeting_no": round_row.meeting_no or "—",
            "duration": f"{duration_minutes}分钟",
            "interview_method": "线上" if round_row.meeting_url else "线下",
            "interviewer_title": interviewer_title,
            "sender_name": sender_name,
            **recruitment_contact_values(
                db,
                tenant_id=round_row.tenant_id,
                created_by=round_row.created_by,
                fallback_name=sender_name,
            ),
        },
    )
    round_row.notify_email = (round_row.notify_email or candidate.display_email or "").strip() or None
    round_row.candidate_email_subject = rendered.subject
    round_row.candidate_email_text = rendered.text
    round_row.candidate_email_html = rendered.html
    round_row.candidate_email_status = "draft"
    round_row.candidate_email_error = None
