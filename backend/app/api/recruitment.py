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
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.api.smtp import get_active_account
from app.domain.models import (
    Candidate,
    InterviewRound,
    InterviewStage,
    Job,
    JobOwner,
    JobOwnerLink,
    Offer,
    Resume,
    User,
)
from app.infra.db import get_db
from app.infra.storage import ObjectNotFoundError, build_object_store
from app.services.audit import write_audit
from app.services.offer_delivery import prepare_offer_email
from app.services.permissions import (
    PERM_VIEW_REPORTS,
    PERM_WRITE_RESUMES,
    apply_org_filter,
    ensure_can_see,
    get_org_scope,
    require_permission,
)
from app.services.round_email import (
    prepare_candidate_cancellation_email_draft,
    prepare_candidate_email_draft,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["recruitment"])


@router.get("/recruitment/summary")
def summary(month: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"), db: Session = Depends(get_db), current: User = Depends(get_current_user)):
    from app.services.recruitment_summary import recruitment_summary
    return recruitment_summary(db, current, month)

_ROUND_STAGES = ("initial", "second", "final")
_ROUND_STATUSES = (
    "pending",
    "scheduled",
    "in_progress",
    "passed",
    "failed",
    "no_show",
    "cancelled",
)
_OFFER_STATUSES = ("draft", "sent", "accepted", "rejected", "expired")
_OFFER_LOCATIONS = (
    "北京市海淀区海龙大厦H座1426",
    "北京海淀区万泉商务花园602",
)
_OFFER_ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024
_OFFER_ATTACHMENT_FILENAME_MAX_LENGTH = 512


# ---------------------------- 工具 ----------------------------


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _parse_dt(v: datetime | None) -> datetime | None:
    # 所有排期统一存 naive UTC；带 +08:00 的客户端输入必须先换算再移除时区。
    if v is None:
        return None
    return v.astimezone(UTC).replace(tzinfo=None) if v.tzinfo else v


def _normalize_attendee_emails(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        email = raw.strip().lower()
        if not email or "@" not in email or "." not in email.rsplit("@", 1)[-1]:
            raise ValueError("日程参与人邮箱格式不合法")
        if email not in seen:
            seen.add(email)
            normalized.append(email)
    return normalized


def _default_attendee_emails(
    db: Session,
    *,
    current: User,
    job_id: str,
) -> list[str]:
    """默认日程人员来自当前 HR 和岗位面试官邮箱，并按邮箱去重。"""
    owner_emails = db.scalars(
        select(JobOwner.email)
        .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
        .where(
            JobOwnerLink.job_id == job_id,
            JobOwner.tenant_id == current.tenant_id,
            JobOwner.email.is_not(None),
        )
        .order_by(JobOwner.created_at.asc())
    ).all()
    return _normalize_attendee_emails([current.email, *owner_emails]) or []


# ---------------------------- 需求人 ----------------------------


class OwnerIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    title: str | None = Field(None, max_length=128)
    wecom_userid: str | None = Field(None, max_length=128)
    email: str | None = Field(None, max_length=256)
    phone: str | None = Field(None, max_length=64)


class OwnerOut(BaseModel):
    id: str
    name: str
    title: str | None
    wecom_userid: str | None
    email: str | None
    phone: str | None
    created_at: datetime


def _owner_out(o: JobOwner) -> OwnerOut:
    return OwnerOut(
        id=o.id,
        name=o.name,
        title=o.title,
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
        title=body.title.strip() if body.title else None,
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
    o.title = body.title.strip() if body.title else None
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
    scheduled_at: datetime
    scheduled_end_at: datetime
    interview_method: Literal["online", "offline"] | None = None
    location: str | None = Field(None, max_length=256)
    meeting_url: str | None = Field(None, max_length=512)
    meeting_no: str | None = Field(None, max_length=64)
    calendar_attendee_emails: list[str] | None = Field(None, max_length=100)
    notify_email: str | None = Field(None, max_length=256)
    notify_candidate_email: bool = True

    @field_validator("calendar_attendee_emails")
    @classmethod
    def _validate_attendee_emails(cls, values: list[str] | None) -> list[str] | None:
        return _normalize_attendee_emails(values)


class RoundOut(BaseModel):
    id: str
    candidate_id: str
    job_id: str
    interview_id: str | None
    stage: str
    round_no: int
    status: str
    scheduled_at: datetime | None
    scheduled_end_at: datetime | None
    interview_method: Literal["online", "offline"]
    location: str | None
    meeting_url: str | None
    meeting_no: str | None
    calendar_attendee_emails: list[str]
    notify_email: str | None
    group_id: str | None
    calendar_status: str
    calendar_error: str | None
    group_notify_status: str
    group_notify_error: str | None
    candidate_email_status: str
    candidate_email_kind: str | None
    candidate_email_error: str | None
    notification_attempts: int
    score: int | None
    summary: dict[str, Any] | None
    created_at: datetime
    warning: str | None = None


def _round_out(r: InterviewRound, *, warning: str | None = None) -> RoundOut:
    return RoundOut(
        id=r.id,
        candidate_id=r.candidate_id,
        job_id=r.job_id,
        interview_id=r.interview_id,
        stage=r.stage,
        round_no=r.round_no,
        status=r.status,
        scheduled_at=r.scheduled_at,
        scheduled_end_at=r.scheduled_end_at,
        interview_method=r.interview_method or ("online" if r.meeting_url else "offline"),
        location=r.location,
        meeting_url=r.meeting_url,
        meeting_no=r.meeting_no,
        calendar_attendee_emails=r.calendar_attendee_emails or [],
        notify_email=r.notify_email,
        group_id=r.group_id,
        calendar_status=r.calendar_status,
        calendar_error=r.calendar_error,
        group_notify_status=r.group_notify_status,
        group_notify_error=r.group_notify_error,
        candidate_email_status=r.candidate_email_status,
        candidate_email_kind=r.candidate_email_kind,
        candidate_email_error=r.candidate_email_error,
        notification_attempts=r.notification_attempts,
        score=r.score,
        summary=r.summary,
        created_at=r.created_at,
        warning=warning,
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
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> RoundOut:
    if body.stage not in _ROUND_STAGES:
        raise HTTPException(400, f"无效的面试阶段,可选: {_ROUND_STAGES}")
    scheduled_at = _parse_dt(body.scheduled_at)
    scheduled_end_at = _parse_dt(body.scheduled_end_at)
    if not scheduled_at or not scheduled_end_at or scheduled_end_at <= scheduled_at:
        raise HTTPException(400, "面试结束时间必须晚于开始时间")
    cand = db.get(Candidate, candidate_id)
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job and job.merged_into_job_id:
        raise HTTPException(409, "岗位已归并，请选择标准岗位")
    if not cand or not job or cand.tenant_id != current.tenant_id or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "候选人或岗位不存在")
    scope = get_org_scope(db, current)
    ensure_can_see(scope, cand.org_unit_id)
    ensure_can_see(scope, job.org_unit_id)
    existing_rounds = db.scalars(
        select(InterviewRound).where(
            InterviewRound.tenant_id == current.tenant_id,
            InterviewRound.candidate_id == candidate_id,
            InterviewRound.job_id == job_id,
            InterviewRound.stage == body.stage,
        )
        .order_by(InterviewRound.created_at.asc())
    ).all()
    creator_names: dict[str, str] = {}
    creator_ids = {round_row.created_by for round_row in existing_rounds if round_row.created_by}
    if creator_ids:
        creator_names = {
            user.id: user.contact_name or user.email
            for user in db.scalars(
                select(User).where(
                    User.tenant_id == current.tenant_id,
                    User.id.in_(creator_ids),
                )
            ).all()
        }
    warning = None
    if existing_rounds:
        creators = list(
            dict.fromkeys(
                creator_names.get(round_row.created_by, "历史用户")
                for round_row in existing_rounds
            )
        )
        warning = (
            f"该候选人此岗位此阶段已有 {len(existing_rounds)} 个轮次，本次已继续创建；"
            f"已有轮次创建人：{'、'.join(creators)}"
        )
    r = InterviewRound(
        tenant_id=current.tenant_id,
        candidate_id=candidate_id,
        job_id=job_id,
        stage=body.stage,
        created_by=current.id,
    )
    db.add(r)

    # 同岗位历史轮次共用连续编号，重复创建同一阶段也必须生成新编号。
    r.round_no = max(
        body.round_no,
        max((round_row.round_no for round_row in existing_rounds), default=0) + 1,
    )
    r.status = "pending"
    r.scheduled_at = scheduled_at
    r.scheduled_end_at = scheduled_end_at
    r.location = body.location.strip() if body.location else None
    r.meeting_url = body.meeting_url.strip() if body.meeting_url else None
    r.meeting_no = body.meeting_no.strip() if body.meeting_no else None
    # 旧客户端未传方式时沿用原规则；新页面始终提交用户明确选择的方式。
    r.interview_method = body.interview_method or ("online" if r.meeting_url else "offline")
    if r.interview_method == "offline":
        r.meeting_url = None
        r.meeting_no = None
    r.calendar_attendee_emails = (
        body.calendar_attendee_emails
        if body.calendar_attendee_emails is not None
        else _default_attendee_emails(db, current=current, job_id=job.id)
    )
    r.notify_email = (body.notify_email or cand.display_email or "").strip() or None
    # 排期只保存时间和候选人邮件草稿；内部群信息由 HR 在简历群发入口手动发送。
    r.group_id = None
    # 新排期由 WorkBuddy 使用当前用户企微身份创建，旧自建应用只负责历史日程。
    r.calendar_status = "not_requested"
    r.calendar_source = None
    r.calendar_operation_id = None
    r.calendar_operation_started_at = None
    r.calendar_error = None
    r.group_notify_status = "not_requested"
    r.group_notify_error = None
    if body.notify_candidate_email:
        prepare_candidate_email_draft(db, r, candidate=cand, job=job)
    else:
        r.candidate_email_status = "not_requested"
        r.candidate_email_kind = None
        r.candidate_email_error = None
        r.candidate_email_subject = None
        r.candidate_email_text = None
        r.candidate_email_html = None
    r.updated_at = _utcnow_naive()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "面试轮次创建失败，请刷新后重试") from None
    db.refresh(r)
    try:
        from app.workers.tasks.round_notification import notify_interview_round

        notify_interview_round.delay(r.id, "schedule")
    except Exception as exc:  # noqa: BLE001
        for status_field, error_field in (
            ("group_notify_status", "group_notify_error"),
            ("candidate_email_status", "candidate_email_error"),
        ):
            if getattr(r, status_field) == "queued":
                setattr(r, status_field, "failed")
                setattr(r, error_field, "通知任务提交失败，请稍后重试")
        db.commit()
        logger.warning("面试排期通知任务提交失败 round=%s err=%s", r.id, exc)
    db.refresh(r)
    return _round_out(r, warning=warning)


class RoundUpdate(BaseModel):
    status: Literal["in_progress", "passed", "failed", "no_show"] | None = None
    score: int | None = Field(None, ge=0, le=100)
    summary: dict[str, Any] | None = None
    interview_id: str | None = None


class RoundScheduleIn(BaseModel):
    scheduled_at: datetime
    scheduled_end_at: datetime
    interview_method: Literal["online", "offline"] | None = None
    location: str | None = Field(None, max_length=256)
    meeting_url: str | None = Field(None, max_length=512)
    meeting_no: str | None = Field(None, max_length=64)
    calendar_attendee_emails: list[str] | None = Field(None, max_length=100)
    notify_email: str | None = Field(None, max_length=256)
    notify_candidate_email: bool = True

    @field_validator("calendar_attendee_emails")
    @classmethod
    def _validate_attendee_emails(cls, values: list[str] | None) -> list[str] | None:
        return _normalize_attendee_emails(values)


@router.put("/rounds/{round_id}", response_model=RoundOut)
def update_round(
    round_id: str,
    body: RoundUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> RoundOut:
    r = db.get(InterviewRound, round_id)
    if not r or r.tenant_id != current.tenant_id:
        raise HTTPException(404, "轮次不存在")
    candidate = db.get(Candidate, r.candidate_id)
    if candidate:
        ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    stage_change: tuple[str, str] | None = None
    now = _utcnow_naive()
    if body.status is not None:
        r.status = body.status
        if candidate:
            # 轮次操作代表 HR 已确认的招聘结果，候选人顶部状态必须同步保持一致。
            target_stage = {
                "in_progress": "interviewing",
                "passed": "passed",
                "failed": "rejected",
                "no_show": "rejected",
            }[body.status]
            if candidate.stage != target_stage:
                stage_change = (candidate.stage, target_stage)
                candidate.stage = target_stage
                candidate.last_active_at = now
    if body.score is not None:
        r.score = body.score
    if body.summary is not None:
        r.summary = body.summary
    if body.interview_id is not None:
        r.interview_id = body.interview_id
    r.updated_at = now
    write_audit(
        db,
        actor=current,
        entity_type="interview_round",
        entity_id=r.id,
        action="update",
        detail={"status": r.status, "stage": r.stage},
        request=request,
    )
    if candidate and stage_change:
        write_audit(
            db,
            actor=current,
            entity_type="candidate",
            entity_id=candidate.id,
            action="update_stage",
            detail={
                "before": stage_change[0],
                "after": stage_change[1],
                "source": "interview_round",
                "round_id": r.id,
            },
            request=request,
        )
    db.commit()
    db.refresh(r)
    return _round_out(r)


def _queue_round_notification(db: Session, round_row: InterviewRound, action: str) -> None:
    try:
        from app.workers.tasks.round_notification import notify_interview_round

        notify_interview_round.delay(round_row.id, action)
    except Exception as exc:  # noqa: BLE001
        for status_field, error_field in (
            ("group_notify_status", "group_notify_error"),
            ("candidate_email_status", "candidate_email_error"),
        ):
            if getattr(round_row, status_field) == "queued":
                setattr(round_row, status_field, "failed")
                setattr(round_row, error_field, "通知任务提交失败，请稍后重试")
        db.commit()
        raise HTTPException(503, "面试通知任务提交失败，请稍后重试") from exc


@router.post("/rounds/{round_id}/reschedule", response_model=RoundOut)
def reschedule_round(
    round_id: str,
    body: RoundScheduleIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> RoundOut:
    round_row = db.get(InterviewRound, round_id)
    if not round_row or round_row.tenant_id != current.tenant_id:
        raise HTTPException(404, "轮次不存在")
    candidate = db.get(Candidate, round_row.candidate_id)
    if not candidate:
        raise HTTPException(410, "候选人不存在")
    ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    start = _parse_dt(body.scheduled_at)
    end = _parse_dt(body.scheduled_end_at)
    if not start or not end or end <= start:
        raise HTTPException(400, "面试结束时间必须晚于开始时间")
    round_row.scheduled_at = start
    round_row.scheduled_end_at = end
    round_row.location = body.location.strip() if body.location else None
    round_row.meeting_url = body.meeting_url.strip() if body.meeting_url else None
    round_row.meeting_no = body.meeting_no.strip() if body.meeting_no else None
    round_row.interview_method = body.interview_method or ("online" if round_row.meeting_url else "offline")
    if round_row.interview_method == "offline":
        round_row.meeting_url = None
        round_row.meeting_no = None
    round_row.calendar_attendee_emails = (
        body.calendar_attendee_emails
        if body.calendar_attendee_emails is not None
        else _default_attendee_emails(db, current=current, job_id=round_row.job_id)
    )
    round_row.notify_email = (body.notify_email or candidate.display_email or "").strip() or None
    # 改期同样不触发内部群通知，并清理旧排期可能保留的群关联。
    round_row.group_id = None
    # 改期不再使用旧应用更新日程，WorkBuddy 工作台重新发起一次受控创建。
    round_row.calendar_status = "not_requested"
    round_row.calendar_error = None
    round_row.calendar_source = None
    round_row.calendar_operation_id = None
    round_row.calendar_operation_started_at = None
    round_row.group_notify_status = "not_requested"
    round_row.group_notify_error = None
    job = db.get(Job, round_row.job_id)
    if job is None:
        raise HTTPException(410, "岗位不存在")
    if body.notify_candidate_email:
        prepare_candidate_email_draft(db, round_row, candidate=candidate, job=job)
    else:
        round_row.candidate_email_status = "not_requested"
        round_row.candidate_email_kind = None
        round_row.candidate_email_error = None
        round_row.candidate_email_subject = None
        round_row.candidate_email_text = None
        round_row.candidate_email_html = None
    round_row.status = "pending"
    round_row.updated_at = _utcnow_naive()
    write_audit(
        db,
        actor=current,
        entity_type="interview_round",
        entity_id=round_row.id,
        action="reschedule",
        detail={"scheduled_at": start.isoformat(), "scheduled_end_at": end.isoformat()},
        request=request,
    )
    db.commit()
    _queue_round_notification(db, round_row, "schedule")
    db.refresh(round_row)
    return _round_out(round_row)


@router.post("/rounds/{round_id}/notify", response_model=RoundOut)
def retry_round_notification(
    round_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> RoundOut:
    round_row = db.get(InterviewRound, round_id)
    if not round_row or round_row.tenant_id != current.tenant_id:
        raise HTTPException(404, "轮次不存在")
    candidate = db.get(Candidate, round_row.candidate_id)
    if candidate:
        ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    if round_row.status != "pending":
        raise HTTPException(409, "当前轮次不能重试排期通知")
    if round_row.group_notify_status != "failed":
        raise HTTPException(409, "没有失败的通知可重试")
    round_row.group_notify_status = "queued"
    round_row.group_notify_error = None
    db.commit()
    _queue_round_notification(db, round_row, "schedule")
    db.refresh(round_row)
    return _round_out(round_row)


class CandidateEmailOut(BaseModel):
    recipient_email: str
    subject: str
    text: str
    html: str | None
    kind: str | None
    status: str
    error: str | None


class CandidateEmailSendIn(BaseModel):
    confirmation: Literal["确认发送"]
    recipient_email: str = Field(..., min_length=3, max_length=256)
    subject: str = Field(..., min_length=1, max_length=256)
    text: str = Field(..., min_length=1, max_length=20000)
    html: str | None = Field(None, max_length=50000)

    @field_validator("recipient_email")
    @classmethod
    def _validate_recipient_email(cls, value: str) -> str:
        value = value.strip().lower()
        if "@" not in value or "." not in value.rsplit("@", 1)[-1]:
            raise ValueError("候选人邮箱格式不合法")
        return value

    @field_validator("subject", "text")
    @classmethod
    def _validate_required_content(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("邮件主题和纯文本正文不能为空")
        return value


def _candidate_email_out(round_row: InterviewRound) -> CandidateEmailOut:
    if not round_row.notify_email or not round_row.candidate_email_subject or not round_row.candidate_email_text:
        raise HTTPException(409, "当前轮次没有待确认的候选人邮件")
    return CandidateEmailOut(
        recipient_email=round_row.notify_email,
        subject=round_row.candidate_email_subject,
        text=round_row.candidate_email_text,
        html=round_row.candidate_email_html,
        kind=round_row.candidate_email_kind,
        status=round_row.candidate_email_status,
        error=round_row.candidate_email_error,
    )


@router.get("/rounds/{round_id}/candidate-email", response_model=CandidateEmailOut)
def get_round_candidate_email(
    round_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> CandidateEmailOut:
    round_row = db.get(InterviewRound, round_id)
    if not round_row or round_row.tenant_id != current.tenant_id:
        raise HTTPException(404, "轮次不存在")
    candidate = db.get(Candidate, round_row.candidate_id)
    if candidate:
        ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    return _candidate_email_out(round_row)


@router.post("/rounds/{round_id}/candidate-email/send", response_model=RoundOut)
def send_round_candidate_email(
    round_id: str,
    body: CandidateEmailSendIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> RoundOut:
    round_row = db.get(InterviewRound, round_id)
    if not round_row or round_row.tenant_id != current.tenant_id:
        raise HTTPException(404, "轮次不存在")
    candidate = db.get(Candidate, round_row.candidate_id)
    if candidate:
        ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    if round_row.candidate_email_status in ("queued", "sending"):
        raise HTTPException(409, "候选人邮件正在发送，请勿重复提交")
    if round_row.status == "cancelled" and round_row.candidate_email_kind != "cancellation":
        raise HTTPException(409, "当前没有待确认的面试取消邮件")
    if round_row.status != "cancelled" and round_row.candidate_email_kind == "cancellation":
        raise HTTPException(409, "当前轮次没有待确认的面试排期邮件")

    # 每次确认都覆盖完整快照；发送失败后再次确认仍沿用 HR 上次编辑的内容。
    round_row.notify_email = body.recipient_email
    round_row.candidate_email_subject = body.subject.strip()
    round_row.candidate_email_text = body.text.strip()
    round_row.candidate_email_html = body.html.strip() if body.html else None
    round_row.candidate_email_status = "queued"
    round_row.candidate_email_error = None
    write_audit(
        db,
        actor=current,
        entity_type="interview_round",
        entity_id=round_row.id,
        action="confirm_candidate_email",
        detail={"recipient_email": round_row.notify_email},
        request=request,
    )
    db.commit()
    try:
        from app.workers.tasks.round_notification import send_candidate_email

        send_candidate_email.delay(round_row.id)
    except Exception as exc:  # noqa: BLE001
        round_row.candidate_email_status = "failed"
        round_row.candidate_email_error = "邮件任务提交失败，请稍后重新确认"
        db.commit()
        raise HTTPException(503, "候选人邮件任务提交失败，请稍后重试") from exc
    db.refresh(round_row)
    return _round_out(round_row)


@router.post("/rounds/{round_id}/cancel", response_model=RoundOut)
def cancel_round(
    round_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> RoundOut:
    round_row = db.get(InterviewRound, round_id)
    if not round_row or round_row.tenant_id != current.tenant_id:
        raise HTTPException(404, "轮次不存在")
    candidate = db.get(Candidate, round_row.candidate_id)
    if candidate:
        ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    # 取消是面试轮次本身的状态变更，候选人取消邮件只生成草稿，不在状态变更时自动发送。
    round_row.status = "cancelled"
    round_row.updated_at = _utcnow_naive()
    if round_row.calendar_source == "workbuddy" and round_row.wecom_schedule_id_encrypted:
        # WorkBuddy 创建的日程不能由 freeaihr 的旧企业微信应用删除，需明确提示人工处理。
        round_row.calendar_error = "该日程由 WorkBuddy 创建，请在企业微信中取消"
    job = db.get(Job, round_row.job_id)
    if job is None:
        raise HTTPException(410, "岗位不存在")
    prepare_candidate_cancellation_email_draft(
        db,
        round_row,
        candidate=candidate,
        job=job,
    )
    db.commit()
    try:
        _queue_round_notification(db, round_row, "cancel")
    except HTTPException:
        # 外部通知失败不应撤销已完成的面试取消；错误会保留在轮次通知字段中供人工核对。
        round_row.calendar_error = "面试已取消，但取消通知任务未提交，请手动核对日程和通知"
        db.commit()
    db.refresh(round_row)
    return _round_out(round_row)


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
    offer_type: Literal["fresh_graduate", "social", "intern"] = "social"
    salary: str | None = Field(None, min_length=1, max_length=128)
    pay_date: datetime | None = None
    work_location: str | None = Field(None, max_length=256)
    probation: str | None = Field(None, max_length=128)
    recipient_email: str | None = Field(None, max_length=256)
    note: str | None = Field(None, max_length=5000)

class OfferUpdate(BaseModel):
    offer_type: Literal["fresh_graduate", "social", "intern"] | None = None
    salary: str | None = Field(None, min_length=1, max_length=128)
    pay_date: datetime | None = None
    work_location: str | None = Field(None, max_length=256)
    probation: str | None = Field(None, max_length=128)
    recipient_email: str | None = Field(None, max_length=256)
    note: str | None = Field(None, max_length=5000)

class OfferSendIn(BaseModel):
    confirmation: Literal["确认发送"]


class OfferOut(BaseModel):
    id: str
    candidate_id: str
    job_id: str
    round_id: str | None
    status: str
    offer_type: str
    salary: str | None
    pay_date: datetime | None
    work_location: str | None
    probation: str | None
    recipient_email: str | None
    note: str | None
    subject_snapshot: str | None
    text_snapshot: str | None
    html_snapshot: str | None
    response_note: str | None
    has_pdf: bool
    has_attachment: bool
    attachment_file_name: str | None
    attachment_content_type: str | None
    attachment_size: int | None
    delivery_status: str
    delivery_error: str | None
    delivery_attempts: int
    response_expires_at: datetime | None
    sent_at: datetime | None
    responded_at: datetime | None
    created_at: datetime
    updated_at: datetime


def _ensure_offer_visible(db: Session, current: User, offer: Offer) -> Candidate:
    candidate = db.get(Candidate, offer.candidate_id)
    if not candidate:
        raise HTTPException(410, "Offer 关联的候选人不存在")
    ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    return candidate


def _offer_out(o: Offer) -> OfferOut:
    return OfferOut(
        id=o.id,
        candidate_id=o.candidate_id,
        job_id=o.job_id,
        round_id=o.round_id,
        status=o.status,
        offer_type=o.offer_type,
        salary=o.salary,
        pay_date=o.pay_date,
        work_location=o.work_location,
        probation=o.probation,
        recipient_email=o.recipient_email,
        note=o.note,
        subject_snapshot=o.subject_snapshot,
        text_snapshot=o.text_snapshot,
        html_snapshot=o.html_snapshot,
        response_note=o.response_note,
        has_pdf=bool(o.offer_letter_storage_key),
        has_attachment=bool(o.attachment_storage_key),
        attachment_file_name=o.attachment_file_name,
        attachment_content_type=o.attachment_content_type,
        attachment_size=o.attachment_size,
        delivery_status=o.delivery_status,
        delivery_error=o.delivery_error,
        delivery_attempts=o.delivery_attempts,
        response_expires_at=o.response_expires_at,
        sent_at=o.sent_at,
        responded_at=o.responded_at,
        created_at=o.created_at,
        updated_at=o.updated_at,
    )


@router.post("/offers", response_model=OfferOut, status_code=status.HTTP_201_CREATED)
def create_offer(
    body: OfferIn,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> OfferOut:
    cand = db.get(Candidate, body.candidate_id)
    job = db.scalar(select(Job).where(Job.id == body.job_id).with_for_update())
    if job and job.merged_into_job_id:
        raise HTTPException(409, "岗位已归并，请选择标准岗位")
    if not cand or not job or cand.tenant_id != current.tenant_id or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "候选人或岗位不存在")
    scope = get_org_scope(db, current)
    ensure_can_see(scope, cand.org_unit_id)
    ensure_can_see(scope, job.org_unit_id)
    if body.round_id:
        round_row = db.get(InterviewRound, body.round_id)
        if (
            not round_row
            or round_row.tenant_id != current.tenant_id
            or round_row.candidate_id != cand.id
            or round_row.job_id != job.id
        ):
            raise HTTPException(400, "所选面试轮次与候选人或岗位不匹配")
    if body.offer_type == "intern" and not body.salary:
        raise HTTPException(400, "实习生 Offer 必须填写薪资")
    if not body.pay_date:
        raise HTTPException(400, "请填写入职日期")
    if not body.work_location:
        raise HTTPException(400, "请选择工作地点")
    if body.work_location and body.work_location not in _OFFER_LOCATIONS:
        raise HTTPException(400, "请选择有效的公司地址")
    recipient_email = (body.recipient_email or cand.display_email or "").strip() or None
    o = Offer(
        tenant_id=current.tenant_id,
        candidate_id=body.candidate_id,
        job_id=body.job_id,
        round_id=body.round_id,
        offer_type=body.offer_type,
        # 应届生/社招邮件不展示薪酬；实习生只保留日薪，试用期三类都不使用。
        salary=body.salary.strip() if body.offer_type == "intern" and body.salary else None,
        pay_date=_parse_dt(body.pay_date),
        work_location=body.work_location.strip() if body.work_location else None,
        probation=None,
        recipient_email=recipient_email,
        note=body.note.strip() if body.note else None,
        created_by=current.id,
    )
    db.add(o)
    db.commit()
    db.refresh(o)
    return _offer_out(o)


def _clean_attachment_filename(filename: str | None) -> str:
    """清理上传文件名，保留展示名称并阻断路径和控制字符。"""
    name = Path(filename or "附件").name
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return name[:_OFFER_ATTACHMENT_FILENAME_MAX_LENGTH] or "附件"


def _attachment_storage_suffix(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix) else ""


@router.post("/offers/{offer_id}/attachment", response_model=OfferOut)
async def upload_offer_attachment(
    offer_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> OfferOut:
    """保存当前 Offer 的专属邮件附件；草稿阶段允许替换，发送后禁止修改。"""
    offer = db.get(Offer, offer_id)
    if not offer or offer.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, offer)
    if offer.offer_type == "intern":
        raise HTTPException(400, "实习生 Offer 不需要附件")
    if offer.status != "draft" or offer.delivery_status in ("queued", "sending", "sent"):
        raise HTTPException(409, "Offer 已进入发送流程，不能修改邮件附件")

    data = await file.read()
    if not data:
        raise HTTPException(400, "附件文件为空")
    if len(data) > _OFFER_ATTACHMENT_MAX_BYTES:
        raise HTTPException(413, "附件超过 20 MB 限制")

    file_name = _clean_attachment_filename(file.filename)
    content_type = (file.content_type or "application/octet-stream")[:128]
    storage_key = (
        f"offers/{offer.tenant_id}/{offer.id}/attachments/"
        f"{uuid.uuid4().hex}{_attachment_storage_suffix(file_name)}"
    )
    store = build_object_store()
    await store.put(storage_key, data, content_type=content_type)
    old_key = offer.attachment_storage_key
    offer.attachment_storage_key = storage_key
    offer.attachment_file_name = file_name
    offer.attachment_content_type = content_type
    offer.attachment_size = len(data)
    offer.updated_at = _utcnow_naive()
    try:
        db.commit()
    except Exception:
        db.rollback()
        await store.delete(storage_key)
        raise
    if old_key and old_key != storage_key:
        try:
            await store.delete(old_key)
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除旧 Offer 附件失败 offer=%s key=%s err=%s", offer.id, old_key, exc)
    db.refresh(offer)
    return _offer_out(offer)


@router.get("/offers", response_model=list[OfferOut])
def list_offers(
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[OfferOut]:
    stmt = (
        select(Offer)
        .join(Candidate, Candidate.id == Offer.candidate_id)
        .where(Offer.tenant_id == current.tenant_id)
    )
    stmt = apply_org_filter(
        stmt, org_column=Candidate.org_unit_id, scope=get_org_scope(db, current)
    )
    rows = db.scalars(stmt.order_by(Offer.created_at.desc())).all()
    return [_offer_out(o) for o in rows]


@router.put("/offers/{offer_id}", response_model=OfferOut)
def update_offer(
    offer_id: str,
    body: OfferUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> OfferOut:
    o = db.get(Offer, offer_id)
    if not o or o.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, o)
    if o.status != "draft" or o.delivery_status in ("queued", "sending", "sent"):
        raise HTTPException(409, "Offer 已进入发送流程，不能再修改内容")
    if body.offer_type is not None:
        o.offer_type = body.offer_type
    if body.salary is not None:
        o.salary = body.salary.strip() if o.offer_type == "intern" else None
    elif o.offer_type != "intern":
        o.salary = None
    if o.offer_type == "intern" and not o.salary:
        raise HTTPException(400, "实习生 Offer 必须填写薪资")
    if body.pay_date is not None:
        o.pay_date = _parse_dt(body.pay_date)
    if body.work_location is not None:
        if body.work_location and body.work_location not in _OFFER_LOCATIONS:
            raise HTTPException(400, "请选择有效的公司地址")
        o.work_location = body.work_location.strip() or None
    o.probation = None
    if body.recipient_email is not None:
        o.recipient_email = body.recipient_email.strip() or None
    if body.note is not None:
        o.note = body.note.strip() or None
    o.offer_letter_storage_key = None
    o.offer_letter_sha256 = None
    o.subject_snapshot = None
    o.text_snapshot = None
    o.html_snapshot = None
    o.delivery_status = "not_requested"
    o.delivery_error = None
    o.updated_at = _utcnow_naive()
    write_audit(
        db,
        actor=current,
        entity_type="offer",
        entity_id=o.id,
        action="update",
        detail={"fields": list(body.model_fields_set), "status": o.status},
        request=request,
    )
    db.commit()
    db.refresh(o)
    return _offer_out(o)


@router.post("/offers/{offer_id}/prepare", response_model=OfferOut)
def prepare_offer(
    offer_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> OfferOut:
    """生成 Offer 邮件快照，供 HR 发送前预览。"""
    offer = db.get(Offer, offer_id)
    if not offer or offer.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, offer)
    if offer.status != "draft" or offer.delivery_status in ("queued", "sending", "sent"):
        raise HTTPException(409, "Offer 已进入发送流程")
    candidate = db.get(Candidate, offer.candidate_id)
    if candidate:
        ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    try:
        prepare_offer_email(
            db,
            offer,
            # 预览必须使用 Offer 发起人的发件账号，保证模板中的联系人与最终发信一致。
            smtp=get_active_account(db, offer.tenant_id, offer.created_by),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    db.commit()
    db.refresh(offer)
    return _offer_out(offer)


@router.post("/offers/{offer_id}/send", response_model=OfferOut, status_code=status.HTTP_202_ACCEPTED)
def send_offer(
    offer_id: str,
    body: OfferSendIn,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> OfferOut:
    """仅在 HR 预览并明确确认后提交 Offer 邮件任务。"""
    offer = db.get(Offer, offer_id)
    if not offer or offer.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, offer)
    if offer.status != "draft":
        raise HTTPException(409, "只有拟发 Offer 可以发送")
    if offer.delivery_status in ("queued", "sending"):
        raise HTTPException(409, "Offer 邮件正在发送")
    if offer.delivery_status == "sent":
        raise HTTPException(409, "Offer 邮件已经发送成功")
    if not offer.subject_snapshot or not offer.text_snapshot:
        raise HTTPException(409, "请先生成并预览 Offer 邮件后再确认发送")
    offer.delivery_status = "queued"
    offer.delivery_error = None
    db.commit()
    try:
        from app.workers.tasks.email import send_offer_email

        send_offer_email.delay(offer.id)
    except Exception as exc:  # noqa: BLE001
        offer.delivery_status = "failed"
        offer.delivery_error = "邮件任务提交失败，请稍后重试"
        db.commit()
        raise HTTPException(503, offer.delivery_error) from exc
    db.refresh(offer)
    return _offer_out(offer)


@router.post("/offers/{offer_id}/retry", response_model=OfferOut, status_code=status.HTTP_202_ACCEPTED)
def retry_offer(
    offer_id: str,
    body: OfferSendIn,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> OfferOut:
    offer = db.get(Offer, offer_id)
    if not offer or offer.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, offer)
    if offer.delivery_status != "failed":
        raise HTTPException(409, "只有发送失败的 Offer 可以重试")
    return send_offer(offer_id, body, db, current)


@router.get("/offers/{offer_id}/pdf")
async def download_offer_pdf(
    offer_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_VIEW_REPORTS)),
) -> Response:
    offer = db.get(Offer, offer_id)
    if not offer or offer.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, offer)
    if not offer.offer_letter_storage_key:
        raise HTTPException(404, "Offer PDF 尚未生成")
    try:
        data = await build_object_store().get(offer.offer_letter_storage_key)
    except ObjectNotFoundError as exc:
        raise HTTPException(404, "Offer PDF 文件不存在") from exc
    return Response(
        data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="offer-{offer.id}.pdf"'},
    )


@router.get("/offers/{offer_id}/attachment")
async def download_offer_attachment(
    offer_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_VIEW_REPORTS)),
) -> Response:
    offer = db.get(Offer, offer_id)
    if not offer or offer.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, offer)
    if not offer.attachment_storage_key or not offer.attachment_file_name:
        raise HTTPException(404, "Offer 附件尚未上传")
    try:
        data = await build_object_store().get(offer.attachment_storage_key)
    except ObjectNotFoundError as exc:
        raise HTTPException(404, "Offer 附件文件不存在") from exc
    encoded_name = quote(offer.attachment_file_name, safe="")
    return Response(
        data,
        media_type=offer.attachment_content_type or "application/octet-stream",
        headers={
            "Content-Disposition": (
                f'attachment; filename="attachment"; filename*=UTF-8\'\'{encoded_name}'
            )
        },
    )


@router.get("/offers/{offer_id}", response_model=OfferOut)
def get_offer(
    offer_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_VIEW_REPORTS)),
) -> OfferOut:
    o = db.get(Offer, offer_id)
    if not o or o.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, o)
    return _offer_out(o)


@router.delete("/offers/{offer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_offer(
    offer_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> None:
    o = db.get(Offer, offer_id)
    if not o or o.tenant_id != current.tenant_id:
        raise HTTPException(404, "Offer 不存在")
    _ensure_offer_visible(db, current, o)
    if o.status != "draft" or o.delivery_status in ("queued", "sending", "sent"):
        raise HTTPException(409, "Offer 已进入发送流程，不能删除")
    # 删除草稿后清理该 Offer 专属附件，避免对象存储残留不可见文件。
    attachment_key = o.attachment_storage_key
    db.delete(o)
    db.commit()
    if attachment_key:
        try:
            await build_object_store().delete(attachment_key)
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除 Offer 附件失败 offer=%s key=%s err=%s", offer_id, attachment_key, exc)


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
    date_range: Literal["7d", "custom", "all"] = Query(default="7d", alias="range"),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    job_id: str | None = Query(default=None),
    source_email: str | None = Query(default=None, max_length=256),
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> dict[str, Any]:
    """首页各环节看板数据。

    默认统计最近 7 天的简历投递；可按日期、应聘岗位和来源邮箱过滤。
    未显式传来源邮箱时，若当前登录邮箱存在于简历来源中则默认使用；否则查询全部。
    传 ``__all__`` 时始终查询全部来源。
    """
    tid = current.tenant_id
    scope = get_org_scope(db, current)

    source_stmt = (
        select(Resume.source_email)
        .join(Candidate, Candidate.id == Resume.candidate_id)
        .where(
            Resume.tenant_id == tid,
            Resume.source_email.is_not(None),
            func.trim(Resume.source_email) != "",
        )
    )
    source_stmt = apply_org_filter(
        source_stmt,
        org_column=Candidate.org_unit_id,
        scope=scope,
    )
    source_emails = list(
        db.scalars(source_stmt.distinct().order_by(Resume.source_email)).all()
    )
    # “我的邮箱”以登录账号为准，并且必须真实存在于当前可见简历来源中。
    own_source_email = next(
        (
            email
            for email in source_emails
            if email.casefold() == current.email.casefold()
        ),
        None,
    )
    if source_email is None:
        applied_source_email = own_source_email
    elif source_email.strip() == "__all__":
        applied_source_email = None
    else:
        applied_source_email = source_email.strip() or None

    applied_from: date | None = None
    applied_to: date | None = None
    if date_range == "7d":
        applied_to = datetime.now(UTC).date()
        applied_from = applied_to - timedelta(days=6)
    elif date_range == "custom":
        applied_from = date_from
        applied_to = date_to
        if applied_from and applied_to and applied_from > applied_to:
            raise HTTPException(400, "开始日期不能晚于结束日期")

    delivery_at = func.coalesce(Resume.received_at, Resume.created_at)
    matching_resume = select(Resume.id).where(
        Resume.candidate_id == Candidate.id,
        Resume.tenant_id == tid,
    )
    if applied_from:
        matching_resume = matching_resume.where(
            delivery_at >= datetime.combine(applied_from, time.min)
        )
    if applied_to:
        matching_resume = matching_resume.where(
            delivery_at < datetime.combine(applied_to + timedelta(days=1), time.min)
        )
    if job_id:
        matching_resume = matching_resume.where(Resume.applied_job_id == job_id)
    if applied_source_email:
        matching_resume = matching_resume.where(
            Resume.source_email == applied_source_email
        )
    candidate_matches = matching_resume.exists()

    # 首页与人才库统一使用 Candidate.stage 这一人工招聘进度；修改人才状态后，
    # 看板数量即按相同字段重算，不再混用独立的环节流水表。
    stage_stmt = (
        select(Candidate.stage, func.count(Candidate.id))
        .where(
            Candidate.tenant_id == tid,
            Candidate.status == "active",
            candidate_matches,
        )
        .group_by(Candidate.stage)
    )
    stage_stmt = apply_org_filter(
        stage_stmt,
        org_column=Candidate.org_unit_id,
        scope=scope,
    )
    stage_counts = db.execute(stage_stmt).all()
    stage_counts_map = {s: int(c) for s, c in stage_counts}

    # 面试轮次状态分布
    rounds_stmt = (
        select(InterviewRound.stage, InterviewRound.status, func.count(InterviewRound.id))
        .join(Candidate, Candidate.id == InterviewRound.candidate_id)
        .where(InterviewRound.tenant_id == tid, candidate_matches)
        .group_by(InterviewRound.stage, InterviewRound.status)
    )
    if job_id:
        rounds_stmt = rounds_stmt.where(InterviewRound.job_id == job_id)
    rounds_stmt = apply_org_filter(
        rounds_stmt,
        org_column=Candidate.org_unit_id,
        scope=scope,
    )
    rounds = db.execute(rounds_stmt).all()

    # Offer 状态分布
    offers_stmt = (
        select(Offer.status, func.count(Offer.id))
        .join(Candidate, Candidate.id == Offer.candidate_id)
        .where(Offer.tenant_id == tid, candidate_matches)
        .group_by(Offer.status)
    )
    if job_id:
        offers_stmt = offers_stmt.where(Offer.job_id == job_id)
    offers_stmt = apply_org_filter(
        offers_stmt,
        org_column=Candidate.org_unit_id,
        scope=scope,
    )
    offers = db.execute(offers_stmt).all()
    offer_map = {s: int(c) for s, c in offers}

    # 简历总数 / 岗位数(看板其余卡片)
    resume_stmt = (
        select(func.count(Resume.id))
        .join(Candidate, Candidate.id == Resume.candidate_id)
        .where(Resume.tenant_id == tid)
    )
    if applied_from:
        resume_stmt = resume_stmt.where(
            delivery_at >= datetime.combine(applied_from, time.min)
        )
    if applied_to:
        resume_stmt = resume_stmt.where(
            delivery_at < datetime.combine(applied_to + timedelta(days=1), time.min)
        )
    if job_id:
        resume_stmt = resume_stmt.where(Resume.applied_job_id == job_id)
    if applied_source_email:
        resume_stmt = resume_stmt.where(Resume.source_email == applied_source_email)
    resume_stmt = apply_org_filter(
        resume_stmt,
        org_column=Candidate.org_unit_id,
        scope=scope,
    )
    resume_count = db.scalar(resume_stmt) or 0

    jobs_stmt = select(func.count(Job.id)).where(Job.tenant_id == tid)
    open_jobs_stmt = select(func.count(Job.id)).where(
        Job.tenant_id == tid, Job.status == "open"
    )
    if job_id:
        jobs_stmt = jobs_stmt.where(Job.id == job_id)
        open_jobs_stmt = open_jobs_stmt.where(Job.id == job_id)
    jobs_stmt = apply_org_filter(jobs_stmt, org_column=Job.org_unit_id, scope=scope)
    open_jobs_stmt = apply_org_filter(
        open_jobs_stmt, org_column=Job.org_unit_id, scope=scope
    )
    job_count = db.scalar(jobs_stmt) or 0
    open_job_count = db.scalar(open_jobs_stmt) or 0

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
        "filters": {
            "range": date_range,
            "date_from": applied_from,
            "date_to": applied_to,
            "job_id": job_id,
            "default_source_email": own_source_email,
            "applied_source_email": applied_source_email,
            "source_emails": sorted(source_emails),
        },
    }
