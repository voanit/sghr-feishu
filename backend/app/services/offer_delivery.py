"""Offer 邮件快照与候选人确认链接生成。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.config import settings
from app.domain.models import Candidate, Job, Offer, SMTPAccount, Tenant
from app.infra.crypto import decrypt, encrypt
from app.infra.invite_tokens import generate_invite_token, hash_invite_token
from app.services.email_templates import recruitment_contact_values, render_template


def public_origin() -> str:
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    if settings.cors_origins:
        return settings.cors_origins[0].rstrip("/")
    return "http://localhost"


def prepare_offer_email(
    db: Session,
    offer: Offer,
    *,
    smtp: SMTPAccount | None,
    expires_in_days: int = 7,
) -> None:
    """生成确认凭据和邮件快照，供 HR 预览后原样发送。"""
    candidate = db.get(Candidate, offer.candidate_id)
    job = db.get(Job, offer.job_id)
    tenant = db.get(Tenant, offer.tenant_id)
    if not candidate or not job or not tenant:
        raise ValueError("Offer 关联的候选人、岗位或租户不存在")
    recipient = (offer.recipient_email or candidate.display_email or "").strip()
    if not recipient or "@" not in recipient:
        raise ValueError("候选人没有可用的收件邮箱")

    token = decrypt(offer.response_token_encrypted or "")
    if not token or hash_invite_token(token) != offer.response_token_hash:
        token = generate_invite_token()
        offer.response_token_hash = hash_invite_token(token)
        offer.response_token_encrypted = encrypt(token)
    offer.response_expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(
        days=expires_in_days
    )
    offer.recipient_email = recipient
    sender_name = (smtp.from_name if smtp else "") or f"{tenant.name} 招聘小组"
    contact_values = recruitment_contact_values(
        db,
        tenant_id=offer.tenant_id,
        created_by=offer.created_by,
        fallback_name=sender_name,
    )
    # 入职日取当前 Offer，落款取预览生成时的北京时间；保留旧日期变量供自定义模板使用。
    issue_date = datetime.now(ZoneInfo("Asia/Shanghai"))
    values = {
        "candidate_name": candidate.name,
        "job_title": job.title,
        "salary": offer.salary or "",
        "start_date": offer.pay_date.strftime("%Y-%m-%d") if offer.pay_date else "待协商",
        "start_date_cn": (
            f"{offer.pay_date.year}年{offer.pay_date.month}月{offer.pay_date.day}日"
            if offer.pay_date else "待协商"
        ),
        "issue_date": f"{issue_date.year}年{issue_date.month}月{issue_date.day}日",
        "work_location": offer.work_location or "待协商",
        "probation": "",
        "response_url": f"{public_origin()}/o/{token}",
        "expires_at": offer.response_expires_at.strftime("%Y-%m-%d %H:%M"),
        "sender_name": sender_name,
        "note": offer.note or "",
        **contact_values,
    }
    # 模板类型来自 HR 发起 Offer 时的筛选；旧记录和未知值按社招正文兼容。
    template_kind = {
        "fresh_graduate": "offer_fresh_graduate",
        "social": "offer_social",
        "intern": "offer_intern",
    }.get(offer.offer_type, "offer_social")
    rendered = render_template(db, offer.tenant_id, template_kind, values)
    # Offer 对外主题固定，避免租户自定义标题导致同一录用通知出现多个主题。
    offer.subject_snapshot = "拾光伴学-录用通知书"
    offer.text_snapshot = rendered.text
    offer.html_snapshot = rendered.html
    offer.delivery_status = "ready"
    offer.delivery_error = None


def current_response_token(offer: Offer) -> str | None:
    token = decrypt(offer.response_token_encrypted or "")
    if not token or hash_invite_token(token) != offer.response_token_hash:
        return None
    return token
