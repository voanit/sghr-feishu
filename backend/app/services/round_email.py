"""真人面试候选人邮件草稿。"""
from __future__ import annotations

import html
from datetime import UTC
from zoneinfo import ZoneInfo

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
            SMTPAccount.created_by == round_row.created_by,
            SMTPAccount.is_enabled.is_(True),
        )
    ).first()
    sender_name = (smtp.from_name if smtp else None) or "拾光伴学招聘团队"
    duration_minutes = max(
        1,
        round((round_row.scheduled_end_at - round_row.scheduled_at).total_seconds() / 60),
    )
    # 排期按 naive UTC 存储，候选人邮件统一转为北京时间，避免比页面早 8 小时。
    interview_timezone = ZoneInfo("Asia/Shanghai")
    start_time = round_row.scheduled_at.replace(tzinfo=UTC).astimezone(interview_timezone)
    end_time = round_row.scheduled_end_at.replace(tzinfo=UTC).astimezone(interview_timezone)
    method = round_row.interview_method or ("online" if round_row.meeting_url else "offline")
    rendered = render_template(
        db,
        round_row.tenant_id,
        interview_schedule_kind(round_row.stage, method),
        {
            "candidate_name": candidate.name,
            "job_title": job.title,
            "interview_stage": _STAGE_LABELS.get(round_row.stage, round_row.stage),
            "start_time": start_time.strftime("%Y-%m-%d %H:%M"),
            "end_time": end_time.strftime("%Y-%m-%d %H:%M"),
            "location": round_row.location or (
                "北京海淀区海龙大厦H座1426" if method == "offline" else "线上面试"
            ),
            "meeting_url": round_row.meeting_url or "无",
            "meeting_no": round_row.meeting_no or "—",
            "duration": f"{duration_minutes}分钟",
            "interview_method": "线下" if method == "offline" else "线上",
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
    round_row.candidate_email_kind = "schedule"
    round_row.candidate_email_status = "draft"
    round_row.candidate_email_error = None


def prepare_candidate_cancellation_email_draft(
    db: Session,
    round_row: InterviewRound,
    *,
    candidate: Candidate | None = None,
    job: Job | None = None,
) -> None:
    """取消面试时只生成候选人邮件草稿，必须由 HR 预览确认后才发送。"""
    candidate = candidate or db.get(Candidate, round_row.candidate_id)
    job = job or db.get(Job, round_row.job_id)
    if candidate is None or job is None:
        raise ValueError("候选人或岗位不存在")
    stage_label = _STAGE_LABELS.get(round_row.stage, round_row.stage)
    smtp = db.scalars(
        select(SMTPAccount).where(
            SMTPAccount.tenant_id == round_row.tenant_id,
            SMTPAccount.created_by == round_row.created_by,
            SMTPAccount.is_enabled.is_(True),
        )
    ).first()
    sender_name = (smtp.from_name if smtp else None) or "拾光伴学招聘团队"
    contact_values = recruitment_contact_values(
        db,
        tenant_id=round_row.tenant_id,
        created_by=round_row.created_by,
        fallback_name=sender_name,
    )
    subject = f"[面试取消] {job.title}"
    text = (
        f"{candidate.name} 您好：\n\n"
        f"原定的「{job.title}」{stage_label}已取消。\n"
        "如需重新安排，HR 会再次与你联系。\n\n"
        f"联系人：{contact_values['contact_name']}\n"
        f"联系电话：{contact_values['contact_phone']}\n\n"
        f"{sender_name}\n"
    )
    escaped_candidate = html.escape(candidate.name, quote=True)
    escaped_job = html.escape(job.title, quote=True)
    escaped_stage = html.escape(stage_label, quote=True)
    escaped_contact = html.escape(contact_values["contact_name"], quote=True)
    escaped_phone = html.escape(contact_values["contact_phone"], quote=True)
    escaped_sender = html.escape(sender_name, quote=True)
    html_text = (
        "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
        "color:#0F1115;line-height:1.75;max-width:680px;font-size:15px'>"
        f"<p>{escaped_candidate} 您好：</p>"
        f"<p>原定的「{escaped_job}」{escaped_stage}已取消。</p>"
        "<p>如需重新安排，HR 会再次与你联系。</p>"
        f"<p>联系人：{escaped_contact}<br>联系电话：{escaped_phone}</p>"
        f"<p style='color:#6B7280'>{escaped_sender}</p></div>"
    )
    round_row.notify_email = (round_row.notify_email or candidate.display_email or "").strip() or None
    round_row.candidate_email_subject = subject
    round_row.candidate_email_text = text
    round_row.candidate_email_html = html_text
    round_row.candidate_email_kind = "cancellation"
    round_row.candidate_email_status = "draft" if round_row.notify_email else "not_requested"
    round_row.candidate_email_error = None
