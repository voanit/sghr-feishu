"""Offer 内容快照、PDF 与候选人确认链接生成。"""
from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import fitz
from sqlalchemy.orm import Session

from app.config import settings
from app.domain.models import Candidate, Job, Offer, SMTPAccount, Tenant
from app.infra.crypto import decrypt, encrypt
from app.infra.invite_tokens import generate_invite_token, hash_invite_token
from app.infra.storage import build_object_store
from app.services.email_templates import recruitment_contact_values, render_template


def public_origin() -> str:
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    if settings.cors_origins:
        return settings.cors_origins[0].rstrip("/")
    return "http://localhost"


def prepare_offer_document(
    db: Session,
    offer: Offer,
    *,
    smtp: SMTPAccount | None,
    expires_in_days: int = 7,
) -> bytes:
    """生成确认凭据、邮件快照与 PDF，并把 PDF 原子写入对象存储。"""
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

    pdf = _build_pdf(tenant.name, values)
    key = f"offers/{offer.tenant_id}/{offer.id}.pdf"
    asyncio.run(build_object_store().put(key, pdf, "application/pdf"))
    offer.offer_letter_storage_key = key
    offer.offer_letter_sha256 = hashlib.sha256(pdf).hexdigest()
    offer.delivery_status = "ready"
    offer.delivery_error = None
    return pdf


def current_response_token(offer: Offer) -> str | None:
    token = decrypt(offer.response_token_encrypted or "")
    if not token or hash_invite_token(token) != offer.response_token_hash:
        return None
    return token


def _build_pdf(company_name: str, values: dict[str, object]) -> bytes:
    """使用 PyMuPDF 内置简体中文字体生成单页 Offer PDF，不访问外网。"""
    document = fitz.open()
    page = document.new_page(width=595, height=842)
    font = "china-s"
    page.insert_text((54, 66), "录用通知书", fontsize=22, fontname=font, color=(0.06, 0.07, 0.08))
    page.insert_text((54, 94), company_name, fontsize=11, fontname=font, color=(0.35, 0.38, 0.42))
    lines = [
        f"尊敬的 {values['candidate_name']}：",
        "",
        f"我们诚挚邀请你加入，担任「{values['job_title']}」。",
        "",
        f"薪酬：{values['salary']}",
        f"入职日期：{values['start_date']}",
        f"工作地点：{values['work_location']}",
        f"试用期：{values['probation']}",
        "",
        str(values.get("note") or ""),
        "",
        f"请在 {values['expires_at']} 前通过邮件中的安全链接确认。",
        "",
        f"{values['sender_name']}",
        datetime.now(UTC).strftime("%Y-%m-%d"),
    ]
    y = 135
    for raw in lines:
        for line in _wrap_text(raw, 34):
            page.insert_text((54, y), line, fontsize=12, fontname=font, color=(0.12, 0.14, 0.16))
            y += 25
        if not raw:
            y += 5
    page.draw_line((54, 112), (541, 112), color=(0.85, 0.86, 0.88), width=0.8)
    return document.tobytes(garbage=4, deflate=True)


def _wrap_text(text: str, width: int) -> list[str]:
    if not text:
        return [""]
    return [text[index : index + width] for index in range(0, len(text), width)]
