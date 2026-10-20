"""Offer 邮件快照与候选人确认链接生成。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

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
    values = {
        "candidate_name": candidate.name,
        "job_title": job.title,
        "salary": offer.salary or "面议",
        "start_date": offer.pay_date.strftime("%Y-%m-%d") if offer.pay_date else "待协商",
        "work_location": offer.work_location or "待协商",
        "probation": offer.probation or "按公司制度执行",
        "response_url": f"{public_origin()}/o/{token}",
        "expires_at": offer.response_expires_at.strftime("%Y-%m-%d %H:%M"),
        "sender_name": sender_name,
        "note": offer.note or "",
        **contact_values,
    }
    rendered = render_template(db, offer.tenant_id, "offer", values)
    offer.subject_snapshot = rendered.subject
    offer.text_snapshot = rendered.text
    offer.html_snapshot = rendered.html
    offer.delivery_status = "ready"
    offer.delivery_error = None


def current_response_token(offer: Offer) -> str | None:
    token = decrypt(offer.response_token_encrypted or "")
    if not token or hash_invite_token(token) != offer.response_token_hash:
        return None
    return token
