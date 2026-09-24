"""WorkBuddy 面试日程工作台的数据读取、权限与幂等状态机。"""
from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, func, select, update
from sqlalchemy.orm import Session

from app.domain.models import (
    Candidate,
    Interview,
    InterviewRound,
    Job,
    JobOwner,
    JobOwnerLink,
    User,
)
from app.infra.crypto import decrypt, encrypt
from app.services.permissions import (
    PERM_WRITE_RESUMES,
    apply_org_filter,
    ensure_can_see,
    get_org_scope,
    has_permission,
)

CALENDAR_OPERATION_TIMEOUT = timedelta(minutes=15)
DEFAULT_CALENDAR_STATUSES = (
    "not_requested",
    "queued",
    "failed",
    "uncertain",
    "sending",
    "success",
)
PREPARABLE_CALENDAR_STATUSES = ("not_requested", "queued", "failed")
STAGE_LABELS = {"initial": "初试", "second": "复试", "final": "终试"}


class CalendarOwner(BaseModel):
    owner_id: str
    name: str
    title: str | None
    email: str | None
    wecom_userid: str | None


class CalendarTask(BaseModel):
    round_id: str
    round_status: str
    candidate_name: str
    job_title: str
    stage: str
    stage_label: str
    scheduled_at: datetime
    scheduled_end_at: datetime
    location: str | None
    calendar_status: str
    calendar_error: str | None
    calendar_source: str | None
    owners: list[CalendarOwner]
    attendee_emails: list[str]


class CalendarPreparation(CalendarTask):
    operation_id: str | None
    already_created: bool
    subject: str
    description: str
    current_user_email: str
    current_user_wecom_userid: str


class WorkbenchPage(BaseModel):
    items: list[CalendarTask]
    total: int
    limit: int
    offset: int
    summary: dict[str, int]
    overview: WorkbenchOverview


class WorkbenchCandidate(BaseModel):
    id: str
    name: str
    job_title: str | None
    city: str | None
    stage: str
    status: str
    created_at: datetime


class WorkbenchJob(BaseModel):
    id: str
    title: str
    level: str
    status: str
    publish_status: str
    current_version: int
    created_at: datetime


class WorkbenchInterview(BaseModel):
    id: str
    candidate_name: str
    job_title: str
    mode: str
    status: str
    stage: str | None
    started_at: datetime
    finished_at: datetime | None


class WorkbenchOverview(BaseModel):
    """招聘全局概览；列表只返回当前用户可见的轻量字段。"""

    candidate_total: int
    job_total: int
    interview_total: int
    candidates: list[WorkbenchCandidate]
    jobs: list[WorkbenchJob]
    interviews: list[WorkbenchInterview]


class ResolvedOwnerIdentity(BaseModel):
    owner_id: str = Field(min_length=1, max_length=36)
    wecom_userid: str = Field(min_length=1, max_length=128)

    @field_validator("owner_id", "wecom_userid")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("人员标识不能为空")
        return value


def utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _utc_naive_boundary(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{field_name} 必须包含时区",
        )
    # 排期字段按 naive UTC 入库，查询边界先统一到相同存储语义。
    return value.astimezone(UTC).replace(tzinfo=None)


def _require_write_permission(current: User) -> None:
    if not has_permission(current, PERM_WRITE_RESUMES):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "权限不足")


def _owners_for_job(db: Session, *, job_id: str, tenant_id: str) -> list[JobOwner]:
    return list(
        db.scalars(
            select(JobOwner)
            .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
            .where(
                JobOwnerLink.job_id == job_id,
                JobOwner.tenant_id == tenant_id,
            )
            .order_by(JobOwner.created_at.asc())
        ).all()
    )


def _calendar_owners(owners: Sequence[JobOwner]) -> list[CalendarOwner]:
    return [
        CalendarOwner(
            owner_id=owner.id,
            name=owner.name,
            title=owner.title,
            email=owner.email,
            wecom_userid=owner.wecom_userid,
        )
        for owner in owners
    ]


def _calendar_task(
    round_row: InterviewRound,
    candidate: Candidate,
    job: Job,
    owners: Sequence[JobOwner],
    current_email: str,
) -> CalendarTask:
    if round_row.scheduled_at is None or round_row.scheduled_end_at is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "面试时间不完整")
    # 排期入库统一保存 naive UTC；MCP 必须补回时区，避免调用方把 UTC 当成本地墙上时间。
    scheduled_at = round_row.scheduled_at.replace(tzinfo=UTC)
    scheduled_end_at = round_row.scheduled_end_at.replace(tzinfo=UTC)
    attendee_emails = round_row.calendar_attendee_emails
    if attendee_emails is None:
        # 历史轮次没有快照时按旧规则即时取当前操作人和岗位面试官邮箱。
        attendee_emails = list(
            dict.fromkeys(
                email.strip().lower()
                for email in (current_email, *(owner.email for owner in owners))
                if email and email.strip()
            )
        )
    return CalendarTask(
        round_id=round_row.id,
        round_status=round_row.status,
        candidate_name=candidate.name,
        job_title=job.title,
        stage=round_row.stage,
        stage_label=STAGE_LABELS.get(round_row.stage, round_row.stage),
        scheduled_at=scheduled_at,
        scheduled_end_at=scheduled_end_at,
        location=round_row.location,
        calendar_status=round_row.calendar_status,
        calendar_error=round_row.calendar_error,
        calendar_source=round_row.calendar_source,
        owners=_calendar_owners(owners),
        attendee_emails=attendee_emails,
    )


def _workbench_overview(db: Session, current: User, *, limit: int) -> WorkbenchOverview:
    """读取招聘概览，和排期一样按租户及组织范围过滤，避免工作台只显示空排期。"""
    scope = get_org_scope(db, current)

    candidate_stmt = select(Candidate).where(Candidate.tenant_id == current.tenant_id)
    candidate_stmt = apply_org_filter(candidate_stmt, org_column=Candidate.org_unit_id, scope=scope)
    candidate_total = int(
        db.scalar(select(func.count()).select_from(candidate_stmt.order_by(None).subquery())) or 0
    )
    candidates = db.scalars(
        candidate_stmt.order_by(Candidate.created_at.desc(), Candidate.id.asc()).limit(limit)
    ).all()

    job_stmt = select(Job).where(Job.tenant_id == current.tenant_id)
    job_stmt = apply_org_filter(job_stmt, org_column=Job.org_unit_id, scope=scope)
    job_total = int(db.scalar(select(func.count()).select_from(job_stmt.order_by(None).subquery())) or 0)
    jobs = db.scalars(job_stmt.order_by(Job.created_at.desc(), Job.id.asc()).limit(limit)).all()

    interview_stmt = (
        select(Interview, Candidate, Job)
        .join(Candidate, Candidate.id == Interview.candidate_id)
        .join(Job, Job.id == Interview.job_id)
        .where(
            Interview.tenant_id == current.tenant_id,
            Candidate.tenant_id == current.tenant_id,
            Job.tenant_id == current.tenant_id,
            Interview.mode == "remote",
        )
    )
    interview_stmt = apply_org_filter(
        interview_stmt, org_column=Candidate.org_unit_id, scope=scope
    )
    interview_total = int(
        db.scalar(select(func.count()).select_from(interview_stmt.order_by(None).subquery())) or 0
    )
    interviews = db.execute(
        interview_stmt.order_by(Interview.started_at.desc(), Interview.id.asc()).limit(limit)
    ).all()

    return WorkbenchOverview(
        candidate_total=candidate_total,
        job_total=job_total,
        interview_total=interview_total,
        candidates=[
            WorkbenchCandidate(
                id=candidate.id,
                name=candidate.name,
                job_title=candidate.job_title,
                city=candidate.city,
                stage=candidate.stage,
                status=candidate.status,
                created_at=candidate.created_at,
            )
            for candidate in candidates
        ],
        jobs=[
            WorkbenchJob(
                id=job.id,
                title=job.title,
                level=job.level,
                status=job.status,
                publish_status=job.publish_status,
                current_version=job.current_version,
                created_at=job.created_at,
            )
            for job in jobs
        ],
        interviews=[
            WorkbenchInterview(
                id=interview.id,
                candidate_name=candidate.name,
                job_title=job.title,
                mode=interview.mode,
                status=interview.status,
                stage=interview.stage,
                started_at=interview.started_at,
                finished_at=interview.finished_at,
            )
            for interview, candidate, job in interviews
        ],
    )


def _calendar_preparation(
    round_row: InterviewRound,
    candidate: Candidate,
    job: Job,
    owners: Sequence[JobOwner],
    current: User,
    *,
    already_created: bool,
) -> CalendarPreparation:
    task = _calendar_task(round_row, candidate, job, owners, current.email)
    stage_label = task.stage_label
    location = task.location or "待确认"
    return CalendarPreparation(
        **task.model_dump(),
        operation_id=round_row.calendar_operation_id,
        already_created=already_created,
        subject=f"面试：{candidate.name} - {job.title} - {stage_label}",
        description=(
            f"候选人：{candidate.name}\n"
            f"岗位：{job.title}\n"
            f"轮次：{stage_label}\n"
            f"地点：{location}"
        ),
        current_user_email=current.email,
        current_user_wecom_userid=current.wecom_userid or "",
    )


def _require_calendar_access(
    db: Session,
    current: User,
    round_id: str,
) -> tuple[InterviewRound, Candidate, Job]:
    _require_write_permission(current)
    round_row = db.get(InterviewRound, round_id)
    if round_row is None or round_row.tenant_id != current.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "面试轮次不存在")
    candidate = db.get(Candidate, round_row.candidate_id)
    job = db.get(Job, round_row.job_id)
    if (
        candidate is None
        or candidate.tenant_id != current.tenant_id
        or job is None
        or job.tenant_id != current.tenant_id
    ):
        raise HTTPException(status.HTTP_410_GONE, "候选人或岗位不存在")
    scope = get_org_scope(db, current)
    ensure_can_see(scope, candidate.org_unit_id)
    ensure_can_see(scope, job.org_unit_id)
    return round_row, candidate, job


def _calendar_tasks_query(
    db: Session,
    current: User,
    *,
    scheduled_from: datetime | None = None,
    scheduled_before: datetime | None = None,
):
    """列表与工作台共用同一租户、组织和时间边界，统计也必须复用此范围。"""
    _require_write_permission(current)
    start_at = _utc_naive_boundary(scheduled_from, "scheduled_from")
    end_at = _utc_naive_boundary(scheduled_before, "scheduled_before")
    if start_at is not None and end_at is not None and end_at <= start_at:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "scheduled_before 必须晚于 scheduled_from",
        )

    scope = get_org_scope(db, current)
    stmt = (
        select(InterviewRound, Candidate, Job)
        .join(Candidate, Candidate.id == InterviewRound.candidate_id)
        .join(Job, Job.id == InterviewRound.job_id)
        .where(
            InterviewRound.tenant_id == current.tenant_id,
            Candidate.tenant_id == current.tenant_id,
            Job.tenant_id == current.tenant_id,
            InterviewRound.scheduled_at.is_not(None),
            InterviewRound.scheduled_end_at.is_not(None),
        )
    )
    if start_at is not None:
        stmt = stmt.where(InterviewRound.scheduled_at >= start_at)
    if end_at is not None:
        stmt = stmt.where(InterviewRound.scheduled_at < end_at)
    stmt = apply_org_filter(stmt, org_column=Candidate.org_unit_id, scope=scope)
    stmt = apply_org_filter(stmt, org_column=Job.org_unit_id, scope=scope)
    return stmt


def list_calendar_tasks(
    db: Session,
    current: User,
    *,
    statuses: Sequence[str] | None = None,
    scheduled_from: datetime | None = None,
    scheduled_before: datetime | None = None,
    limit: int = 50,
) -> list[CalendarTask]:
    stmt = _calendar_tasks_query(
        db, current, scheduled_from=scheduled_from, scheduled_before=scheduled_before,
    )
    if limit < 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "limit 必须大于 0")
    selected_statuses = tuple(statuses or DEFAULT_CALENDAR_STATUSES)
    if set(selected_statuses) - set(DEFAULT_CALENDAR_STATUSES):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "存在不支持的日程状态")
    # 保持原列表工具的范围和上限，完整历史使用工作台分页接口。
    stmt = stmt.where(
        InterviewRound.status != "cancelled",
        InterviewRound.calendar_status.in_(selected_statuses),
    ).order_by(InterviewRound.scheduled_at.asc(), InterviewRound.id.asc()).limit(min(limit, 100))
    rows = db.execute(stmt).all()
    return [
        _calendar_task(
            round_row,
            candidate,
            job,
            _owners_for_job(db, job_id=job.id, tenant_id=current.tenant_id),
            current.email,
        )
        for round_row, candidate, job in rows
    ]


def get_calendar_task(db: Session, current: User, round_id: str) -> CalendarTask:
    """创建前按轮次精确重读，不依赖工作台当前日期、页码或旧列表的 100 条上限。"""
    round_row, candidate, job = _require_calendar_access(db, current, round_id)
    return _calendar_task(
        round_row, candidate, job,
        _owners_for_job(db, job_id=job.id, tenant_id=current.tenant_id),
        current.email,
    )


def list_workbench_tasks(
    db: Session,
    current: User,
    *,
    scheduled_from: datetime | None = None,
    scheduled_before: datetime | None = None,
    status_filter: str = "all",
    limit: int = 20,
    offset: int = 0,
) -> WorkbenchPage:
    stmt = _calendar_tasks_query(
        db, current, scheduled_from=scheduled_from, scheduled_before=scheduled_before,
    )
    filters = {
        "pending": PREPARABLE_CALENDAR_STATUSES,
        "attention": ("failed", "uncertain"),
        "success": ("success",),
        "sending": ("sending",),
        "cancelled": ("cancelled",),
    }
    if status_filter != "all" and status_filter not in filters:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "不支持的工作台筛选")
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "分页参数超出范围")
    # 历史保留已取消排期；轮次取消优先于旧日程状态，防止已取消任务出现创建按钮。
    effective_status = case(
        (InterviewRound.status == "cancelled", "cancelled"),
        else_=InterviewRound.calendar_status,
    )
    counts = dict(db.execute(
        stmt.with_only_columns(effective_status, func.count(), maintain_column_froms=True)
        .group_by(effective_status),
    ).all())
    summary = {"total": sum(counts.values())}
    summary.update({key: sum(counts.get(value, 0) for value in values)
                    for key, values in filters.items()})
    total = summary["total"] if status_filter == "all" else summary[status_filter]
    if status_filter != "all":
        stmt = stmt.where(effective_status.in_(filters[status_filter]))
    # 历史优先展示最近排期；指定日期范围时按时间正序，ID 保证相同时间下分页稳定。
    order = InterviewRound.scheduled_at.desc() if scheduled_from is None else InterviewRound.scheduled_at.asc()
    rows = db.execute(stmt.order_by(order, InterviewRound.id.asc()).limit(limit).offset(offset)).all()
    owners_by_job = {
        job.id: _owners_for_job(db, job_id=job.id, tenant_id=current.tenant_id)
        for job in {row[2].id: row[2] for row in rows}.values()
    }
    return WorkbenchPage(
        items=[_calendar_task(row, candidate, job, owners_by_job[job.id], current.email)
               for row, candidate, job in rows],
        total=total, limit=limit, offset=offset, summary=summary,
        overview=_workbench_overview(db, current, limit=limit),
    )


def _validate_preparation(
    round_row: InterviewRound,
    current: User,
    owners: Sequence[JobOwner],
) -> None:
    if not current.wecom_userid:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "当前用户未绑定企业微信成员账号")
    if round_row.status == "cancelled":
        raise HTTPException(status.HTTP_409_CONFLICT, "面试轮次已取消")
    if (
        round_row.scheduled_at is None
        or round_row.scheduled_end_at is None
        or round_row.scheduled_end_at <= round_row.scheduled_at
    ):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "面试起止时间不完整")
    attendee_emails = round_row.calendar_attendee_emails or []
    if not attendee_emails:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "日程参与人邮箱不能为空")


def prepare_calendar(
    db: Session,
    current: User,
    *,
    round_id: str,
) -> CalendarPreparation:
    round_row, candidate, job = _require_calendar_access(db, current, round_id)
    owners = _owners_for_job(db, job_id=job.id, tenant_id=current.tenant_id)

    # 已结束或进行中的操作先按状态机处理，后续人员绑定变化不能破坏幂等判断。
    if round_row.calendar_status == "success":
        return _calendar_preparation(
            round_row,
            candidate,
            job,
            owners,
            current,
            already_created=True,
        )

    # sending 没有可靠开始时间或已超时，都进入 uncertain，禁止自动重复创建。
    if round_row.calendar_status == "sending":
        started_at = round_row.calendar_operation_started_at
        if started_at is None or started_at <= utcnow_naive() - CALENDAR_OPERATION_TIMEOUT:
            round_row.calendar_status = "uncertain"
            round_row.calendar_error = "上次创建操作结果不确定，请人工核对企业微信日程"
            db.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, "日程正在创建或结果不确定，请勿重复操作")
    if round_row.calendar_status in {"uncertain", "cancelled"}:
        raise HTTPException(status.HTTP_409_CONFLICT, "当前日程状态禁止自动重试")
    if round_row.calendar_status not in PREPARABLE_CALENDAR_STATUSES:
        raise HTTPException(status.HTTP_409_CONFLICT, "当前日程状态不可创建")
    _validate_preparation(round_row, current, owners)

    operation_id = str(uuid.uuid4())
    updated = db.execute(
        update(InterviewRound)
        .where(
            InterviewRound.id == round_id,
            InterviewRound.tenant_id == current.tenant_id,
            InterviewRound.calendar_status.in_(PREPARABLE_CALENDAR_STATUSES),
        )
        .values(
            calendar_status="sending",
            calendar_error=None,
            calendar_operation_id=operation_id,
            calendar_operation_started_at=utcnow_naive(),
        )
    ).rowcount
    if updated != 1:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "日程状态已变化，请刷新工作台")
    db.commit()
    db.refresh(round_row)
    return _calendar_preparation(
        round_row,
        candidate,
        job,
        owners,
        current,
        already_created=False,
    )


def _sanitize_error(error_summary: str | None) -> str:
    summary = re.sub(r"\s+", " ", (error_summary or "").strip())
    return (summary or "未提供错误摘要")[:500]


def _validate_resolved_owners(
    owners: Sequence[JobOwner],
    resolved_owners: Sequence[ResolvedOwnerIdentity],
) -> list[tuple[JobOwner, str]]:
    owners_by_id = {owner.id: owner for owner in owners}
    updates: list[tuple[JobOwner, str]] = []
    for resolved in resolved_owners:
        owner = owners_by_id.get(resolved.owner_id)
        if owner is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "需求人不属于当前岗位")
        wecom_userid = resolved.wecom_userid.strip()
        if owner.wecom_userid and owner.wecom_userid != wecom_userid:
            raise HTTPException(status.HTTP_409_CONFLICT, "需求人企微绑定已变化，请刷新后重试")
        if not owner.wecom_userid:
            updates.append((owner, wecom_userid))
    return updates


def record_calendar_result(
    db: Session,
    current: User,
    *,
    round_id: str,
    operation_id: str,
    result_status: Literal["success", "failed", "uncertain"],
    schedule_id: str | None = None,
    error_summary: str | None = None,
    resolved_owners: Sequence[ResolvedOwnerIdentity] = (),
) -> CalendarTask:
    round_row, candidate, job = _require_calendar_access(db, current, round_id)
    if result_status not in {"success", "failed", "uncertain"}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "不支持的日程结果状态")

    normalized_schedule_id = (schedule_id or "").strip()
    if (
        round_row.calendar_status == "success"
        and round_row.calendar_operation_id == operation_id
        and result_status == "success"
    ):
        if not normalized_schedule_id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "成功结果缺少日程标识")
        # 创建成功后客户端可能只丢失响应；同一操作和日程标识允许安全重放回写。
        stored_schedule_id = decrypt(round_row.wecom_schedule_id_encrypted or "")
        if stored_schedule_id != normalized_schedule_id:
            raise HTTPException(status.HTTP_409_CONFLICT, "日程标识与已回写结果不一致")
        owners = _owners_for_job(db, job_id=job.id, tenant_id=current.tenant_id)
        return _calendar_task(round_row, candidate, job, owners, current.email)

    if (
        round_row.calendar_status != "sending"
        or round_row.calendar_operation_id != operation_id
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "日程操作号或状态不匹配")

    owners = _owners_for_job(db, job_id=job.id, tenant_id=current.tenant_id)
    owner_updates: list[tuple[JobOwner, str]] = []
    if result_status == "success":
        if not normalized_schedule_id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "成功结果缺少日程标识")
        # 先校验全部映射，再统一写入，避免部分需求人被错误绑定。
        owner_updates = _validate_resolved_owners(owners, resolved_owners)
        for owner, wecom_userid in owner_updates:
            owner.wecom_userid = wecom_userid
            owner.updated_at = utcnow_naive()
        round_row.wecom_schedule_id_encrypted = encrypt(normalized_schedule_id)
        round_row.calendar_status = "success"
        round_row.calendar_source = "workbuddy"
        round_row.calendar_error = None
    elif result_status == "failed":
        round_row.calendar_status = "failed"
        round_row.calendar_error = _sanitize_error(error_summary)
    else:
        round_row.calendar_status = "uncertain"
        round_row.calendar_error = _sanitize_error(error_summary)

    db.commit()
    db.refresh(round_row)
    for owner, _wecom_userid in owner_updates:
        db.refresh(owner)
    return _calendar_task(round_row, candidate, job, owners, current.email)
