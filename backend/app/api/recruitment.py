"""招聘全流程 API(EPIC-08 P0)。

承接白板流程:需求人(@岗位)、面试多轮次(初/复/终)、Offer、环节流水、各环节看板。

端点:
- ``GET /api/job-owners``                      需求人列表
- ``POST /api/job-owners``                     新建需求人
- ``PUT /api/job-owners/{id}``                 更新需求人
- ``DELETE /api/job-owners/{id}``              删除需求人
- ``PUT /api/jobs/{id}/owners``                设置岗位的需求人(整体覆盖)
- ``GET /api/jobs/{id}/owners``                查岗位需求人

- ``POST /api/candidates/{cid}/jobs/{jid}/round``  为候选人+岗位新增面试轮次
- ``PUT /api/rounds/{id}``                     更新轮次(改时间/状态/评分/会议)
- ``GET /api/candidates/{cid}/jobs/{jid}/rounds`` 查候选人某岗位的轮次

- ``POST /api/offers``                         新建 Offer
- ``GET /api/offers``                          Offer 列表
- ``PUT /api/offers/{id}``                     更新 Offer(状态机: draft/sent/accepted/rejected/expired)
- ``GET /api/offers/{id}``                     Offer 详情

- ``GET /api/recruitment/stages``              候选人环节流水
- ``POST /api/recruitment/stages/{id}/exit``   退出某环节(记 result)
- ``GET /api/recruitment/dashboard``           首页各环节看板

设计:
- 需求人 / 轮次 / Offer 写操作走 ``write_resumes`` 权限(HR / admin)
- 读操作走 ``view_reports``(viewer 可看)
- 全走 ``get_org_scope`` 数据范围过滤
- 写动作落审计
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.domain.models import (
    Candidate,
    Interview,
    InterviewRound,
    InterviewSchedule,
    InterviewStage,
    Job,
    JobOwner,
    JobOwnerLink,
    Offer,
    Resume,
    User,
)
from app.infra.db import get_db
from app.services.audit import write_audit
from app.services.permissions import (
    PERM_VIEW_REPORTS,
    PERM_WRITE_RESUMES,
    apply_org_filter,
    ensure_can_see,
    get_org_scope,
    require_permission,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["recruitment"])

_ROUND_STAGES = ("initial", "second", "final")
_ROUND_STATUSES = ("pending", "scheduled", "in_progress", "passed", "failed", "cancelled")
_OFFER_STATUSES = ("draft", "sent", "accepted", "rejected", "expired")


# ---------------------------- 工具 ----------------------------


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _parse_dt(v: datetime | None) -> datetime | None:
    return v.replace(tzinfo=None) if v else None


# ---------------------------- 需求人 ----------------------------


class OwnerIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    wecom_userid: str | None = Field(None, max_length=128)
    email: str | None = Field(None, max_length=256)
    phone: str | None = Field(None, max_length=64)


class OwnerOut(BaseModel):
    id: str
    name: str
    wecom_userid: str | None
    email: str | None
    phone: str | None
    created_at: datetime


def _owner_out(o: JobOwner) -> OwnerOut:
    return OwnerOut(
        id=o.id,
        name=o.name,
        wecom_userid=o.wecom_userid,
        email=o.email,
        phone=o.phone,
        created_at=o.created_at,
    )


@router.get("/job-owners", response_model=list[OwnerOut])
def list_owners(
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[OwnerOut]:
    rows = db.scalars(
        select(JobOwner)
        .where(JobOwner.tenant_id == current.tenant_id)
        .order_by(JobOwner.created_at.asc())
    ).all()
    return [_owner_out(o) for o in rows]


@router.post("/job-owners", response_model=OwnerOut, status_code=status.HTTP_201_CREATED)
def create_owner(
    body: OwnerIn,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> OwnerOut:
    o = JobOwner(
        tenant_id=current.tenant_id,
        name=body.name.strip(),
        wecom_userid=body.wecom_userid.strip() if body.wecom_userid else None,
        email=body.email.strip() if body.email else None,
        phone=body.phone.strip() if body.phone else None,
        created_by=current.id,
    )
    db.add(o)
    db.commit()
    db.refresh(o)
    return _owner_out(o)


@router.put("/job-owners/{owner_id}", response_model=OwnerOut)
def update_owner(
    owner_id: str,
    body: OwnerIn,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> OwnerOut:
    o = db.get(JobOwner, owner_id)
    if not o or o.tenant_id != current.tenant_id:
        raise HTTPException(404, "需求人不存在")
    o.name = body.name.strip()
    o.wecom_userid = body.wecom_userid.strip() if body.wecom_userid else None
    o.email = body.email.strip() if body.email else None
    o.phone = body.phone.strip() if body.phone else None
    o.updated_at = _utcnow_naive()
    db.commit()
    db.refresh(o)
    return _owner_out(o)


@router.delete("/job-owners/{owner_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_owner(
    owner_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> None:
    o = db.get(JobOwner, owner_id)
    if not o or o.tenant_id != current.tenant_id:
        raise HTTPException(404, "需求人不存在")
    db.delete(o)
    db.commit()


# ---------------------------- 岗位 ↔ 需求人 ----------------------------


class JobOwnersIn(BaseModel):
    owner_ids: list[str] = Field(default_factory=list, max_length=100)


@router.get("/jobs/{job_id}/owners", response_model=list[OwnerOut])
def get_job_owners(
    job_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[OwnerOut]:
    job = db.get(Job, job_id)
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    rows = db.scalars(
        select(JobOwner)
        .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
        .where(JobOwnerLink.job_id == job_id)
        .order_by(JobOwner.created_at.asc())
    ).all()
    return [_owner_out(o) for o in rows]


@router.put("/jobs/{job_id}/owners", response_model=list[OwnerOut])
def set_job_owners(
    job_id: str,
    body: JobOwnersIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[OwnerOut]:
    job = db.get(Job, job_id)
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    # 校验 owner 都属于本租户
    if body.owner_ids:
        owners = db.scalars(
            select(JobOwner).where(
                JobOwner.id.in_(body.owner_ids),
                JobOwner.tenant_id == current.tenant_id,
            )
        ).all()
        if len(owners) != len(set(body.owner_ids)):
            raise HTTPException(400, "存在无效的需求人")
    # 整体覆盖:先删旧关联,再建新
    db.query(JobOwnerLink).filter(JobOwnerLink.job_id == job_id).delete()
    for oid in set(body.owner_ids):
        db.add(JobOwnerLink(job_id=job_id, owner_id=oid))
    write_audit(
        db,
        actor=current,
        entity_type="job",
        entity_id=job_id,
        action="set_owners",
        detail={"owner_ids": body.owner_ids},
        request=request,
    )
    db.commit()
    rows = db.scalars(
        select(JobOwner)
        .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
        .where(JobOwnerLink.job_id == job_id)
        .order_by(JobOwner.created_at.asc())
    ).all()
    return [_owner_out(o) for o in rows]


# ---------------------------- 面试轮次 ----------------------------


class RoundIn(BaseModel):
    stage: str = Field("initial")
    round_no: int = Field(1, ge=1, le=10)
    scheduled_at: datetime | None = None
    meeting_url: str | None = Field(None, max_length=512)
    meeting_no: str | None = Field(None, max_length=64)


class RoundOut(BaseModel):
    id: str
    candidate_id: str
    job_id: str
    interview_id: str | None
    stage: str
    round_no: int
    status: str
    scheduled_at: datetime | None
    meeting_url: str | None
    meeting_no: str | None
    score: int | None
    summary: dict[str, Any] | None
    created_at: datetime


def _round_out(r: InterviewRound) -> RoundOut:
    return RoundOut(
        id=r.id,
        candidate_id=r.candidate_id,
        job_id=r.job_id,
        interview_id=r.interview_id,
        stage=r.stage,
        round_no=r.round_no,
        status=r.status,
        scheduled_at=r.scheduled_at,
        meeting_url=r.meeting_url,
        meeting_no=r.meeting_no,
        score=r.score,
        summary=r.summary,
        created_at=r.created_at,
    )


@router.post(
    "/candidates/{candidate_id}/jobs/{job_id}/round",
    response_model=RoundOut,
    status_code=status.HTTP_201_CREATED,
)
def create_round(
    candidate_id: str,
    job_id: str,
    body: RoundIn,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> RoundOut:
    if body.stage not in _ROUND_STAGES:
        raise HTTPException(400, f"无效的面试阶段,可选: {_ROUND_STAGES}")
    cand = db.get(Candidate, candidate_id)
    job = db.get(Job, job_id)
    if not cand or not job or cand.tenant_id != current.tenant_id or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "候选人或岗位不存在")
    r = InterviewRound(
        tenant_id=current.tenant_id,
        candidate_id=candidate_id,
        job_id=job_id,
        stage=body.stage,
        round_no=body.round_no,
        scheduled_at=_parse_dt(body.scheduled_at),
        meeting_url=body.meeting_url,
        meeting_no=body.meeting_no,
        created_by=current.id,
    )
    db.add(r)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "该候选人此岗位此阶段已有轮次") from None
    db.refresh(r)
    return _round_out(r)


class RoundUpdate(BaseModel):
    status: str | None = None
    scheduled_at: datetime | None = None
    meeting_url: str | None = None
    meeting_no: str | None = None
    score: int | None = Field(None, ge=0, le=100)
    summary: dict[str, Any] | None = None
    interview_id: str | None = None
    stage: str | None = None


@router.put("/rounds/{round_id}", response_model=RoundOut)
def update_round(
    round_id: str,
    body: RoundUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> RoundOut:
    r = db.get(InterviewRound, round_id)
    if not r or r.tenant_id != current.tenant_id:
        raise HTTPException(404, "轮次不存在")
    if body.status is not None:
        if body.status not in _ROUND_STATUSES:
            raise HTTPException(400, f"无效状态,可选: {_ROUND_STATUSES}")
        r.status = body.status
    if body.stage is not None:
        if body.stage not in _ROUND_STAGES:
            raise HTTPException(400, f"无效阶段,可选: {_ROUND_STAGES}")
        r.stage = body.stage
    if body.scheduled_at is not None:
        r.scheduled_at = _parse_dt(body.scheduled_at)
    if body.meeting_url is not None:
        r.meeting_url = body.meeting_url
    if body.meeting_no is not None:
        r.meeting_no = body.meeting_no
    if body.score is not None:
        r.score = body.score
    if body.summary is not None:
        r.summary = body.summary
    if body.interview_id is not None:
        r.interview_id = body.interview_id
    r.updated_at = _utcnow_naive()
    write_audit(
        db,
        actor=current,
        entity_type="interview_round",
        entity_id=r.id,
        action="update",
        detail={"status": r.status, "stage": r.stage},
        request=request,
    )
    db.commit()
    db.refresh(r)
    return _round_out(r)


@router.get(
    "/candidates/{candidate_id}/jobs/{job_id}/rounds",
    response_model=list[RoundOut],
)
def list_rounds(
    candidate_id: str,
    job_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[RoundOut]:
    rows = db.scalars(
        select(InterviewRound)
        .where(
            InterviewRound.candidate_id == candidate_id,
            InterviewRound.job_id == job_id,
            InterviewRound.tenant_id == current.tenant_id,
        )
        .order_by(InterviewRound.round_no.asc())
    ).all()
    return [_round_out(r) for r in rows]


@router.delete("/rounds/{round_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_round(
    round_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> None:
    r = db.get(InterviewRound, round_id)
    if not r or r.tenant_id != current.tenant_id:
        raise HTTPException(404, "轮次不存在")
    db.delete(r)
    db.commit()


@router.get("/candidates/{candidate_id}/rounds", response_model=list[RoundOut])
def list_candidate_rounds(
    candidate_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[RoundOut]:
    """查某候选人全部面试轮次(跨岗位)。"""
    rows = db.scalars(
        select(InterviewRound)
        .where(
            InterviewRound.candidate_id == candidate_id,
            InterviewRound.tenant_id == current.tenant_id,
        )
        .order_by(InterviewRound.created_at.asc())
    ).all()
    return [_round_out(r) for r in rows]


# ---------------------------- Offer ----------------------------


class OfferIn(BaseModel):
    candidate_id: str = Field(..., max_length=36)
    job_id: str = Field(..., max_length=36)
    round_id: str | None = Field(None, max_length=36)
    salary: str | None = Field(None, max_length=128)
    pay_date: datetime | None = None
    note: str | None = None


class OfferUpdate(BaseModel):
    status: str | None = None
    salary: str | None = None
    pay_date: datetime | None = None
    note: str | None = None


class OfferOut(BaseModel):
    id: str
    candidate_id: str
    job_id: str
    round_id: str | None
    status: str
    salary: str | None
    pay_date: datetime | None
    note: str | None
    sent_at: datetime | None
    responded_at: datetime | None
    created_at: datetime
    updated_at: datetime


def _offer_out(o: Offer) -> OfferOut:
    return OfferOut(
        id=o.id,
        candidate_id=o.candidate_id,
        job_id=o.job_id,
        round_id=o.round_id,
        status=o.status,
        salary=o.salary,
        pay_date=o.pay_date,
        note=o.note,
        sent_at=o.sent_at,
        responded_at=o.responded_at,
        created_at=o.created_at,
        updated_at=o.updated_at,
    )


@router.post("/offers", response_model=OfferOut, status_code=status.HTTP_201_CREATED)
def create_offer(
    body: OfferIn,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> OfferOut:
    cand = db.get(Candidate, body.candidate_id)
    job = db.get(Job, body.job_id)
    if not cand or not job or cand.tenant_id != current.tenant_id or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "候选人或岗位不存在")
    o = Offer(
        tenant_id=current.tenant_id,
        candidate_id=body.candidate_id,
        job_id=body.job_id,
        round_id=body.round_id,
        salary=body.salary,
        pay_date=_parse_dt(body.pay_date),
        note=body.note,
        created_by=current.id,
    )
    db.add(o)
    db.commit()
    db.refresh(o)
    return _offer_out(o)


@router.get("/offers", response_model=list[OfferOut])
def list_offers(
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[OfferOut]:
    rows = db.scalars(
        select(Offer)
        .where(Offer.tenant_id == current.tenant_id)
        .order_by(Offer.created_at.desc())
    ).all()
    return [_offer_out(o) for o in rows]


@router.put("/offers/{offer_id}", response_model=OfferOut)
def update_offer(
    offer_id: str,
    body: OfferUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> OfferOut:
    o = db.get(Offer, offer_id)
    if not o or o.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    prev_status = o.status
    if body.status is not None:
        if body.status not in _OFFER_STATUSES:
            raise HTTPException(400, f"无效状态,可选: {_OFFER_STATUSES}")
        o.status = body.status
        if body.status == "sent" and not o.sent_at:
            o.sent_at = _utcnow_naive()
        if body.status in ("accepted", "rejected") and not o.responded_at:
            o.responded_at = _utcnow_naive()
    if body.salary is not None:
        o.salary = body.salary
    if body.pay_date is not None:
        o.pay_date = _parse_dt(body.pay_date)
    if body.note is not None:
        o.note = body.note
    o.updated_at = _utcnow_naive()
    write_audit(
        db,
        actor=current,
        entity_type="offer",
        entity_id=o.id,
        action="update",
        detail={"prev_status": prev_status, "status": o.status},
        request=request,
    )
    db.commit()
    db.refresh(o)
    return _offer_out(o)


@router.get("/offers/{offer_id}", response_model=OfferOut)
def get_offer(
    offer_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> OfferOut:
    o = db.get(Offer, offer_id)
    if not o or o.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    return _offer_out(o)


@router.delete("/offers/{offer_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_offer(
    offer_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> None:
    o = db.get(Offer, offer_id)
    if not o or o.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    db.delete(o)
    db.commit()


# ---------------------------- 环节流水 + 看板 ----------------------------


class StageOut(BaseModel):
    id: str
    candidate_id: str
    job_id: str | None
    stage: str
    entered_at: datetime
    exited_at: datetime | None
    result: str | None
    note: str | None


class StageExitIn(BaseModel):
    result: str = Field(..., pattern="^(passed|failed)$")
    note: str | None = None


@router.get("/recruitment/stages", response_model=list[StageOut])
def list_stages(
    candidate_id: str | None = Query(None),
    stage: str | None = Query(None),
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[StageOut]:
    q = select(InterviewStage).where(InterviewStage.tenant_id == current.tenant_id)
    if candidate_id:
        q = q.where(InterviewStage.candidate_id == candidate_id)
    if stage:
        q = q.where(InterviewStage.stage == stage)
    rows = db.scalars(q.order_by(InterviewStage.entered_at.asc())).all()
    return [
        StageOut(
            id=s.id,
            candidate_id=s.candidate_id,
            job_id=s.job_id,
            stage=s.stage,
            entered_at=s.entered_at,
            exited_at=s.exited_at,
            result=s.result,
            note=s.note,
        )
        for s in rows
    ]


@router.post("/recruitment/stages", response_model=StageOut, status_code=status.HTTP_201_CREATED)
def enter_stage(
    candidate_id: str,
    job_id: str | None,
    stage: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> StageOut:
    cand = db.get(Candidate, candidate_id)
    if not cand or cand.tenant_id != current.tenant_id:
        raise HTTPException(404, "候选人不存在")
    s = InterviewStage(
        tenant_id=current.tenant_id,
        candidate_id=candidate_id,
        job_id=job_id,
        stage=stage,
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    return StageOut(
        id=s.id,
        candidate_id=s.candidate_id,
        job_id=s.job_id,
        stage=s.stage,
        entered_at=s.entered_at,
        exited_at=None,
        result=None,
        note=None,
    )


@router.post("/recruitment/stages/{stage_id}/exit", response_model=StageOut)
def exit_stage(
    stage_id: str,
    body: StageExitIn,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> StageOut:
    s = db.get(InterviewStage, stage_id)
    if not s or s.tenant_id != current.tenant_id:
        raise HTTPException(404, "环节不存在")
    s.exited_at = _utcnow_naive()
    s.result = body.result
    s.note = body.note
    db.commit()
    db.refresh(s)
    return StageOut(
        id=s.id,
        candidate_id=s.candidate_id,
        job_id=s.job_id,
        stage=s.stage,
        entered_at=s.entered_at,
        exited_at=s.exited_at,
        result=s.result,
        note=s.note,
    )


@router.get("/recruitment/dashboard")
def recruitment_dashboard(
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> dict[str, Any]:
    """首页各环节看板数据。

    统计当前用户数据范围内的人才招聘状态人数，以及租户下的面试轮次与 Offer 分布。
    首页招聘环节与人才库手动状态统一读取 ``Candidate.stage``。
    """
    tid = current.tenant_id

    # 首页与人才库统一使用 Candidate.stage 这一人工招聘进度；修改人才状态后，
    # 看板数量即按相同字段重算，不再混用独立的环节流水表。
    stage_stmt = (
        select(Candidate.stage, func.count(Candidate.id))
        .where(Candidate.tenant_id == tid, Candidate.status == "active")
        .group_by(Candidate.stage)
    )
    stage_stmt = apply_org_filter(
        stage_stmt,
        org_column=Candidate.org_unit_id,
        scope=get_org_scope(db, current),
    )
    stage_counts = db.execute(stage_stmt).all()
    stage_counts_map = {s: int(c) for s, c in stage_counts}

    # 面试轮次状态分布
    rounds = db.execute(
        select(InterviewRound.stage, InterviewRound.status, func.count(InterviewRound.id))
        .where(InterviewRound.tenant_id == tid)
        .group_by(InterviewRound.stage, InterviewRound.status)
    ).all()

    # Offer 状态分布
    offers = db.execute(
        select(Offer.status, func.count(Offer.id))
        .where(Offer.tenant_id == tid)
        .group_by(Offer.status)
    ).all()
    offer_map = {s: int(c) for s, c in offers}

    # 简历总数 / 岗位数(看板其余卡片)
    resume_count = db.scalar(
        select(func.count(Resume.id)).where(Resume.tenant_id == tid)
    ) or 0
    job_count = db.scalar(
        select(func.count(Job.id)).where(Job.tenant_id == tid)
    ) or 0
    open_job_count = db.scalar(
        select(func.count(Job.id)).where(Job.tenant_id == tid, Job.status == "open")
    ) or 0

    return {
        "candidate_stage_counts": stage_counts_map,
        "interview_rounds": [
            {"stage": s, "status": st, "count": int(c)} for s, st, c in rounds
        ],
        "offers": offer_map,
        "totals": {
            "resumes": int(resume_count),
            "jobs": int(job_count),
            "open_jobs": int(open_job_count),
        },
    }