"""真人面试排期的候选人邮件、内部群通知和历史日程取消。"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.api.smtp import _account_to_config, get_active_account
from app.domain.models import (
    Candidate,
    InterviewRound,
    Job,
    JobOwner,
    JobOwnerLink,
    WeComIntegrationConfig,
    WeComInternalGroup,
)
from app.infra.crypto import decrypt
from app.infra.db import SessionLocal
from app.integrations.email.smtp_sender import SMTPSendError, send_email
from app.integrations.wecom import (
    WeComAPIConfig,
    WeComError,
    delete_schedule,
    send_webhook_markdown,
)
from app.workers.celery_app import celery_app


@celery_app.task(name="app.workers.tasks.round_notification.notify_interview_round")
def notify_interview_round(round_id: str, action: str = "schedule") -> dict[str, Any]:
    db = SessionLocal()
    try:
        round_row = db.get(InterviewRound, round_id)
        if round_row is None:
            return {"ok": False, "reason": "not_found"}
        candidate = db.get(Candidate, round_row.candidate_id)
        job = db.get(Job, round_row.job_id)
        if not candidate or not job:
            return {"ok": False, "reason": "missing_relations"}
        if action != "cancel" and round_row.status == "cancelled":
            return {"ok": False, "reason": "round_cancelled"}
        round_row.notification_attempts = (round_row.notification_attempts or 0) + 1
        round_row.notification_last_attempt_at = _now()
        db.commit()

        owners = db.scalars(
            select(JobOwner)
            .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
            .where(JobOwnerLink.job_id == job.id, JobOwner.tenant_id == round_row.tenant_id)
            .order_by(JobOwner.created_at.asc())
        ).all()
        stage_label = {"initial": "初试", "second": "复试", "final": "终试"}.get(
            round_row.stage, round_row.stage
        )
        if action == "cancel":
            _cancel_notifications(db, round_row, candidate, job, owners, stage_label)
            return {"ok": True, "action": "cancel"}

        if not round_row.scheduled_at or not round_row.scheduled_end_at:
            return _fail_all(db, round_row, "面试开始和结束时间不能为空")

        _notify_group(db, round_row, candidate, job, owners, stage_label)
        requested = (
            round_row.group_notify_status != "not_requested"
            or round_row.candidate_email_status != "not_requested"
        )
        notifications_ready = (
            round_row.group_notify_status in {"not_requested", "success"}
            and round_row.candidate_email_status in {"not_requested", "draft"}
        )
        if requested and notifications_ready:
            round_row.status = "scheduled"
            candidate.stage = "scheduled"
            candidate.last_active_at = _now()
        else:
            round_row.status = "pending"
        round_row.updated_at = _now()
        db.commit()
        return {
            "ok": requested and notifications_ready,
            "calendar_status": round_row.calendar_status,
            "group_notify_status": round_row.group_notify_status,
            "candidate_email_status": round_row.candidate_email_status,
        }
    finally:
        db.close()


def _notify_group(db, round_row, candidate, job, owners, stage_label: str) -> None:
    if round_row.group_notify_status == "not_requested":
        return
    group = db.get(WeComInternalGroup, round_row.group_id) if round_row.group_id else None
    webhook = decrypt(group.webhook_url_encrypted or "") if group else None
    if not group or group.tenant_id != round_row.tenant_id or not group.is_enabled or not webhook:
        round_row.group_notify_status = "failed"
        round_row.group_notify_error = "内部面试群未配置可用的群机器人"
        db.commit()
        return
    owner_names = "、".join(owner.name for owner in owners) or "未设置"
    content = (
        f"**拾光HR · {stage_label}排期**\n"
        f"> 候选人：{candidate.name}\n> 岗位：{job.title}\n"
        f"> 时间：{_time_label(round_row)}\n> 地点：{round_row.location or '线上'}\n"
        f"> 面试人员：{owner_names}"
    )
    if round_row.meeting_url:
        content += f"\n> 会议链接：{round_row.meeting_url}"
    try:
        send_webhook_markdown(webhook, content)
        round_row.group_notify_status = "success"
        round_row.group_notify_error = None
    except WeComError as exc:
        round_row.group_notify_status = "failed"
        round_row.group_notify_error = str(exc)[:2000]
    db.commit()


@celery_app.task(name="app.workers.tasks.round_notification.send_candidate_email")
def send_candidate_email(round_id: str) -> dict[str, Any]:
    """只发送 HR 已确认并落库的邮件快照，失败时原内容保持不变。"""
    db = SessionLocal()
    try:
        round_row = db.get(InterviewRound, round_id)
        if round_row is None:
            return {"ok": False, "reason": "not_found"}
        if round_row.status == "cancelled":
            return {"ok": False, "reason": "round_cancelled"}
        if round_row.candidate_email_status != "queued":
            return {"ok": False, "reason": "invalid_status"}
        round_row.notification_attempts = (round_row.notification_attempts or 0) + 1
        round_row.notification_last_attempt_at = _now()
        round_row.candidate_email_status = "sending"
        round_row.candidate_email_error = None
        db.commit()

        recipient = (round_row.notify_email or "").strip()
        subject = (round_row.candidate_email_subject or "").strip()
        text = (round_row.candidate_email_text or "").strip()
        smtp = get_active_account(db, round_row.tenant_id)
        config = _account_to_config(smtp) if smtp else None
        if not recipient or not subject or not text:
            round_row.candidate_email_status = "failed"
            round_row.candidate_email_error = "候选人邮件快照不完整"
        elif not config:
            round_row.candidate_email_status = "failed"
            round_row.candidate_email_error = "当前租户未配置或未启用 SMTP"
        else:
            try:
                send_email(
                    config,
                    to=recipient,
                    subject=subject,
                    text=text,
                    html=round_row.candidate_email_html,
                )
                round_row.candidate_email_status = "success"
                round_row.candidate_email_error = None
            except SMTPSendError as exc:
                round_row.candidate_email_status = "failed"
                round_row.candidate_email_error = str(exc)[:2000]
        db.commit()
        return {
            "ok": round_row.candidate_email_status == "success",
            "candidate_email_status": round_row.candidate_email_status,
        }
    finally:
        db.close()


def _cancel_notifications(db, round_row, candidate, job, owners, stage_label: str) -> None:
    if round_row.calendar_source == "legacy_app":
        _cancel_legacy_calendar(db, round_row)
    elif round_row.calendar_source == "workbuddy" and round_row.wecom_schedule_id_encrypted:
        # WorkBuddy 使用个人授权创建，旧自建应用无权删除，只保留人工处理提示。
        round_row.calendar_error = "该日程由 WorkBuddy 创建，请在企业微信中取消"

    group = db.get(WeComInternalGroup, round_row.group_id) if round_row.group_id else None
    webhook = decrypt(group.webhook_url_encrypted or "") if group else None
    if webhook:
        try:
            send_webhook_markdown(
                webhook,
                f"**拾光HR · 面试取消**\n> 候选人：{candidate.name}\n> 岗位：{job.title}\n> 轮次：{stage_label}",
            )
            round_row.group_notify_status = "cancelled"
            round_row.group_notify_error = None
        except WeComError as exc:
            round_row.group_notify_status = "failed"
            round_row.group_notify_error = str(exc)[:2000]

    smtp = get_active_account(db, round_row.tenant_id)
    config = _account_to_config(smtp) if smtp else None
    if config and round_row.notify_email:
        try:
            send_email(
                config,
                to=round_row.notify_email,
                subject=f"[面试取消] {job.title}",
                text=(
                    f"{candidate.name} 您好：\n\n原定的「{job.title}」{stage_label}已取消。"
                    "如需重新安排，HR 会再次与你联系。\n"
                ),
            )
            round_row.candidate_email_status = "cancelled"
            round_row.candidate_email_error = None
        except SMTPSendError as exc:
            round_row.candidate_email_status = "failed"
            round_row.candidate_email_error = str(exc)[:2000]
    round_row.status = "cancelled"
    round_row.updated_at = _now()
    db.commit()


def _cancel_legacy_calendar(db, round_row) -> None:
    schedule_id = decrypt(round_row.wecom_schedule_id_encrypted or "")
    config_row = db.scalars(
        select(WeComIntegrationConfig).where(
            WeComIntegrationConfig.tenant_id == round_row.tenant_id,
            WeComIntegrationConfig.is_enabled.is_(True),
        )
    ).first()
    secret = decrypt(config_row.secret_encrypted) if config_row else None
    if schedule_id and config_row and secret:
        try:
            delete_schedule(
                WeComAPIConfig(config_row.corp_id, config_row.agent_id, secret), schedule_id
            )
            round_row.calendar_status = "cancelled"
            round_row.calendar_error = None
        except WeComError as exc:
            _calendar_fail(round_row, str(exc))


def _calendar_fail(round_row, message: str) -> None:
    round_row.calendar_status = "failed"
    round_row.calendar_error = message[:2000]


def _fail_all(db, round_row, message: str) -> dict[str, Any]:
    for status_field, error_field in (
        ("group_notify_status", "group_notify_error"),
        ("candidate_email_status", "candidate_email_error"),
    ):
        if getattr(round_row, status_field) != "not_requested":
            setattr(round_row, status_field, "failed")
            setattr(round_row, error_field, message)
    db.commit()
    return {"ok": False, "reason": "invalid_schedule", "error": message}


def _time_label(round_row) -> str:
    return (
        f"{round_row.scheduled_at.strftime('%Y-%m-%d %H:%M')} - "
        f"{round_row.scheduled_end_at.strftime('%H:%M')}"
    )


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)
