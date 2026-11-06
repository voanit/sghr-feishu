"""招聘需求台账：沿用岗位与部门，Offer 按实际发送成功的候选人数统计。"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api._pagination import PageOut, apply_q_ilike, count_total, paginate_params
from app.api.auth import get_current_user
from app.api.jobs import JobDemandIn, validate_job_org
from app.domain.models import Candidate, Job, JobMonthlyTarget, Offer, OrgUnit, User
from app.infra.db import get_db
from app.services.audit import write_audit
from app.services.permissions import (
    PERM_WRITE_JOBS,
    apply_org_filter,
    ensure_can_see,
    get_org_scope,
    require_permission,
)

router = APIRouter(prefix="/demands", tags=["demands"])
Database = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


class DemandOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    org_unit_id: str | None
    org_unit_name: str | None = None
    required_headcount: int | None
    salary_range: str
    demand_note: str
    offer_count: int = 0
    monthly_target: int | None = None
    month: str = ""


class DemandOrgOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str


def _demand_query(db: Session, current: User):
    scope = get_org_scope(db, current)
    # 以投递成功状态为准，接受/拒绝后仍计数；同岗位同候选人的多份 Offer 只计一次。
    # 共享岗位的计数也受候选人组织范围约束，避免泄露其他部门的招聘数据。
    offers = select(
        Offer.job_id,
        func.count(func.distinct(Offer.candidate_id)).label("offer_count"),
    ).join(Candidate, Candidate.id == Offer.candidate_id).where(
        Offer.tenant_id == current.tenant_id,
        Candidate.tenant_id == current.tenant_id,
        Offer.delivery_status == "sent",
    )
    offers = apply_org_filter(offers, org_column=Candidate.org_unit_id, scope=scope)
    counts = offers.group_by(Offer.job_id).subquery()
    stmt = (
        select(Job, OrgUnit.name, func.coalesce(counts.c.offer_count, 0))
        .outerjoin(
            OrgUnit,
            (OrgUnit.id == Job.org_unit_id) & (OrgUnit.tenant_id == current.tenant_id),
        )
        .outerjoin(counts, counts.c.job_id == Job.id)
        .where(Job.tenant_id == current.tenant_id, Job.demand_enabled.is_(True), Job.merged_into_job_id.is_(None))
    )
    return apply_org_filter(stmt, org_column=Job.org_unit_id, scope=scope)


@router.get("/", response_model=PageOut[DemandOut])
def list_demands(
    db: Database,
    current: CurrentUser,
    p: Annotated[tuple[int, int, str | None], Depends(paginate_params)],
    month: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
) -> PageOut[DemandOut]:
    month = month or datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    limit, offset, q = p
    stmt = apply_q_ilike(_demand_query(db, current), q, Job.title, OrgUnit.name, Job.id)
    total = count_total(db, stmt)
    rows = db.execute(
        stmt.order_by(Job.created_at.desc(), Job.id.desc()).limit(limit).offset(offset)
    ).all()
    # 归并前的月计划保持来源记录；页面显示整个标准岗位族的合计。
    targets = dict(db.execute(select(func.coalesce(Job.merged_into_job_id, Job.id), func.sum(JobMonthlyTarget.target))
        .join(Job, Job.id == JobMonthlyTarget.job_id)
        .where(JobMonthlyTarget.tenant_id == current.tenant_id, JobMonthlyTarget.month == month)
        .group_by(func.coalesce(Job.merged_into_job_id, Job.id))).all())
    return PageOut[DemandOut](
        items=[
            DemandOut.model_validate(job).model_copy(
                update={"org_unit_name": org_name, "offer_count": offer_count, "monthly_target": targets.get(job.id), "month": month}
            )
            for job, org_name, offer_count in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/org-options", response_model=list[DemandOrgOut])
def list_demand_orgs(db: Database, current: CurrentUser) -> list[DemandOrgOut]:
    """仅提供可见部门的 ID/名称，不开放管理员的组织管理接口。"""
    scope = get_org_scope(db, current)
    stmt = select(OrgUnit).where(OrgUnit.tenant_id == current.tenant_id)
    if scope is not None:
        stmt = stmt.where(OrgUnit.id.in_(scope))
    return [
        DemandOrgOut.model_validate(org)
        for org in db.scalars(stmt.order_by(OrgUnit.name, OrgUnit.id)).all()
    ]


class DemandIn(JobDemandIn):
    month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    monthly_target: int | None = Field(None, ge=0, le=2147483647, strict=True)


@router.put(
    "/{job_id}",
    response_model=DemandOut,
    dependencies=[Depends(require_permission(PERM_WRITE_JOBS))],
)
def update_demand(
    job_id: str,
    body: DemandIn,
    request: Request,
    db: Database,
    current: CurrentUser,
) -> DemandOut:
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update().execution_options(populate_existing=True))
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    validate_job_org(db, current, body.org_unit_id)
    if job.merged_into_job_id:
        raise HTTPException(409, "岗位已归并，请选择标准岗位")
    # 归并历史保留原部门权限，不能仅移动目标岗位而开放源岗位的历史资料。
    if body.org_unit_id != job.org_unit_id and db.scalar(select(Job.id).where(
        Job.merged_into_job_id == job.id,
    ).limit(1)):
        raise HTTPException(409, "该岗位已有归并历史，不能单独调整部门")
    job.demand_enabled = True
    job.is_standard = True
    source_targets = list(db.scalars(select(JobMonthlyTarget).join(Job, Job.id == JobMonthlyTarget.job_id).where(
        Job.merged_into_job_id == job.id, JobMonthlyTarget.month == body.month,
    )))
    inherited_targets = {row.id: row.target for row in source_targets}
    # HR编辑的是归并后的合计，不再重复累加源计划；源记录保留并审计原值。
    for row in source_targets:
        row.target = 0
    target = db.scalar(select(JobMonthlyTarget).where(JobMonthlyTarget.job_id == job.id, JobMonthlyTarget.month == body.month))
    if body.monthly_target is None:
        if target:
            db.delete(target)
    elif target:
        target.target = body.monthly_target
    else:
        db.add(JobMonthlyTarget(tenant_id=current.tenant_id, job_id=job.id, month=body.month, target=body.monthly_target))
    before = {field: getattr(job, field) for field in JobDemandIn.model_fields}
    # 需求元数据与 JD 内容独立，不改岗位名称、版本、审批状态，也不触发匹配任务。
    job.org_unit_id = body.org_unit_id
    job.required_headcount = body.required_headcount
    job.salary_range = body.salary_range.strip()
    job.demand_note = body.demand_note.strip()
    job.updated_at = datetime.now(UTC).replace(tzinfo=None)
    after = {field: getattr(job, field) for field in JobDemandIn.model_fields}
    write_audit(
        db,
        actor=current,
        entity_type="job",
        entity_id=job.id,
        action="demand_update",
        detail={"before": before, "after": after, "month": body.month, "monthly_target": body.monthly_target, "inherited_targets": inherited_targets},
        request=request,
    )
    db.commit()
    job, org_name, offer_count = db.execute(
        _demand_query(db, current).where(Job.id == job_id)
    ).one()
    return DemandOut.model_validate(job).model_copy(
        update={"org_unit_name": org_name, "offer_count": offer_count, "month": body.month, "monthly_target": body.monthly_target}
    )


@router.delete("/{job_id}", status_code=204, dependencies=[Depends(require_permission(PERM_WRITE_JOBS))])
def remove_demand(job_id: str, request: Request, db: Database, current: CurrentUser) -> None:
    """只移出需求台账，岗位、月目标与全部招聘历史保留。"""
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update().execution_options(populate_existing=True))
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "需求不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    job.demand_enabled = False
    write_audit(db, actor=current, entity_type="job", entity_id=job.id, action="demand_remove", request=request)
    db.commit()
