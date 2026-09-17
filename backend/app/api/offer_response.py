"""候选人通过安全链接查看并响应 Offer。"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models import Candidate, Job, Offer, Tenant
from app.infra.db import get_db
from app.infra.invite_tokens import hash_invite_token

router = APIRouter(prefix="/o", tags=["offer-response"])


class PublicOfferOut(BaseModel):
    candidate_name: str
    company_name: str
    job_title: str
    salary: str | None
    start_date: datetime | None
    work_location: str | None
    probation: str | None
    note: str | None
    status: str
    expires_at: datetime | None
    responded_at: datetime | None


class OfferDecisionIn(BaseModel):
    decision: Literal["accepted", "rejected"]
    note: str | None = Field(None, max_length=2000)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _resolve_offer(db: Session, token: str) -> Offer:
    if len(token) < 32:
        raise HTTPException(404, "Offer 链接无效")
    offer = db.scalars(
        select(Offer).where(Offer.response_token_hash == hash_invite_token(token)).limit(1)
    ).first()
    if offer is None or offer.status == "draft":
        raise HTTPException(404, "Offer 链接无效")
    if offer.response_expires_at and offer.response_expires_at < _now():
        if offer.status == "sent":
            offer.status = "expired"
            offer.updated_at = _now()
            db.commit()
        raise HTTPException(410, "Offer 已过期，请联系 HR")
    return offer


def _public_out(db: Session, offer: Offer) -> PublicOfferOut:
    candidate = db.get(Candidate, offer.candidate_id)
    job = db.get(Job, offer.job_id)
    tenant = db.get(Tenant, offer.tenant_id)
    if not candidate or not job or not tenant:
        raise HTTPException(410, "Offer 关联信息已失效")
    return PublicOfferOut(
        candidate_name=candidate.name,
        company_name=tenant.name,
        job_title=job.title,
        salary=offer.salary,
        start_date=offer.pay_date,
        work_location=offer.work_location,
        probation=offer.probation,
        note=offer.note,
        status=offer.status,
        expires_at=offer.response_expires_at,
        responded_at=offer.responded_at,
    )


@router.get("/{token}", response_model=PublicOfferOut)
def get_public_offer(token: str, db: Session = Depends(get_db)) -> PublicOfferOut:
    return _public_out(db, _resolve_offer(db, token))


@router.post("/{token}/decision", response_model=PublicOfferOut)
def decide_offer(
    token: str,
    body: OfferDecisionIn,
    db: Session = Depends(get_db),
) -> PublicOfferOut:
    offer = _resolve_offer(db, token)
    if offer.status in ("accepted", "rejected"):
        if offer.status != body.decision:
            raise HTTPException(409, "Offer 已提交过其他结果，不能重复修改")
        return _public_out(db, offer)
    if offer.status != "sent" or offer.delivery_status != "sent":
        raise HTTPException(409, "Offer 尚未完成发送，暂不能响应")

    now = _now()
    offer.status = body.decision
    offer.responded_at = now
    offer.updated_at = now
    offer.response_note = body.note.strip() if body.note else None
    candidate = db.get(Candidate, offer.candidate_id)
    if candidate:
        candidate.stage = "offer_pending" if body.decision == "accepted" else "rejected"
        candidate.last_active_at = now
    db.commit()
    db.refresh(offer)
    return _public_out(db, offer)
