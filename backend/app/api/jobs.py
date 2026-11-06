"""JD / 岗位 CRUD。

按租户隔离;列表支持 ``?limit=&offset=&q=&status=`` 服务端分页与搜索
(详见 :mod:`app.api._pagination`)。

岗位创建 / 更新后(只要 status='open')自动入队匹配评估,与最近
50 份 done 简历跑 LLM 匹配。失败 silent log,不影响主链路。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api._pagination import PageOut, apply_q_ilike, count_total, paginate_params
from app.api.auth import get_current_user
from app.api.license import require_within_quota
from app.domain.models import Job, OrgUnit, User
from app.infra.db import get_db
from app.services.audit import write_audit
from app.services.job_governance import snapshot_version
from app.services.permissions import (
    PERM_DELETE_JOBS,
    PERM_WRITE_JOBS,
    apply_org_filter,
    ensure_can_see,
    get_org_scope,
    require_permission,
)

router = APIRouter(prefix="/jobs", tags=["jobs"])
logger = logging.getLogger(__name__)


_LEVELS = {"entry", "intermediate", "advanced"}
_STATUSES = {"open", "paused", "closed"}


class JobDemandIn(BaseModel):
    org_unit_id: str | None = Field(None, max_length=36)
    required_headcount: int | None = Field(None, ge=0, le=2147483647, strict=True)
    salary_range: str = Field("", max_length=128)
    demand_note: str = Field("", max_length=2000)


class JobIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=256)
    level: str = Field("intermediate")
    description: str = Field("", max_length=20000)
    skills: list[str] = Field(default_factory=list)


class JobCreateIn(JobIn, JobDemandIn):
    """创建岗位时可同时填写需求，旧 JD 编辑接口不接收需求字段。"""


class JobStatusIn(BaseModel):
    """单独切换岗位状态(open / paused / closed),不动 JD 字段。

    走独立 PATCH 端点的原因:
    - 状态是岗位生命周期事件(开/暂停/关闭),HR 通常单独触发,
      不该和 JD 编辑混在一个 PUT 里(避免误改 JD)
    - 关闭/暂停后能保留岗位记录与历史面试,不级联清数据
    """

    status: str = Field(..., min_length=1, max_length=16)


class JobOut(BaseModel):
    id: str
    title: str
    level: str
    status: str
    description: str
    skills: list[str]
    org_unit_id: str | None
    publish_status: str
    current_version: int
    created_at: datetime
    updated_at: datetime
    is_standard: bool
    aliases: list[str]
    merged_into_job_id: str | None


def _job_out(j: Job) -> JobOut:
    return JobOut(
        is_standard=j.is_standard,
        aliases=j.aliases,
        merged_into_job_id=j.merged_into_job_id,
        id=j.id,
        title=j.title,
        level=j.level,
        status=j.status,
        description=j.description,
        skills=j.skills or [],
        org_unit_id=j.org_unit_id,
        publish_status=j.publish_status,
        current_version=j.current_version,
        created_at=j.created_at,
        updated_at=j.updated_at,
    )


def _validate_level(lvl: str) -> str:
    if lvl not in _LEVELS:
        raise HTTPException(400, f"非法 level: {lvl},允许 {sorted(_LEVELS)}")
    return lvl


def _validate_status(s: str) -> str:
    if s not in _STATUSES:
        raise HTTPException(400, f"非法 status: {s},允许 {sorted(_STATUSES)}")
    return s


def validate_job_org(db: Session, current: User, org_unit_id: str | None) -> None:
    """需求归属只能选择本租户且当前用户可见的组织，空值沿用租户共享语义。"""
    if org_unit_id is not None:
        org = db.get(OrgUnit, org_unit_id)
        if not org or org.tenant_id != current.tenant_id:
            raise HTTPException(404, "部门不存在")
    ensure_can_see(get_org_scope(db, current), org_unit_id)


def _enqueue_match_eval(job_id: str, user_id: str | None) -> None:
    """岗位创建/更新后入队匹配评估。失败 silent — broker 不可达不应阻塞 CRUD。"""
    try:
        from app.workers.tasks.match import evaluate_matches_for_job

        evaluate_matches_for_job.delay(job_id, 50, user_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "[jobs] enqueue match eval failed job=%s err=%s", job_id, e
        )


@router.get("/", response_model=PageOut[JobOut])
def list_jobs(
    p: tuple[int, int, str | None] = Depends(paginate_params),
    job_status: str | None = Query(
        None, alias="status", description="按状态过滤 open/paused/closed"
    ),
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
    standard_only: bool = False,
) -> PageOut[JobOut]:
    """列出本租户岗位(分页)。

    ``q`` 命中 ``title``;``skills`` 是 JSON 数组,SQLAlchemy 这层不好
    优雅地做 ``ANY ILIKE``,所以暂不在 SQL 里搜技能(95% 用户搜的是岗位
    名,真要按技能找有匹配评估页可走)。
    """
    limit, offset, q = p
    stmt = select(Job).where(Job.tenant_id == current.tenant_id, Job.merged_into_job_id.is_(None))
    if standard_only:
        stmt = stmt.where(Job.is_standard.is_(True))
    stmt = apply_org_filter(
        stmt, org_column=Job.org_unit_id, scope=get_org_scope(db, current)
    )
    if job_status:
        if job_status not in _STATUSES:
            raise HTTPException(400, f"非法 status: {job_status},允许 {sorted(_STATUSES)}")
        stmt = stmt.where(Job.status == job_status)
    stmt = apply_q_ilike(stmt, q, Job.title)

    total = count_total(db, stmt)
    rows = db.scalars(
        stmt.order_by(Job.created_at.desc()).limit(limit).offset(offset)
    ).all()
    return PageOut[JobOut](
        items=[_job_out(r) for r in rows], total=total, limit=limit, offset=offset
    )


@router.post(
    "/",
    response_model=JobOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(require_within_quota("max_jobs")),
        Depends(require_permission(PERM_WRITE_JOBS)),
    ],
)
def create_job(
    body: JobCreateIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> JobOut:
    # 未传部门的旧岗位表单仍归创建者组织；需求表单可显式选择共享或可见部门。
    org_unit_id = (
        body.org_unit_id if "org_unit_id" in body.model_fields_set else current.org_unit_id
    )
    validate_job_org(db, current, org_unit_id)
    job = Job(
        tenant_id=current.tenant_id,
        org_unit_id=org_unit_id,
        title=body.title.strip(),
        level=_validate_level(body.level),
        description=body.description,
        skills=body.skills,
        required_headcount=body.required_headcount,
        salary_range=body.salary_range.strip(),
        demand_note=body.demand_note.strip(),
        created_by=current.id,
        # EPIC-05:新岗位走治理流,默认 draft;旧岗位由 migration 默认 published
        publish_status="draft",
        current_version=1,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    # 落首个版本快照
    snapshot_version(
        db, job=job, author=current, change_kind="create", bump_version=False
    )
    write_audit(
        db,
        actor=current,
        entity_type="job",
        entity_id=job.id,
        action="create",
        detail={
            "title": job.title,
            "level": job.level,
            "org_unit_id": job.org_unit_id,
            "required_headcount": job.required_headcount,
            "salary_range": job.salary_range,
            "demand_note": job.demand_note,
        },
        request=request,
    )
    db.commit()
    # 新岗位默认 status='open',自动评估最近简历
    if job.status == "open":
        _enqueue_match_eval(job.id, current.id)
    return _job_out(job)


@router.get("/{job_id}", response_model=JobOut)
def get_job(
    job_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> JobOut:
    job = db.get(Job, job_id)
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    return _job_out(job)


@router.put(
    "/{job_id}",
    response_model=JobOut,
    dependencies=[Depends(require_permission(PERM_WRITE_JOBS))],
)
def update_job(
    job_id: str,
    body: JobIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> JobOut:
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update().execution_options(populate_existing=True))
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    if job.merged_into_job_id:
        raise HTTPException(409, "岗位已归并，请编辑标准岗位")
    before = {
        "title": job.title,
        "level": job.level,
        "skills": list(job.skills or []),
        "description_len": len(job.description or ""),
    }
    job.title = body.title.strip()
    job.level = _validate_level(body.level)
    job.description = body.description
    job.skills = body.skills
    job.updated_at = datetime.now(UTC).replace(tzinfo=None)
    after = {
        "title": job.title,
        "level": job.level,
        "skills": list(job.skills or []),
        "description_len": len(job.description or ""),
    }
    content_changed = before != after
    if content_changed:
        # EPIC-05:内容变更落一条版本,version_no +1
        snapshot_version(
            db,
            job=job,
            author=current,
            change_kind="content_update",
        )
        # 已发布的岗位被改动 → 回到草稿,重新走审批
        if job.publish_status == "published":
            job.publish_status = "draft"
            job.submitted_by = None
            job.submitted_at = None
    write_audit(
        db,
        actor=current,
        entity_type="job",
        entity_id=job.id,
        action="update",
        detail={"before": before, "after": after, "version_no": job.current_version},
        request=request,
    )
    db.commit()
    db.refresh(job)
    # JD 改动后重投匹配评估(只对还没评的对生效;已 done 的不会重跑)
    if job.status == "open":
        _enqueue_match_eval(job.id, current.id)
    return _job_out(job)


@router.delete(
    "/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_permission(PERM_DELETE_JOBS))],
)
def delete_job(
    job_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> None:
    # 与归并共用行锁，拿到锁后检查最新状态，防止等待中的DELETE清掉归并历史。
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update().execution_options(populate_existing=True))
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    from app.domain.models import JobMonthlyTarget
    if job.merged_into_job_id or db.scalar(select(Job.id).where(Job.merged_into_job_id == job.id).limit(1)) or db.scalar(select(JobMonthlyTarget.id).where(JobMonthlyTarget.job_id == job.id).limit(1)):
        raise HTTPException(409, "岗位已有归并历史或月目标，请关闭岗位，不可删除历史")
    write_audit(
        db,
        actor=current,
        entity_type="job",
        entity_id=job.id,
        action="delete",
        detail={"title": job.title},
        request=request,
    )
    db.delete(job)
    db.commit()


class JobClassificationIn(BaseModel):
    aliases: list[str] = Field(default_factory=list, max_length=100)


@router.put("/{job_id}/classification", response_model=JobOut, dependencies=[Depends(require_permission(PERM_WRITE_JOBS))])
def classify_job(job_id: str, body: JobClassificationIn, request: Request, db: Session = Depends(get_db), current: User = Depends(get_current_user)):
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update().execution_options(populate_existing=True))
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    if job.merged_into_job_id:
        raise HTTPException(409, "该岗位已归并")
    aliases = list(dict.fromkeys(alias.strip() for alias in body.aliases if alias.strip()))
    if any(len(alias) > 256 for alias in aliases):
        raise HTTPException(422, "岗位别名最多256个字符")
    job.is_standard = True
    job.aliases = aliases
    write_audit(db, actor=current, entity_type="job", entity_id=job.id, action="classify", detail={"aliases": aliases}, request=request)
    db.commit()
    return _job_out(job)


class JobMergeIn(BaseModel):
    target_job_id: str = Field(min_length=1, max_length=36)


@router.post("/{job_id}/merge", response_model=JobOut, dependencies=[Depends(require_permission(PERM_WRITE_JOBS))])
def merge_jobs(job_id: str, body: JobMergeIn, request: Request, db: Session = Depends(get_db), current: User = Depends(get_current_user)):
    from app.services.job_merge import merge_job
    return _job_out(merge_job(db, source_id=job_id, target_id=body.target_job_id, current=current, request=request))


@router.patch(
    "/{job_id}/status",
    response_model=JobOut,
    dependencies=[Depends(require_permission(PERM_WRITE_JOBS))],
)
def update_job_status(
    job_id: str,
    body: JobStatusIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> JobOut:
    """切换岗位状态。

    open → paused / closed:停止后续匹配评估的入队,但已生成的匹配分保留
    paused / closed → open:重新触发一次匹配评估(对最近 50 份 done 简历)
    """
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update().execution_options(populate_existing=True))
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    if job.merged_into_job_id:
        raise HTTPException(409, "岗位已归并，不可重新开启")
    new_status = _validate_status(body.status)
    old_status = job.status
    job.status = new_status
    job.updated_at = datetime.now(UTC).replace(tzinfo=None)
    write_audit(
        db,
        actor=current,
        entity_type="job",
        entity_id=job.id,
        action="status_change",
        detail={"before": old_status, "after": new_status},
        request=request,
    )
    db.commit()
    db.refresh(job)
    if new_status == "open" and old_status != "open":
        _enqueue_match_eval(job.id, current.id)
    return _job_out(job)
