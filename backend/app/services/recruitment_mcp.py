"""拾光招聘工作台的只读 MCP 查询服务。"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api._pagination import apply_q_ilike
from app.api.smtp import get_active_account
from app.domain.models import (
    Candidate,
    Interview,
    InterviewRound,
    Job,
    JobOwner,
    JobOwnerLink,
    Offer,
    Resume,
    User,
    WeComInternalGroup,
)
from app.infra.crypto import decrypt
from app.infra.invite_tokens import hash_invite_token
from app.services.audit import write_audit
from app.services.email_templates import recruitment_contact_values, render_template
from app.services.offer_delivery import (
    current_response_token,
    prepare_offer_email,
    public_origin,
)
from app.services.permissions import (
    PERM_WRITE_RESUMES,
    apply_org_filter,
    ensure_can_see,
    get_org_scope,
    has_permission,
)
from app.services.round_email import prepare_candidate_email_draft

_PAGE_MAX = 100
_JOB_STATUSES = {"open", "paused", "closed"}
_PENDING_CALENDAR_STATUSES = ("not_requested", "queued")
_ATTENTION_CALENDAR_STATUSES = ("failed", "uncertain")
_ROUND_STAGES = ("initial", "second", "final")


def _page(limit: int, offset: int) -> tuple[int, int]:
    if limit < 1 or limit > _PAGE_MAX:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "limit 必须在 1 到 100 之间")
    if offset < 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "offset 不能小于 0")
    return limit, offset


def _round_time(value: datetime, field_name: str) -> datetime:
    """MCP 排期必须带时区,入库统一为 naive UTC。"""
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{field_name} 必须包含时区",
        )
    return value.astimezone(UTC).replace(tzinfo=None)


def _require_write_permission(current: User) -> None:
    if not has_permission(current, PERM_WRITE_RESUMES):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "权限不足")


def _round_result(round_row: InterviewRound, action: str) -> dict[str, Any]:
    def iso(value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")

    return {
        "action": action,
        "round_id": round_row.id,
        "candidate_id": round_row.candidate_id,
        "job_id": round_row.job_id,
        "stage": round_row.stage,
        "round_no": round_row.round_no,
        "status": round_row.status,
        "scheduled_at": iso(round_row.scheduled_at),
        "scheduled_end_at": iso(round_row.scheduled_end_at),
        "interview_method": round_row.interview_method or ("online" if round_row.meeting_url else "offline"),
        "location": round_row.location,
        "meeting_url": round_row.meeting_url,
        "calendar_status": round_row.calendar_status,
        "candidate_email_status": round_row.candidate_email_status,
        "candidate_email_kind": round_row.candidate_email_kind,
        "group_notify_status": round_row.group_notify_status,
    }


def _range_boundary(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{field_name} 必须包含时区")
    return value.astimezone(UTC).replace(tzinfo=None)


def _range(
    scheduled_from: datetime | None,
    scheduled_before: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    start = _range_boundary(scheduled_from, "scheduled_from")
    end = _range_boundary(scheduled_before, "scheduled_before")
    if start is not None and end is not None and end <= start:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "scheduled_before 必须晚于 scheduled_from",
        )
    return start, end


def _count(db: Session, stmt) -> int:  # type: ignore[no-untyped-def]
    return int(db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)


def _scoped_candidates(db: Session, current: User):
    stmt = select(Candidate).where(Candidate.tenant_id == current.tenant_id)
    return apply_org_filter(stmt, org_column=Candidate.org_unit_id, scope=get_org_scope(db, current))


def _scoped_jobs(db: Session, current: User):
    stmt = select(Job).where(Job.tenant_id == current.tenant_id, Job.merged_into_job_id.is_(None))
    return apply_org_filter(stmt, org_column=Job.org_unit_id, scope=get_org_scope(db, current))


def _scoped_interviews(db: Session, current: User):
    stmt = (
        select(Interview)
        .join(Candidate, Candidate.id == Interview.candidate_id)
        .where(
            Interview.tenant_id == current.tenant_id,
            Candidate.tenant_id == current.tenant_id,
            Interview.mode == "remote",
        )
    )
    return apply_org_filter(stmt, org_column=Candidate.org_unit_id, scope=get_org_scope(db, current))


def schedule_interview_round(
    db: Session,
    current: User,
    *,
    candidate_id: str,
    job_id: str,
    stage: str,
    round_no: int = 1,
    scheduled_at: datetime,
    scheduled_end_at: datetime,
    interview_method: Literal["online", "offline"] | None = None,
    location: str | None = None,
    meeting_url: str | None = None,
    meeting_no: str | None = None,
    notify_email: str | None = None,
    group_id: str | None = None,
    notify_candidate_email: bool = False,
    notify_group: bool = False,
) -> dict[str, Any]:
    """通过 MCP 创建或复用一条轮次,随后由日历工具继续处理企业微信日程。

    同一候选人、岗位和阶段的未完成轮次直接复用，避免 WorkBuddy 重试时
    因重复创建被 409 拦住；已创建成功、进行中或结果不确定的日程仍禁止自动覆盖。
    """
    _require_write_permission(current)
    if stage not in _ROUND_STAGES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "不支持的面试阶段")
    if round_no < 1 or round_no > 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "round_no 必须在 1 到 10 之间")
    start = _round_time(scheduled_at, "scheduled_at")
    end = _round_time(scheduled_end_at, "scheduled_end_at")
    if interview_method not in (None, "online", "offline"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "不支持的面试方式")
    method = interview_method or ("online" if meeting_url and meeting_url.strip() else "offline")
    if end <= start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "面试结束时间必须晚于开始时间")
    candidate = db.get(Candidate, candidate_id)
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job and job.merged_into_job_id:
        raise HTTPException(409, "岗位已归并，请选择标准岗位")
    if (
        candidate is None
        or job is None
        or candidate.tenant_id != current.tenant_id
        or job.tenant_id != current.tenant_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "候选人或岗位不存在")
    scope = get_org_scope(db, current)
    ensure_can_see(scope, candidate.org_unit_id)
    ensure_can_see(scope, job.org_unit_id)
    # WorkBuddy 对未选择的可选字符串可能传空串，外键字段必须按未选择入库。
    group_id = (group_id or "").strip() or None
    if group_id:
        group = db.get(WeComInternalGroup, group_id)
        if group is None or group.tenant_id != current.tenant_id or not group.is_enabled:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "内部面试群不存在或已停用")
    if notify_group and not group_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "启用群通知时必须选择内部面试群")

    round_lookup = select(InterviewRound).where(
        InterviewRound.tenant_id == current.tenant_id,
        InterviewRound.candidate_id == candidate_id,
        InterviewRound.job_id == job_id,
        InterviewRound.stage == stage,
    )
    # 页面允许同阶段保留多条历史轮次，MCP 重试时只复用最新一条可复用记录。
    round_row = db.scalars(
        round_lookup.order_by(InterviewRound.created_at.desc())
    ).first()
    if round_row is not None and round_row.status != "cancelled":
        if round_row.status not in {"pending", "scheduled"}:
            raise HTTPException(status.HTTP_409_CONFLICT, "该面试轮次已开始或已结束，不能自动改期")
        if round_row.calendar_status in {"sending", "uncertain"}:
            raise HTTPException(status.HTTP_409_CONFLICT, "该日程创建结果不确定，请先人工核对")
        if round_row.calendar_status == "success":
            raise HTTPException(status.HTTP_409_CONFLICT, "该轮次已有企业微信日程，请先人工调整")

        action = (
            "existing"
            if round_row.scheduled_at == start and round_row.scheduled_end_at == end
            and (round_row.interview_method or ("online" if round_row.meeting_url else "offline")) == method
            else "rescheduled"
        )
    else:
        action = "rescheduled" if round_row is not None else "created"

    if round_row is None:
        round_row = InterviewRound(
            tenant_id=current.tenant_id,
            candidate_id=candidate_id,
            job_id=job_id,
            stage=stage,
            round_no=round_no,
            created_by=current.id,
        )
        db.add(round_row)
    else:
        round_row.round_no = round_no

    if action != "existing":
        round_row.scheduled_at = start
        round_row.scheduled_end_at = end
        round_row.location = location.strip() if location else None
        round_row.meeting_url = meeting_url.strip() if meeting_url else None
        round_row.meeting_no = meeting_no.strip() if meeting_no else None
        round_row.interview_method = method
        if method == "offline":
            round_row.meeting_url = None
            round_row.meeting_no = None
        owner_emails = db.scalars(
            select(JobOwner.email)
            .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
            .where(
                JobOwnerLink.job_id == job.id,
                JobOwner.tenant_id == current.tenant_id,
                JobOwner.email.is_not(None),
            )
            .order_by(JobOwner.created_at.asc())
        ).all()
        # MCP 无交互编辑参与人入口，按与 HR 页面一致的默认规则保存本轮快照。
        round_row.calendar_attendee_emails = list(
            dict.fromkeys(
                email.strip().lower()
                for email in (current.email, *owner_emails)
                if email and email.strip()
            )
        )
        round_row.notify_email = (notify_email or candidate.display_email or "").strip() or None
        round_row.group_id = group_id
        # 新排期交给 WorkBuddy 日历工具,不复用历史自建应用的日程凭据。
        round_row.calendar_status = "not_requested"
        round_row.calendar_error = None
        round_row.calendar_source = None
        round_row.calendar_operation_id = None
        round_row.calendar_operation_started_at = None
        round_row.group_notify_status = "queued" if notify_group else "not_requested"
        round_row.group_notify_error = None
        if notify_candidate_email:
            prepare_candidate_email_draft(db, round_row, candidate=candidate, job=job)
        else:
            round_row.candidate_email_status = "not_requested"
            round_row.candidate_email_error = None
            round_row.candidate_email_subject = None
            round_row.candidate_email_text = None
            round_row.candidate_email_html = None
        round_row.status = "pending"
        round_row.updated_at = datetime.now(UTC).replace(tzinfo=None)
    else:
        # 同一时间的重试只返回已有轮次,保留原通知状态和审计时间。
        db.refresh(round_row)

    # MCP 已成功落下排期时，待沟通/已沟通候选人同步进入“已约面”；更后阶段不回退。
    stage_changed = candidate.stage in {"pending_contact", "contacted"}
    if stage_changed:
        candidate.stage = "scheduled"
        candidate.last_active_at = datetime.now(UTC).replace(tzinfo=None)

    try:
        if action != "existing":
            # 新建行的 UUID 由 SQLAlchemy 在 flush 时生成,审计必须记录真实 round_id。
            db.flush()
            write_audit(
                db,
                actor=current,
                entity_type="interview_round",
                entity_id=round_row.id,
                action=action,
                detail={
                    "source": "mcp",
                    "stage": stage,
                    "scheduled_at": start.isoformat(),
                    "scheduled_end_at": end.isoformat(),
                },
                ip="mcp",
                user_agent="freeaihr-mcp",
            )
            db.commit()
        elif stage_changed:
            db.commit()
    except IntegrityError:
        db.rollback()
        if db.scalar(round_lookup) is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "该候选人此岗位此阶段已有轮次") from None
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "面试轮次保存失败，请检查关联数据",
        ) from None
    db.refresh(round_row)

    if notify_candidate_email or notify_group:
        try:
            from app.workers.tasks.round_notification import notify_interview_round

            notify_interview_round.delay(round_row.id, "schedule")
        except Exception as exc:  # noqa: BLE001
            for status_field, error_field in (
                ("group_notify_status", "group_notify_error"),
                ("candidate_email_status", "candidate_email_error"),
            ):
                if getattr(round_row, status_field) == "queued":
                    setattr(round_row, status_field, "failed")
                    setattr(round_row, error_field, "通知任务提交失败，请稍后重试")
            db.commit()
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "面试通知任务提交失败，请稍后重试") from exc
        db.refresh(round_row)
    return _round_result(round_row, action)


def _scoped_rounds(db: Session, current: User):
    stmt = (
        select(InterviewRound)
        .join(Candidate, Candidate.id == InterviewRound.candidate_id)
        .join(Job, Job.id == InterviewRound.job_id)
        .where(
            InterviewRound.tenant_id == current.tenant_id,
            Candidate.tenant_id == current.tenant_id,
            Job.tenant_id == current.tenant_id,
        )
    )
    scope = get_org_scope(db, current)
    stmt = apply_org_filter(stmt, org_column=Candidate.org_unit_id, scope=scope)
    return apply_org_filter(stmt, org_column=Job.org_unit_id, scope=scope)


def _in_range(column, start: datetime | None, end: datetime | None):  # type: ignore[no-untyped-def]
    clauses = []
    if start is not None:
        clauses.append(column >= start)
    if end is not None:
        clauses.append(column < end)
    return clauses


def _job_titles(db: Session, job_ids: set[str]) -> dict[str, str]:
    if not job_ids:
        return {}
    return dict(db.execute(select(Job.id, Job.title).where(Job.id.in_(job_ids))).all())


def get_recruitment_overview(
    db: Session,
    current: User,
    *,
    scheduled_from: datetime | None = None,
    scheduled_before: datetime | None = None,
) -> dict[str, Any]:
    """返回全历史总览及可选时间范围内的招聘统计。"""
    start, end = _range(scheduled_from, scheduled_before)
    candidate_stmt = _scoped_candidates(db, current)
    job_stmt = _scoped_jobs(db, current)
    interview_stmt = _scoped_interviews(db, current)
    round_stmt = _scoped_rounds(db, current)

    candidate_total = _count(db, candidate_stmt)
    job_total = _count(db, job_stmt)
    interview_total = _count(db, interview_stmt)
    round_scope = round_stmt.where(InterviewRound.status != "cancelled")
    pending_schedule_total = _count(
        db,
        round_scope.where(InterviewRound.calendar_status.in_(_PENDING_CALENDAR_STATUSES)),
    )
    attention_schedule_total = _count(
        db,
        round_scope.where(InterviewRound.calendar_status.in_(_ATTENTION_CALENDAR_STATUSES)),
    )

    candidate_in_range = candidate_stmt
    job_in_range = job_stmt
    interview_in_range = interview_stmt
    round_in_range = round_scope
    for clause in _in_range(Candidate.created_at, start, end):
        candidate_in_range = candidate_in_range.where(clause)
    for clause in _in_range(Job.created_at, start, end):
        job_in_range = job_in_range.where(clause)
    for clause in _in_range(Interview.started_at, start, end):
        interview_in_range = interview_in_range.where(clause)
    for clause in _in_range(InterviewRound.scheduled_at, start, end):
        round_in_range = round_in_range.where(clause)

    # 招聘漏斗沿用人才库人工维护的 Candidate.stage，和现有招聘看板保持同一口径。
    active_candidates = candidate_stmt.where(Candidate.status == "active").subquery()
    stage_rows = db.execute(
        select(active_candidates.c.stage, func.count(active_candidates.c.id))
        .select_from(active_candidates)
        .group_by(active_candidates.c.stage)
    ).all()
    funnel = {stage: int(count) for stage, count in stage_rows}

    return {
        "scheduled_from": start.isoformat() if start else None,
        "scheduled_before": end.isoformat() if end else None,
        "candidate_total": candidate_total,
        "candidate_in_range": _count(db, candidate_in_range),
        "job_total": job_total,
        "job_in_range": _count(db, job_in_range),
        "ai_interview_total": interview_total,
        "ai_interview_in_range": _count(db, interview_in_range),
        "pending_schedule_total": pending_schedule_total,
        "pending_schedule_in_range": _count(
            db,
            round_in_range.where(InterviewRound.calendar_status.in_(_PENDING_CALENDAR_STATUSES)),
        ),
        "attention_schedule_total": attention_schedule_total,
        "funnel": funnel,
    }


def list_candidates(
    db: Session,
    current: User,
    *,
    keyword: str | None = None,
    job_id: str | None = None,
    recruitment_status: str | None = None,
    interview_status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    limit, offset = _page(limit, offset)
    stmt = _scoped_candidates(db, current)
    stmt = apply_q_ilike(
        stmt,
        keyword,
        Candidate.name,
        Candidate.display_email,
        Candidate.display_phone,
        Candidate.job_title,
    )
    if job_id:
        stmt = stmt.where(Candidate.applied_job_id == job_id)
    if recruitment_status:
        stmt = stmt.where(Candidate.stage == recruitment_status)
    if interview_status:
        matching = _scoped_interviews(db, current).where(Interview.status == interview_status)
        matching_subquery = matching.with_only_columns(Interview.candidate_id).subquery()
        stmt = stmt.where(Candidate.id.in_(select(matching_subquery.c.candidate_id)))
    total = _count(db, stmt)
    rows = db.scalars(
        stmt.order_by(Candidate.last_active_at.desc().nullslast(), Candidate.created_at.desc(), Candidate.id.asc())
        .limit(limit)
        .offset(offset)
    ).all()
    candidate_ids = [row.id for row in rows]
    latest: dict[str, Interview] = {}
    if candidate_ids:
        interviews = db.scalars(
            select(Interview)
            .where(Interview.candidate_id.in_(candidate_ids), Interview.mode == "remote")
            .order_by(Interview.candidate_id, Interview.started_at.desc().nullslast(), Interview.id.desc())
        ).all()
        for interview in interviews:
            latest.setdefault(interview.candidate_id, interview)
    titles = _job_titles(db, {row.applied_job_id for row in rows if row.applied_job_id})
    return {
        "items": [
            {
                "id": row.id,
                "name": row.name,
                "display_email": row.display_email,
                "display_phone": row.display_phone,
                "job_title": row.job_title,
                "applied_job_id": row.applied_job_id,
                "applied_job_title": titles.get(row.applied_job_id),
                "city": row.city,
                "salary": row.salary,
                "work_years": row.work_years,
                "tags": list(row.tags or []),
                "status": row.status,
                "stage": row.stage,
                "created_at": row.created_at,
                "last_interview_status": latest[row.id].status if row.id in latest else None,
                "last_interview_at": latest[row.id].started_at if row.id in latest else None,
            }
            for row in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def get_candidate_detail(db: Session, current: User, candidate_id: str) -> dict[str, Any]:
    candidate = db.get(Candidate, candidate_id)
    if candidate is None or candidate.tenant_id != current.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "候选人不存在")
    ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    resumes = db.scalars(
        select(Resume).where(Resume.candidate_id == candidate.id).order_by(Resume.created_at.desc()).limit(20)
    ).all()
    interviews = db.scalars(
        select(Interview)
        .where(Interview.candidate_id == candidate.id, Interview.mode == "remote")
        .order_by(Interview.started_at.desc().nullslast(), Interview.id.desc())
        .limit(20)
    ).all()
    rounds = db.scalars(
        select(InterviewRound)
        .where(InterviewRound.candidate_id == candidate.id)
        .order_by(InterviewRound.scheduled_at.desc().nullslast(), InterviewRound.id.desc())
        .limit(20)
    ).all()
    offers = db.scalars(
        select(Offer).where(Offer.candidate_id == candidate.id).order_by(Offer.created_at.desc()).limit(20)
    ).all()
    job_ids = {candidate.applied_job_id} if candidate.applied_job_id else set()
    job_ids.update(row.job_id for row in interviews)
    job_ids.update(row.job_id for row in rounds)
    job_ids.update(row.job_id for row in offers)
    titles = _job_titles(db, job_ids)
    return {
        "id": candidate.id,
        "name": candidate.name,
        "display_email": candidate.display_email,
        "display_phone": candidate.display_phone,
        "job_title": candidate.job_title,
        "applied_job_id": candidate.applied_job_id,
        "applied_job_title": titles.get(candidate.applied_job_id),
        "city": candidate.city,
        "salary": candidate.salary,
        "work_years": candidate.work_years,
        "tags": list(candidate.tags or []),
        "status": candidate.status,
        "stage": candidate.stage,
        "is_blacklisted": candidate.is_blacklisted,
        "blacklist_reason": candidate.blacklist_reason,
        "created_at": candidate.created_at,
        "resumes": [
            {
                "id": row.id,
                "file_name": row.file_name,
                "applied_job_id": row.applied_job_id,
                "applied_job_title": titles.get(row.applied_job_id),
                "job_title": row.job_title,
                "source": row.source,
                "parse_status": row.parse_status,
                "created_at": row.created_at,
                "skills": (row.parsed_data or {}).get("skills") or [],
            }
            for row in resumes
        ],
        "interview_history": [
            {
                "id": row.id,
                "job_id": row.job_id,
                "job_title": titles.get(row.job_id),
                "status": row.status,
                "mode": row.mode,
                "started_at": row.started_at,
                "finished_at": row.finished_at,
                "summary": row.summary,
            }
            for row in interviews
        ],
        "schedule_history": [
            {
                "id": row.id,
                "job_id": row.job_id,
                "job_title": titles.get(row.job_id),
                "stage": row.stage,
                "status": row.status,
                "scheduled_at": row.scheduled_at.replace(tzinfo=UTC) if row.scheduled_at else None,
                "scheduled_end_at": row.scheduled_end_at.replace(tzinfo=UTC) if row.scheduled_end_at else None,
                "calendar_status": row.calendar_status,
            }
            for row in rounds
        ],
        "offers": [
            {
                "id": row.id,
                "job_id": row.job_id,
                "job_title": titles.get(row.job_id),
                "status": row.status,
                "delivery_status": row.delivery_status,
                "created_at": row.created_at,
                "sent_at": row.sent_at,
            }
            for row in offers
        ],
    }


def list_positions(
    db: Session,
    current: User,
    *,
    status: str | None = None,
    keyword: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    limit, offset = _page(limit, offset)
    if status is not None and status not in _JOB_STATUSES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "不支持的岗位状态")
    stmt = _scoped_jobs(db, current)
    stmt = apply_q_ilike(stmt, keyword, Job.title)
    if status is not None:
        stmt = stmt.where(Job.status == status)
    total = _count(db, stmt)
    rows = db.scalars(stmt.order_by(Job.created_at.desc(), Job.id.asc()).limit(limit).offset(offset)).all()
    candidate_count_stmt = _scoped_candidates(db, current).where(
        Candidate.applied_job_id.in_([row.id for row in rows])
    ) if rows else None
    candidate_count_subquery = candidate_count_stmt.subquery() if candidate_count_stmt is not None else None
    candidate_counts = (
        dict(
            db.execute(
                select(
                    candidate_count_subquery.c.applied_job_id,
                    func.count(candidate_count_subquery.c.id),
                )
                .select_from(candidate_count_subquery)
                .group_by(candidate_count_subquery.c.applied_job_id)
            ).all()
        )
        if candidate_count_subquery is not None
        else {}
    )
    return {
        "items": [
            {
                "id": row.id,
                "title": row.title,
                "level": row.level,
                "status": row.status,
                "publish_status": row.publish_status,
                "candidate_count": int(candidate_counts.get(row.id, 0)),
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
            for row in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _visible_interview(db: Session, current: User, interview_id: str) -> tuple[Interview, Candidate, Job]:
    interview = db.get(Interview, interview_id)
    if interview is None or interview.tenant_id != current.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "面试不存在")
    candidate = db.get(Candidate, interview.candidate_id)
    job = db.get(Job, interview.job_id)
    if candidate is None or job is None:
        raise HTTPException(status.HTTP_410_GONE, "面试关联的候选人或岗位不存在")
    ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    return interview, candidate, job


def _visible_offer(db: Session, current: User, offer_id: str) -> tuple[Offer, Candidate, Job]:
    offer = db.get(Offer, offer_id)
    if offer is None or offer.tenant_id != current.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Offer 不存在")
    candidate = db.get(Candidate, offer.candidate_id)
    job = db.get(Job, offer.job_id)
    if candidate is None or job is None:
        raise HTTPException(status.HTTP_410_GONE, "Offer 关联的候选人或岗位不存在")
    ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    return offer, candidate, job


def _visible_round(db: Session, current: User, round_id: str) -> tuple[InterviewRound, Candidate, Job]:
    round_row = db.get(InterviewRound, round_id)
    if round_row is None or round_row.tenant_id != current.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "面试轮次不存在")
    candidate = db.get(Candidate, round_row.candidate_id)
    job = db.get(Job, round_row.job_id)
    if candidate is None or job is None:
        raise HTTPException(status.HTTP_410_GONE, "面试轮次关联的候选人或岗位不存在")
    ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    return round_row, candidate, job


def preview_interview_round_email_data(
    db: Session,
    current: User,
    round_id: str,
) -> dict[str, Any]:
    round_row, _candidate, _job = _visible_round(db, current, round_id)
    if round_row.candidate_email_status in ("queued", "sending"):
        raise HTTPException(status.HTTP_409_CONFLICT, "候选人邮件正在发送，暂不能重新预览")
    if round_row.status == "cancelled" and round_row.candidate_email_kind != "cancellation":
        raise HTTPException(status.HTTP_409_CONFLICT, "当前没有待确认的面试取消邮件")
    if round_row.status != "cancelled" and round_row.candidate_email_kind == "cancellation":
        raise HTTPException(status.HTTP_409_CONFLICT, "当前轮次没有待确认的面试排期邮件")
    if not round_row.notify_email or not round_row.candidate_email_subject or not round_row.candidate_email_text:
        raise HTTPException(status.HTTP_409_CONFLICT, "当前轮次没有待确认的候选人邮件")
    return {
        "round_id": round_row.id,
        "candidate_name": _candidate.name,
        "job_title": _job.title,
        "recipient_email": round_row.notify_email,
        "subject": round_row.candidate_email_subject,
        "text": round_row.candidate_email_text,
        "html": round_row.candidate_email_html,
        "kind": round_row.candidate_email_kind,
        "status": round_row.candidate_email_status,
        "error": round_row.candidate_email_error,
        "confirmation_required": True,
    }


def confirm_interview_round_email_data(
    db: Session,
    current: User,
    round_id: str,
    confirmation: str,
) -> dict[str, Any]:
    round_row, _candidate, _job = _visible_round(db, current, round_id)
    if confirmation != "确认发送":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请先预览并明确回复“确认发送”")
    if round_row.candidate_email_status in ("queued", "sending"):
        raise HTTPException(status.HTTP_409_CONFLICT, "候选人邮件正在发送，请勿重复提交")
    if round_row.status == "cancelled" and round_row.candidate_email_kind != "cancellation":
        raise HTTPException(status.HTTP_409_CONFLICT, "当前没有待确认的面试取消邮件")
    if round_row.status != "cancelled" and round_row.candidate_email_kind == "cancellation":
        raise HTTPException(status.HTTP_409_CONFLICT, "当前轮次没有待确认的面试排期邮件")
    if not round_row.notify_email or not round_row.candidate_email_subject or not round_row.candidate_email_text:
        raise HTTPException(status.HTTP_409_CONFLICT, "请先预览候选人邮件，再确认发送")
    round_row.candidate_email_status = "queued"
    round_row.candidate_email_error = None
    write_audit(
        db,
        actor=current,
        entity_type="interview_round",
        entity_id=round_row.id,
        action="confirm_candidate_email",
        detail={"source": "mcp", "kind": round_row.candidate_email_kind},
        ip="mcp",
        user_agent="freeaihr-mcp",
    )
    db.commit()
    try:
        from app.workers.tasks.round_notification import send_candidate_email

        send_candidate_email.delay(round_row.id)
    except Exception as exc:  # noqa: BLE001
        round_row.candidate_email_status = "failed"
        round_row.candidate_email_error = "邮件任务提交失败，请稍后重新确认"
        db.commit()
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            round_row.candidate_email_error,
        ) from exc
    return {
        "round_id": round_row.id,
        "candidate_email_status": round_row.candidate_email_status,
    }


def preview_interview_invite(db: Session, current: User, interview_id: str) -> dict[str, Any]:
    interview, candidate, job = _visible_interview(db, current, interview_id)
    if interview.mode != "remote":
        raise HTTPException(status.HTTP_409_CONFLICT, "只有远程 AI 面试可以发送邀请邮件")
    recipient = (interview.notify_email or candidate.display_email or "").strip()
    if not recipient or "@" not in recipient:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "候选人没有可用的收件邮箱")
    token = decrypt(interview.invite_token_encrypted or "")
    if not token or hash_invite_token(token) != interview.invite_token_hash:
        raise HTTPException(status.HTTP_409_CONFLICT, "面试邀请链接凭据不可用，请重新生成邀请")
    smtp = get_active_account(db, interview.tenant_id, interview.created_by)
    sender_name = smtp.from_name if smtp and smtp.from_name else "拾光伴学招聘团队"
    contact_values = recruitment_contact_values(
        db,
        tenant_id=interview.tenant_id,
        created_by=interview.created_by,
        fallback_name=sender_name,
    )
    rendered = render_template(
        db,
        interview.tenant_id,
        "interview_invite",
        {
            "candidate_name": candidate.name,
            "job_title": job.title,
            # 预览只展示邮件结构，不能把候选人实际访问凭据带入专家上下文。
            "invite_url": f"{public_origin()}/i/<面试专属链接>",
            "expires_at": interview.expires_at.strftime("%Y-%m-%d %H:%M") if interview.expires_at else "无截止时间",
            "question_count": interview.question_count,
            "interview_mode": "语音 AI 面试" if interview.modality == "voice" else "文字 AI 面试",
            "interview_details": "候选人通过专属链接在线完成答题。",
            "sender_name": sender_name,
            **contact_values,
        },
    )
    return {
        "interview_id": interview.id,
        "candidate_name": candidate.name,
        "job_title": job.title,
        "recipient_email": recipient,
        "subject": rendered.subject,
        "text": rendered.text,
        "html": rendered.html,
        "delivery_status": interview.invite_email_status,
        "confirmation_required": True,
    }


def confirm_interview_invite(
    db: Session,
    current: User,
    interview_id: str,
    confirmation: str,
) -> dict[str, Any]:
    interview, candidate, _job = _visible_interview(db, current, interview_id)
    if confirmation != "确认发送":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请先预览并明确回复“确认发送”")
    # 发送中的任务不能重复入队；已发送邮件仍需再次预览并明确确认才可重发。
    if interview.invite_email_status in ("queued", "sending"):
        raise HTTPException(status.HTTP_409_CONFLICT, "面试邀请邮件正在发送")
    if interview.mode != "remote":
        raise HTTPException(status.HTTP_409_CONFLICT, "只有远程 AI 面试可以发送邀请邮件")
    recipient = (interview.notify_email or candidate.display_email or "").strip()
    if not recipient or "@" not in recipient:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "候选人没有可用的收件邮箱")
    token = decrypt(interview.invite_token_encrypted or "")
    if not token or hash_invite_token(token) != interview.invite_token_hash:
        raise HTTPException(status.HTTP_409_CONFLICT, "面试邀请链接凭据不可用，请重新生成邀请")
    interview.invite_email_status = "queued"
    interview.invite_email_error = None
    db.commit()
    try:
        from app.workers.tasks.email import send_invite_email

        send_invite_email.delay(interview.id, token)
    except Exception as exc:  # noqa: BLE001
        interview.invite_email_status = "failed"
        interview.invite_email_error = "邮件任务提交失败，请稍后重试"
        db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, interview.invite_email_error) from exc
    return {"interview_id": interview.id, "delivery_status": interview.invite_email_status}


def preview_offer(db: Session, current: User, offer_id: str) -> dict[str, Any]:
    offer, candidate, job = _visible_offer(db, current, offer_id)
    if offer.status != "draft" or offer.delivery_status in ("queued", "sending", "sent"):
        raise HTTPException(status.HTTP_409_CONFLICT, "Offer 已进入发送流程，不能重新预览")
    try:
        prepare_offer_email(
            db,
            offer,
            # MCP 代操作时也沿用 Offer 创建人的 SMTP，避免预览和实际发送不一致。
            smtp=get_active_account(db, offer.tenant_id, offer.created_by),
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    db.commit()
    response_token = current_response_token(offer)
    preview_text = offer.text_snapshot
    preview_html = offer.html_snapshot
    if response_token:
        actual_url = f"{public_origin()}/o/{response_token}"
        preview_url = f"{public_origin()}/o/<Offer确认链接>"
        preview_text = preview_text.replace(actual_url, preview_url) if preview_text else preview_text
        preview_html = preview_html.replace(actual_url, preview_url) if preview_html else preview_html
    return {
        "offer_id": offer.id,
        "candidate_name": candidate.name,
        "job_title": job.title,
        "recipient_email": offer.recipient_email,
        "subject": offer.subject_snapshot,
        "text": preview_text,
        "html": preview_html,
        "delivery_status": offer.delivery_status,
        "has_pdf": bool(offer.offer_letter_storage_key),
        "confirmation_required": True,
    }


def confirm_offer(db: Session, current: User, offer_id: str, confirmation: str) -> dict[str, Any]:
    offer, _candidate, _job = _visible_offer(db, current, offer_id)
    if confirmation != "确认发送":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请先预览并明确回复“确认发送”")
    # Offer 只有 draft 且已生成预览快照时允许进入邮件队列。
    if offer.status != "draft":
        raise HTTPException(status.HTTP_409_CONFLICT, "只有拟发 Offer 可以发送")
    if offer.delivery_status == "sent":
        raise HTTPException(status.HTTP_409_CONFLICT, "Offer 邮件已经发送成功")
    if offer.delivery_status in ("queued", "sending"):
        raise HTTPException(status.HTTP_409_CONFLICT, "Offer 邮件正在发送")
    if offer.delivery_status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "请先预览 Offer，再确认发送")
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
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, offer.delivery_error) from exc
    return {"offer_id": offer.id, "delivery_status": offer.delivery_status}
