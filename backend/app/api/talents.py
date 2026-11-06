"""人才库 API。EPIC-04 P0:以候选人为主视角的聚合视图 + 运营动作。

接口分组:
- ``GET  /talents``                  — 候选人列表(以 Candidate 为粒度)
- ``GET  /talents/{id}``             — 主档案聚合(简历 / 面试 / 匹配 / 标签 / 分组 / 最近备注)
- ``GET  /talents/{id}/timeline``    — 统一时间线
- ``PUT  /talents/{id}/tags``        — 整体覆盖标签数组
- ``POST /talents/{id}/blacklist``   — 加入黑名单
- ``DELETE /talents/{id}/blacklist`` — 移出黑名单
- ``GET / POST /talents/{id}/notes`` — 备注
- ``GET / POST /talent-groups``      — 分组管理
- ``DELETE /talent-groups/{id}``     — 删除分组
- ``POST / DELETE /talent-groups/{id}/members`` — 分组成员

设计:
- 列表 / 详情走 ``view_reports`` 权限,viewer 即可查看
- 运营动作走 ``write_resumes`` 权限(HR / admin)
- 全部走 ``get_org_scope`` 数据范围过滤,接到 EPIC-01
- 所有写动作落审计,接到 EPIC-02
"""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api._pagination import PageOut, apply_q_ilike, count_total, paginate_params
from app.api.auth import get_current_user
from app.domain.models import (
    Candidate,
    CandidateGroup,
    CandidateGroupMember,
    CandidateNote,
    Interview,
    InterviewStage,
    Job,
    Resume,
    ResumeJobMatch,
    User,
)
from app.infra.db import get_db
from app.infra.storage import build_object_store
from app.services.audit import write_audit
from app.services.permissions import (
    PERM_DELETE_RESUMES,
    PERM_VIEW_REPORTS,
    PERM_WRITE_RESUMES,
    apply_org_filter,
    ensure_can_see,
    get_org_scope,
    require_permission,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/talents", tags=["talents"])
groups_router = APIRouter(prefix="/talent-groups", tags=["talents"])

# 招聘阶段(人工维护)。与 candidates.status(active/archived)、
# interviews.status(单场面试事实)语义独立,前端展示中文标签。
STAGES: tuple[str, ...] = (
    "pending_contact",  # 待沟通
    "contacted",  # 已沟通
    "scheduled",  # 已约面
    "interviewing",  # 面试中
    "passed",  # 已通过
    "rejected",  # 已淘汰
    "offer_pending",  # 待入职
    "onboarded",  # 已入职
)


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _touch_last_active(c: Candidate) -> None:
    c.last_active_at = _utcnow_naive()


# ============ schemas ============


class TagsIn(BaseModel):
    tags: list[str] = Field(default_factory=list)

    @field_validator("tags")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for raw in v:
            s = (raw or "").strip()
            if not s:
                continue
            if len(s) > 32:
                s = s[:32]
            if s not in out:
                out.append(s)
            if len(out) >= 20:
                break  # 上限 20 个标签,避免无限增长
        return out


class StageIn(BaseModel):
    """人工设置候选人招聘阶段,仅接受 STAGES 内的取值。"""

    stage: str
    onboard_job_id: str | None = Field(None, max_length=36)
    onboard_date: date | None = None

    @field_validator("stage")
    @classmethod
    def _known_stage(cls, v: str) -> str:
        s = (v or "").strip()
        if s not in STAGES:
            raise ValueError(f"未知招聘阶段: {s}")
        return s


class BlacklistIn(BaseModel):
    reason: str = Field(default="", max_length=512)


class NoteIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


class GroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=512)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        return v.strip()


class GroupMemberIn(BaseModel):
    candidate_ids: list[str] = Field(min_length=1, max_length=200)


class TalentListItem(BaseModel):
    id: str
    name: str
    display_email: str | None
    display_phone: str | None
    org_unit_id: str | None
    # 结构化画像及最近一份简历对应的真实应聘岗位。
    job_title: str | None = None
    applied_job_id: str | None = None
    applied_job_title: str | None = None
    city: str | None = None
    salary: str | None = None
    work_years: str | None = None
    tags: list[str]
    status: str
    # 人工维护的招聘阶段,见 STAGES
    stage: str
    is_blacklisted: bool
    blacklist_reason: str | None
    last_active_at: datetime | None
    created_at: datetime
    delivery_at: datetime | None
    source_email: str | None
    resume_count: int
    interview_count: int
    last_interview_status: str | None
    last_interview_at: datetime | None
    top_match_job_title: str | None
    top_match_score: int | None
    groups: list[str] = []


class TalentDetail(BaseModel):
    id: str
    name: str
    display_email: str | None
    display_phone: str | None
    org_unit_id: str | None
    # 结构化画像及最近一份简历对应的真实应聘岗位。
    job_title: str | None = None
    applied_job_id: str | None = None
    applied_job_title: str | None = None
    city: str | None = None
    salary: str | None = None
    work_years: str | None = None
    tags: list[str]
    status: str
    # 人工维护的招聘阶段,见 STAGES
    stage: str
    is_blacklisted: bool
    blacklist_reason: str | None
    blacklisted_at: datetime | None
    blacklisted_by: str | None
    last_active_at: datetime | None
    created_at: datetime
    resumes: list[dict[str, Any]]
    interviews: list[dict[str, Any]]
    matches: list[dict[str, Any]]
    groups: list[dict[str, Any]]
    recent_notes: list[dict[str, Any]]


class TimelineEvent(BaseModel):
    """统一时间线事件。``kind`` 决定 UI 图标 / 颜色;``ref`` 可指向详情链接。"""

    at: datetime
    kind: str
    title: str
    detail: dict[str, Any] | None = None
    ref: dict[str, str] | None = None


class GroupOut(BaseModel):
    id: str
    name: str
    description: str | None
    member_count: int
    created_at: datetime
    updated_at: datetime


class NoteOut(BaseModel):
    id: str
    author_id: str
    author_email: str
    content: str
    created_at: datetime


# ============ helpers ============


def _get_candidate(
    db: Session, *, candidate_id: str, current: User
) -> Candidate:
    c = db.get(Candidate, candidate_id)
    if not c or c.tenant_id != current.tenant_id:
        raise HTTPException(404, "候选人不存在")
    ensure_can_see(get_org_scope(db, current), c.org_unit_id)
    return c


def _serialize_resume(r: Resume, applied_job_title: str | None) -> dict[str, Any]:
    return {
        "id": r.id,
        "file_name": r.file_name,
        "applied_job_id": r.applied_job_id,
        "applied_job_title": applied_job_title,
        # job_title 保留简历文件名中的原始岗位文字，岗位改名后仍可追溯。
        "job_title": r.job_title,
        "source": r.source,
        "parse_status": r.parse_status,
        "created_at": r.created_at,
        "received_at": r.received_at,
        "source_email": r.source_email,
        "delivery_at": r.received_at or r.created_at,
        "skills": (r.parsed_data or {}).get("skills") or [],
    }


def _serialize_interview(i: Interview, job_title: str | None) -> dict[str, Any]:
    summary = i.summary or {}
    rec = summary.get("recommendation") if isinstance(summary, dict) else None
    return {
        "id": i.id,
        "job_id": i.job_id,
        "job_title": job_title,
        "mode": i.mode,
        "modality": i.modality,
        "status": i.status,
        "recommendation": rec,
        "started_at": i.started_at,
        "finished_at": i.finished_at,
    }


def _serialize_match(m: ResumeJobMatch, job_title: str | None) -> dict[str, Any]:
    return {
        "id": m.id,
        "resume_id": m.resume_id,
        "job_id": m.job_id,
        "job_title": job_title,
        "status": m.status,
        "score": m.score,
        "created_at": m.created_at,
    }


def _serialize_note(n: CandidateNote) -> dict[str, Any]:
    return {
        "id": n.id,
        "author_id": n.author_id,
        "author_email": n.author_email,
        "content": n.content,
        "created_at": n.created_at,
    }


def _bulk_job_titles(db: Session, job_ids: set[str]) -> dict[str, str]:
    if not job_ids:
        return {}
    rows = db.execute(
        select(Job.id, Job.title).where(Job.id.in_(job_ids))
    ).all()
    return {jid: title for jid, title in rows}


# ============ 列表 ============


@router.get(
    "",
    response_model=PageOut[TalentListItem],
    dependencies=[Depends(require_permission(PERM_VIEW_REPORTS))],
)
def list_talents(
    p: tuple[int, int, str | None] = Depends(paginate_params),
    tag: str | None = Query(default=None, description="标签精确匹配"),
    job_id: str | None = Query(default=None, description="应聘岗位 id"),
    group_id: str | None = Query(
        default=None, description="历史人才分组 id（兼容旧调用）"
    ),
    blacklisted: bool | None = Query(default=None, description="是否黑名单"),
    stage: str | None = Query(default=None, description="招聘阶段精确匹配"),
    delivery_from: date | None = Query(default=None, description="简历投递日期起"),
    delivery_to: date | None = Query(default=None, description="简历投递日期止"),
    source_email: str | None = Query(
        default=None,
        max_length=256,
        description="任一简历接收邮箱精确匹配",
    ),
    invalid: bool | None = Query(default=None, description="仅看邮箱、手机、岗位均为空"),
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> PageOut[TalentListItem]:
    """以候选人为粒度的人才库列表。

    聚合策略:简历数 / 面试数 / 最近面试 / 最高匹配分都在一条 SQL 之外用单独
    聚合查询,避免一条 join 把候选人行炸开。租户内候选人通常 ≤ 数万,这种
    "列表 ID 取出 → 聚合关联"方案的 latency 在 SQLite / PostgreSQL 上都可接受。
    """
    limit, offset, q = p
    scope = get_org_scope(db, current)

    stmt = select(Candidate).where(Candidate.tenant_id == current.tenant_id)
    latest_resume_applied_job_id = (
        select(Resume.applied_job_id)
        .where(Resume.candidate_id == Candidate.id)
        .order_by(
            func.coalesce(Resume.received_at, Resume.created_at).desc(),
            Resume.id.desc(),
        )
        .limit(1)
        .scalar_subquery()
    )
    applied_job_id = func.coalesce(
        latest_resume_applied_job_id, Candidate.applied_job_id
    )
    stmt = apply_org_filter(stmt, org_column=Candidate.org_unit_id, scope=scope)
    if delivery_from or delivery_to or source_email:
        # 人才可能有多份简历；筛选命中任一份真实投递记录，并要求邮箱与日期
        # 条件落在同一份简历上，避免“来源下拉可选但历史简历查不到”。
        matching_resume = select(Resume.id).where(
            Resume.candidate_id == Candidate.id,
            Resume.tenant_id == current.tenant_id,
        )
        delivery_at = func.coalesce(Resume.received_at, Resume.created_at)
        if delivery_from:
            matching_resume = matching_resume.where(
                delivery_at >= datetime.combine(delivery_from, time.min)
            )
        if delivery_to:
            # 日期筛选采用次日排他边界，包含结束日全天。
            matching_resume = matching_resume.where(
                delivery_at
                < datetime.combine(delivery_to + timedelta(days=1), time.min)
            )
        if source_email:
            matching_resume = matching_resume.where(
                Resume.source_email == source_email.strip()
            )
        stmt = stmt.where(matching_resume.exists())
    if invalid is True:
        # 无效简历仅指邮箱、手机、岗位三项同时缺失，缺少其中一项仍保留为有效。
        stmt = stmt.where(
            and_(
                or_(
                    Candidate.display_email.is_(None),
                    func.trim(Candidate.display_email) == "",
                ),
                or_(
                    Candidate.display_phone.is_(None),
                    func.trim(Candidate.display_phone) == "",
                ),
                applied_job_id.is_(None),
                or_(
                    Candidate.job_title.is_(None),
                    func.trim(Candidate.job_title) == "",
                ),
            )
        )
    if q:
        stmt = apply_q_ilike(
            stmt, q, Candidate.name, Candidate.display_email, Candidate.display_phone
        )
    if blacklisted is True:
        stmt = stmt.where(Candidate.is_blacklisted.is_(True))
    elif blacklisted is False:
        stmt = stmt.where(Candidate.is_blacklisted.is_(False))
    if stage:
        if stage not in STAGES:
            raise HTTPException(400, f"未知招聘阶段: {stage}")
        stmt = stmt.where(Candidate.stage == stage)
    if job_id:
        stmt = stmt.where(applied_job_id == job_id)
    if group_id:
        # 旧人才分组只做接口兼容；新页面已统一按真实应聘岗位筛选。
        member = select(CandidateGroupMember.candidate_id).where(
            CandidateGroupMember.group_id == group_id,
            CandidateGroupMember.candidate_id == Candidate.id,
        )
        stmt = stmt.where(member.exists())

    total = count_total(db, stmt)
    # 按最近一份简历的投递时间倒序，邮箱取收件时间、手动上传取创建时间；
    # 必须在分页前排序，避免备注或面试活动将旧投递顶到前面。
    latest_delivery = (
        select(
            Resume.candidate_id,
            func.max(func.coalesce(Resume.received_at, Resume.created_at)).label("delivery_at"),
        )
        .where(Resume.tenant_id == current.tenant_id)
        .group_by(Resume.candidate_id)
        .subquery()
    )
    stmt = stmt.outerjoin(
        latest_delivery, latest_delivery.c.candidate_id == Candidate.id
    ).order_by(
        latest_delivery.c.delivery_at.desc().nullslast(),
        Candidate.created_at.desc(),
        Candidate.id.desc(),
    )
    rows = db.scalars(stmt.limit(limit).offset(offset)).all()
    # tag 过滤 — PG 上可以 SQL 端 jsonb 包含,跨方言通用做法是 Python 侧过滤(本页只有 limit 行)
    if tag:
        rows = [r for r in rows if tag in (r.tags or [])]

    cand_ids = [r.id for r in rows]
    if not cand_ids:
        return PageOut[TalentListItem](items=[], total=total, limit=limit, offset=offset)

    # 聚合:简历数 / 面试数 / 最近面试 / 最高匹配
    resume_counts = dict(
        db.execute(
            select(Resume.candidate_id, func.count(Resume.id))
            .where(Resume.candidate_id.in_(cand_ids))
            .group_by(Resume.candidate_id)
        ).all()
    )
    latest_resume_rows = db.execute(
        select(Resume)
        .where(Resume.candidate_id.in_(cand_ids))
        .order_by(
            Resume.candidate_id,
            func.coalesce(Resume.received_at, Resume.created_at).desc(),
            Resume.id.desc(),
        )
    ).scalars().all()
    latest_resume_map: dict[str, Resume] = {}
    for resume in latest_resume_rows:
        latest_resume_map.setdefault(resume.candidate_id, resume)
    # 旧记录可能只保存了简历岗位，主页仍应展示最近一份简历的真实关联。
    applied_job_id_map = {
        candidate.id: (
            latest_resume_map[candidate.id].applied_job_id or candidate.applied_job_id
            if candidate.id in latest_resume_map
            else candidate.applied_job_id
        )
        for candidate in rows
    }
    interview_rows = db.execute(
        select(
            Interview.candidate_id,
            func.count(Interview.id),
            func.max(Interview.started_at),
        )
        .where(
            Interview.candidate_id.in_(cand_ids),
            Interview.mode == "remote",
        )
        .group_by(Interview.candidate_id)
    ).all()
    iv_count_map = {cid: int(cnt) for cid, cnt, _ in interview_rows}
    iv_last_at_map = {cid: latest for cid, _, latest in interview_rows}

    # 最近面试的 status:再查一次"按候选人取最新一条面试的 status"
    iv_status_map: dict[str, str] = {}
    if iv_count_map:
        iv_status_rows = db.execute(
            select(Interview.candidate_id, Interview.status, Interview.started_at)
            .where(
                Interview.candidate_id.in_(iv_count_map.keys()),
                Interview.mode == "remote",
            )
            .order_by(Interview.candidate_id, Interview.started_at.desc())
        ).all()
        seen: set[str] = set()
        for cid, status_, _ in iv_status_rows:
            if cid in seen:
                continue
            iv_status_map[cid] = status_
            seen.add(cid)

    # 最高匹配 — 需要 candidate_id,通过 resume 关联;P0 用 join 取每个候选人的最高 score
    top_match_rows = db.execute(
        select(
            Resume.candidate_id,
            ResumeJobMatch.job_id,
            ResumeJobMatch.score,
        )
        .join(ResumeJobMatch, ResumeJobMatch.resume_id == Resume.id)
        .where(
            Resume.candidate_id.in_(cand_ids),
            ResumeJobMatch.status == "done",
            ResumeJobMatch.score.is_not(None),
        )
        .order_by(Resume.candidate_id, ResumeJobMatch.score.desc())
    ).all()
    top_match_map: dict[str, tuple[str, int]] = {}
    for cid, jid, score in top_match_rows:
        if cid in top_match_map:
            continue
        top_match_map[cid] = (jid, int(score))
    job_titles = _bulk_job_titles(db, {jid for jid, _ in top_match_map.values()})
    applied_job_titles = _bulk_job_titles(
        db, {job_id for job_id in applied_job_id_map.values() if job_id}
    )

    # 旧人才分组仅为兼容历史接口保留，列表主归属改用真实应聘岗位。
    group_name_rows = db.execute(
        select(CandidateGroupMember.candidate_id, CandidateGroup.name)
        .join(CandidateGroup, CandidateGroup.id == CandidateGroupMember.group_id)
        .where(CandidateGroupMember.candidate_id.in_(cand_ids))
        .order_by(CandidateGroup.created_at.asc())
    ).all()
    groups_map: dict[str, list[str]] = {}
    for cid, gname in group_name_rows:
        groups_map.setdefault(cid, []).append(gname)

    items = [
        TalentListItem(
            id=r.id,
            name=r.name,
            display_email=r.display_email,
            display_phone=r.display_phone,
            org_unit_id=r.org_unit_id,
            job_title=r.job_title,
            applied_job_id=applied_job_id_map[r.id],
            applied_job_title=applied_job_titles.get(applied_job_id_map[r.id]),
            city=r.city,
            salary=r.salary,
            work_years=r.work_years,
            tags=list(r.tags or []),
            status=r.status,
            stage=r.stage,
            is_blacklisted=r.is_blacklisted,
            blacklist_reason=r.blacklist_reason,
            last_active_at=r.last_active_at,
            created_at=r.created_at,
            delivery_at=(
                (latest_resume_map[r.id].received_at or latest_resume_map[r.id].created_at)
                if r.id in latest_resume_map
                else None
            ),
            source_email=(
                latest_resume_map[r.id].source_email
                if r.id in latest_resume_map
                else None
            ),
            resume_count=int(resume_counts.get(r.id, 0)),
            interview_count=int(iv_count_map.get(r.id, 0)),
            last_interview_status=iv_status_map.get(r.id),
            last_interview_at=iv_last_at_map.get(r.id),
            top_match_job_title=(
                job_titles.get(top_match_map[r.id][0])
                if r.id in top_match_map
                else None
            ),
            top_match_score=top_match_map[r.id][1] if r.id in top_match_map else None,
            groups=groups_map.get(r.id, []),
        )
        for r in rows
    ]
    # tag 过滤导致的 total 修正:更准确的总数需要再算一遍 — 但 tag 是次要筛选,
    # 这里返回原始 total,前端 UI 已经显示"当前页 N 条"。
    return PageOut[TalentListItem](
        items=items, total=total, limit=limit, offset=offset
    )


@router.get(
    "/source-emails",
    response_model=list[str],
    dependencies=[Depends(require_permission(PERM_VIEW_REPORTS))],
)
def list_source_emails(
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[str]:
    """返回当前组织数据范围内已落库的接收邮箱，不读取邮箱账号配置。"""
    stmt = (
        select(Resume.source_email)
        .join(Candidate, Candidate.id == Resume.candidate_id)
        .where(
            Resume.tenant_id == current.tenant_id,
            Resume.source_email.is_not(None),
            func.trim(Resume.source_email) != "",
        )
    )
    stmt = apply_org_filter(
        stmt,
        org_column=Candidate.org_unit_id,
        scope=get_org_scope(db, current),
    )
    return list(db.scalars(stmt.distinct().order_by(Resume.source_email)).all())


# ============ 详情 ============


@router.get(
    "/{candidate_id}",
    response_model=TalentDetail,
    dependencies=[Depends(require_permission(PERM_VIEW_REPORTS))],
)
def get_talent(
    candidate_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> TalentDetail:
    c = _get_candidate(db, candidate_id=candidate_id, current=current)

    resumes = db.scalars(
        select(Resume)
        .where(Resume.candidate_id == c.id)
        .order_by(
            func.coalesce(Resume.received_at, Resume.created_at).desc(),
            Resume.id.desc(),
        )
        .limit(20)
    ).all()
    latest_resume = resumes[0] if resumes else None
    applied_job_id = (
        latest_resume.applied_job_id or c.applied_job_id
        if latest_resume is not None
        else c.applied_job_id
    )
    interviews = db.scalars(
        select(Interview)
        .where(
            Interview.candidate_id == c.id,
            Interview.mode == "remote",
        )
        .order_by(Interview.started_at.desc().nullslast(), Interview.id.desc())
        .limit(20)
    ).all()
    job_ids = {i.job_id for i in interviews}
    job_ids.update(r.applied_job_id for r in resumes if r.applied_job_id)
    if c.applied_job_id:
        job_ids.add(c.applied_job_id)
    matches = db.execute(
        select(ResumeJobMatch, Resume.candidate_id)
        .join(Resume, ResumeJobMatch.resume_id == Resume.id)
        .where(Resume.candidate_id == c.id)
        .order_by(ResumeJobMatch.score.desc().nullslast())
        .limit(20)
    ).all()
    job_ids.update(m.job_id for m, _ in matches)
    titles = _bulk_job_titles(db, job_ids)
    # 评分仍指向原JD，后续招聘动作应选择归并后的标准岗位，不能重新挂回历史源岗位。
    merged_jobs = dict(db.execute(select(Job.id, Job.merged_into_job_id).where(
        Job.id.in_(job_ids), Job.tenant_id == current.tenant_id, Job.merged_into_job_id.is_not(None),
    )).all())
    merged_titles = _bulk_job_titles(db, set(merged_jobs.values()))

    group_rows = db.scalars(
        select(CandidateGroup)
        .join(
            CandidateGroupMember,
            CandidateGroupMember.group_id == CandidateGroup.id,
        )
        .where(
            CandidateGroup.tenant_id == c.tenant_id,
            CandidateGroupMember.candidate_id == c.id,
        )
        .order_by(CandidateGroup.created_at.asc())
    ).all()
    notes = db.scalars(
        select(CandidateNote)
        .where(CandidateNote.candidate_id == c.id)
        .order_by(CandidateNote.created_at.desc())
        .limit(5)
    ).all()

    # 详情视为"访问"动作,落审计(EPIC-02 候选人访问日志)
    write_audit(
        db,
        actor=current,
        entity_type="candidate",
        entity_id=c.id,
        action="view",
        request=request,
    )
    db.commit()

    return TalentDetail(
        id=c.id,
        name=c.name,
        display_email=c.display_email,
        display_phone=c.display_phone,
        org_unit_id=c.org_unit_id,
        job_title=c.job_title,
        applied_job_id=applied_job_id,
        applied_job_title=titles.get(applied_job_id),
        city=c.city,
        salary=c.salary,
        work_years=c.work_years,
        tags=list(c.tags or []),
        status=c.status,
        stage=c.stage,
        is_blacklisted=c.is_blacklisted,
        blacklist_reason=c.blacklist_reason,
        blacklisted_at=c.blacklisted_at,
        blacklisted_by=c.blacklisted_by,
        last_active_at=c.last_active_at,
        created_at=c.created_at,
        resumes=[_serialize_resume(r, titles.get(r.applied_job_id)) for r in resumes],
        interviews=[
            _serialize_interview(i, titles.get(i.job_id)) for i in interviews
        ],
        matches=[{**_serialize_match(m, titles.get(m.job_id)),
                  "merged_into_job_id": merged_jobs.get(m.job_id),
                  "merged_into_job_title": merged_titles.get(merged_jobs.get(m.job_id))} for m, _ in matches],
        groups=[
            {"id": g.id, "name": g.name, "description": g.description}
            for g in group_rows
        ],
        recent_notes=[_serialize_note(n) for n in notes],
    )


# ============ 时间线 ============


@router.get(
    "/{candidate_id}/timeline",
    response_model=list[TimelineEvent],
    dependencies=[Depends(require_permission(PERM_VIEW_REPORTS))],
)
def get_timeline(
    candidate_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[TimelineEvent]:
    """聚合所有事件并按时间倒序返回。

    数据源:
    - candidate.created_at(候选人创建)
    - resume.created_at(简历上传)
    - interview.started_at(面试发起)+ interview.finished_at(面试完成)
    - candidate_notes.created_at(备注)
    - blacklist.blacklisted_at(若已加入黑名单)
    - group_member.added_at(加入分组)
    """
    c = _get_candidate(db, candidate_id=candidate_id, current=current)
    events: list[TimelineEvent] = []

    events.append(
        TimelineEvent(
            at=c.created_at,
            kind="candidate_created",
            title="候选人入库",
        )
    )

    resumes = db.scalars(
        select(Resume).where(Resume.candidate_id == c.id)
    ).all()
    for r in resumes:
        events.append(
            TimelineEvent(
                at=r.created_at,
                kind="resume_upload",
                title=f"上传简历 {r.file_name}",
                detail={"resume_id": r.id, "source": r.source},
                ref={"resume_id": r.id},
            )
        )

    interviews = db.scalars(
        select(Interview).where(
            Interview.candidate_id == c.id,
            Interview.mode == "remote",
        )
    ).all()
    job_titles = _bulk_job_titles(db, {i.job_id for i in interviews})
    for i in interviews:
        title = job_titles.get(i.job_id, "未知岗位")
        if i.started_at:
            events.append(
                TimelineEvent(
                    at=i.started_at,
                    kind="interview_start",
                    title=f"发起面试 · {title}",
                    detail={"interview_id": i.id, "status": i.status},
                    ref={"interview_id": i.id},
                )
            )
        if i.finished_at and i.status == "done":
            summary = i.summary or {}
            rec = summary.get("recommendation") if isinstance(summary, dict) else None
            events.append(
                TimelineEvent(
                    at=i.finished_at,
                    kind="interview_done",
                    title=f"面试完成 · {title}",
                    detail={
                        "interview_id": i.id,
                        "recommendation": rec,
                    },
                    ref={"interview_id": i.id},
                )
            )

    notes = db.scalars(
        select(CandidateNote).where(CandidateNote.candidate_id == c.id)
    ).all()
    for n in notes:
        events.append(
            TimelineEvent(
                at=n.created_at,
                kind="note",
                title=f"{n.author_email} 添加备注",
                detail={"content": n.content[:120]},
            )
        )

    if c.is_blacklisted and c.blacklisted_at:
        events.append(
            TimelineEvent(
                at=c.blacklisted_at,
                kind="blacklisted",
                title="加入黑名单",
                detail={"reason": c.blacklist_reason or ""},
            )
        )

    group_links = db.execute(
        select(CandidateGroupMember, CandidateGroup)
        .join(
            CandidateGroup,
            CandidateGroup.id == CandidateGroupMember.group_id,
        )
        .where(
            CandidateGroupMember.candidate_id == c.id,
            CandidateGroup.tenant_id == c.tenant_id,
        )
    ).all()
    for member, grp in group_links:
        events.append(
            TimelineEvent(
                at=member.added_at,
                kind="group_join",
                title=f"加入分组 {grp.name}",
                detail={"group_id": grp.id},
            )
        )

    events.sort(key=lambda e: e.at, reverse=True)
    return events


# ============ tags ============


@router.put(
    "/{candidate_id}/tags",
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def set_tags(
    candidate_id: str,
    body: TagsIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> dict[str, list[str]]:
    c = _get_candidate(db, candidate_id=candidate_id, current=current)
    before = list(c.tags or [])
    c.tags = body.tags
    _touch_last_active(c)
    write_audit(
        db,
        actor=current,
        entity_type="candidate",
        entity_id=c.id,
        action="update_tags",
        detail={"before": before, "after": body.tags},
        request=request,
    )
    db.commit()
    return {"tags": list(c.tags or [])}


# ============ 招聘阶段 ============


@router.put(
    "/{candidate_id}/stage",
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def set_stage(
    candidate_id: str,
    body: StageIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> dict[str, str]:
    """人工设置候选人招聘阶段(面试进度)。

    不触碰 ``status``(档案生命周期)与面试记录；入职独立记录岗位和日期，
    历史待归属流水由HR确认补全。变更写审计便于回溯。
    """
    c = _get_candidate(db, candidate_id=candidate_id, current=current)
    # 统一按岗位→候选人顺序加锁，与岗位归并保持一致，重复提交只生成一条入职流水。
    if body.stage == "onboarded":
        job = db.scalar(select(Job).where(Job.id == body.onboard_job_id).with_for_update().execution_options(populate_existing=True)) if body.onboard_job_id else None
        if not job or job.tenant_id != current.tenant_id or job.merged_into_job_id:
            raise HTTPException(400, "请明确选择入职岗位")
        ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    c = db.scalar(select(Candidate).where(Candidate.id == c.id).with_for_update().execution_options(populate_existing=True))
    if c is None:
        raise HTTPException(404, "候选人不存在")
    before = c.stage
    if before == body.stage and (body.stage != "onboarded" or db.scalar(select(InterviewStage.id).where(
        InterviewStage.candidate_id == c.id, InterviewStage.stage == "onboard", InterviewStage.job_id.is_not(None), InterviewStage.result == "passed",
    ).limit(1))):
        return {"stage": c.stage}
    # 入职独立留岗位/日期快照，后续上传简历不能改写历史入职归属。
    if body.stage == "onboarded":
        tz = ZoneInfo("Asia/Shanghai")
        onboard_date = body.onboard_date or datetime.now(tz).date()
        entered = datetime.combine(onboard_date, time.min, tzinfo=tz).astimezone(UTC).replace(tzinfo=None)
        pending = db.scalar(select(InterviewStage).where(
            InterviewStage.candidate_id == c.id, InterviewStage.stage == "onboard",
            InterviewStage.job_id.is_(None), InterviewStage.result == "passed",
        ).order_by(InterviewStage.entered_at.desc()).limit(1)) if before == "onboarded" else None
        if pending:
            pending.job_id, pending.entered_at, pending.note = job.id, entered, "HR补全历史入职岗位及日期"
        else:
            db.add(InterviewStage(tenant_id=current.tenant_id, candidate_id=c.id, job_id=job.id,
                                  stage="onboard", entered_at=entered, result="passed", note="HR确认入职"))
    c.stage = body.stage
    _touch_last_active(c)
    write_audit(
        db,
        actor=current,
        entity_type="candidate",
        entity_id=c.id,
        action="update_stage",
        detail={"before": before, "after": body.stage, "onboard_job_id": body.onboard_job_id, "onboard_date": str(body.onboard_date) if body.onboard_date else None},
        request=request,
    )
    db.commit()
    return {"stage": c.stage}


# ============ blacklist ============


@router.post(
    "/{candidate_id}/blacklist",
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def add_blacklist(
    candidate_id: str,
    body: BlacklistIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> dict[str, Any]:
    c = _get_candidate(db, candidate_id=candidate_id, current=current)
    c.is_blacklisted = True
    c.blacklist_reason = body.reason or None
    c.blacklisted_at = _utcnow_naive()
    c.blacklisted_by = current.id
    _touch_last_active(c)
    write_audit(
        db,
        actor=current,
        entity_type="candidate",
        entity_id=c.id,
        action="blacklist",
        detail={"reason": body.reason or ""},
        request=request,
    )
    db.commit()
    return {
        "is_blacklisted": True,
        "blacklist_reason": c.blacklist_reason,
        "blacklisted_at": c.blacklisted_at,
    }


@router.delete(
    "/{candidate_id}/blacklist",
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def remove_blacklist(
    candidate_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> dict[str, Any]:
    c = _get_candidate(db, candidate_id=candidate_id, current=current)
    prev_reason = c.blacklist_reason
    c.is_blacklisted = False
    c.blacklist_reason = None
    c.blacklisted_at = None
    c.blacklisted_by = None
    _touch_last_active(c)
    write_audit(
        db,
        actor=current,
        entity_type="candidate",
        entity_id=c.id,
        action="unblacklist",
        detail={"prev_reason": prev_reason},
        request=request,
    )
    db.commit()
    return {"is_blacklisted": False}


@router.delete(
    "/{candidate_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_permission(PERM_DELETE_RESUMES))],
)
async def delete_candidate(
    candidate_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> None:
    """删除单个候选人及其关联数据(简历/面试/分组/备注,外键 CASCADE)。

    设计:
    - 先删简历的对象存储文件(数据库外不归 DB 管),再删 candidates 记录,
      其余关联由 CASCADE 自动清理。
    - 审计落 ``candidate/delete``。
    """
    c = _get_candidate(db, candidate_id=candidate_id, current=current)

    # 1. 先删该候选人名下的简历对象存储文件(数据库外的实体)
    for r in db.scalars(select(Resume).where(Resume.candidate_id == c.id)).all():
        try:
            await build_object_store().delete(r.storage_key)
        except Exception as e:  # noqa: BLE001 — 存储删除失败不阻塞 DB 删除
            logger.warning("删除候选人 %s 存储对象失败 resume=%s err=%s", c.id, r.id, e)

    write_audit(
        db,
        actor=current,
        entity_type="candidate",
        entity_id=c.id,
        action="delete",
        detail={"name": c.name},
        request=request,
    )
    db.delete(c)
    db.commit()


# ============ notes ============


@router.get(
    "/{candidate_id}/notes",
    response_model=list[NoteOut],
    dependencies=[Depends(require_permission(PERM_VIEW_REPORTS))],
)
def list_notes(
    candidate_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[NoteOut]:
    c = _get_candidate(db, candidate_id=candidate_id, current=current)
    rows = db.scalars(
        select(CandidateNote)
        .where(CandidateNote.candidate_id == c.id)
        .order_by(CandidateNote.created_at.desc())
        .limit(200)
    ).all()
    return [
        NoteOut(
            id=n.id,
            author_id=n.author_id,
            author_email=n.author_email,
            content=n.content,
            created_at=n.created_at,
        )
        for n in rows
    ]


@router.post(
    "/{candidate_id}/notes",
    response_model=NoteOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def add_note(
    candidate_id: str,
    body: NoteIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> NoteOut:
    c = _get_candidate(db, candidate_id=candidate_id, current=current)
    note = CandidateNote(
        tenant_id=c.tenant_id,
        candidate_id=c.id,
        author_id=current.id,
        author_email=current.email,
        content=body.content,
    )
    db.add(note)
    _touch_last_active(c)
    db.flush()
    write_audit(
        db,
        actor=current,
        entity_type="candidate",
        entity_id=c.id,
        action="add_note",
        detail={"note_id": note.id, "len": len(body.content)},
        request=request,
    )
    db.commit()
    db.refresh(note)
    return NoteOut(
        id=note.id,
        author_id=note.author_id,
        author_email=note.author_email,
        content=note.content,
        created_at=note.created_at,
    )


# ============ groups ============


@groups_router.get(
    "",
    response_model=list[GroupOut],
    dependencies=[Depends(require_permission(PERM_VIEW_REPORTS))],
)
def list_groups(
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[GroupOut]:
    rows = db.scalars(
        select(CandidateGroup)
        .where(CandidateGroup.tenant_id == current.tenant_id)
        .order_by(CandidateGroup.created_at.asc())
    ).all()
    if not rows:
        return []
    counts_rows = db.execute(
        select(
            CandidateGroupMember.group_id,
            func.count(CandidateGroupMember.id),
        )
        .where(CandidateGroupMember.group_id.in_([g.id for g in rows]))
        .group_by(CandidateGroupMember.group_id)
    ).all()
    counts = {gid: int(cnt) for gid, cnt in counts_rows}
    return [
        GroupOut(
            id=g.id,
            name=g.name,
            description=g.description,
            member_count=counts.get(g.id, 0),
            created_at=g.created_at,
            updated_at=g.updated_at,
        )
        for g in rows
    ]


@groups_router.post(
    "",
    response_model=GroupOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def create_group(
    body: GroupIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> GroupOut:
    g = CandidateGroup(
        tenant_id=current.tenant_id,
        name=body.name,
        description=body.description,
        created_by=current.id,
    )
    db.add(g)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "同名分组已存在") from None
    write_audit(
        db,
        actor=current,
        entity_type="candidate_group",
        entity_id=g.id,
        action="create",
        detail={"name": g.name},
        request=request,
    )
    db.commit()
    db.refresh(g)
    return GroupOut(
        id=g.id,
        name=g.name,
        description=g.description,
        member_count=0,
        created_at=g.created_at,
        updated_at=g.updated_at,
    )


@groups_router.delete(
    "/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def delete_group(
    group_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> None:
    g = db.get(CandidateGroup, group_id)
    if not g or g.tenant_id != current.tenant_id:
        raise HTTPException(404, "分组不存在")
    write_audit(
        db,
        actor=current,
        entity_type="candidate_group",
        entity_id=g.id,
        action="delete",
        detail={"name": g.name},
        request=request,
    )
    db.delete(g)
    db.commit()


@groups_router.post(
    "/{group_id}/members",
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def add_group_members(
    group_id: str,
    body: GroupMemberIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> dict[str, Any]:
    """批量加入分组。已存在的成员跳过(idempotent)。"""
    g = db.get(CandidateGroup, group_id)
    if not g or g.tenant_id != current.tenant_id:
        raise HTTPException(404, "分组不存在")
    scope = get_org_scope(db, current)
    cand_rows = db.scalars(
        select(Candidate).where(
            Candidate.tenant_id == current.tenant_id,
            Candidate.id.in_(body.candidate_ids),
        )
    ).all()
    visible = [c for c in cand_rows if _visible(scope, c.org_unit_id)]
    existing = set(
        db.scalars(
            select(CandidateGroupMember.candidate_id).where(
                CandidateGroupMember.group_id == g.id,
                CandidateGroupMember.candidate_id.in_(
                    [c.id for c in visible]
                ),
            )
        ).all()
    )
    added: list[str] = []
    now = _utcnow_naive()
    for c in visible:
        if c.id in existing:
            continue
        db.add(
            CandidateGroupMember(
                group_id=g.id,
                candidate_id=c.id,
                added_by=current.id,
            )
        )
        c.last_active_at = now
        added.append(c.id)
    if added:
        g.updated_at = now
        write_audit(
            db,
            actor=current,
            entity_type="candidate_group",
            entity_id=g.id,
            action="add_members",
            detail={"added": added, "group_name": g.name},
            request=request,
        )
    db.commit()
    return {"added": added, "skipped": len(body.candidate_ids) - len(added)}


@groups_router.delete(
    "/{group_id}/members/{candidate_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_permission(PERM_WRITE_RESUMES))],
)
def remove_group_member(
    group_id: str,
    candidate_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> None:
    g = db.get(CandidateGroup, group_id)
    if not g or g.tenant_id != current.tenant_id:
        raise HTTPException(404, "分组不存在")
    m = db.scalars(
        select(CandidateGroupMember).where(
            CandidateGroupMember.group_id == g.id,
            CandidateGroupMember.candidate_id == candidate_id,
        )
    ).first()
    if m is None:
        raise HTTPException(404, "候选人不在该分组")
    write_audit(
        db,
        actor=current,
        entity_type="candidate_group",
        entity_id=g.id,
        action="remove_member",
        detail={"candidate_id": candidate_id, "group_name": g.name},
        request=request,
    )
    db.delete(m)
    db.commit()


def _visible(scope: list[str] | None, target_org_id: str | None) -> bool:
    if scope is None:
        return True
    if target_org_id is None:
        return True
    return target_org_id in scope
