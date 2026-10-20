"""招聘需求台账：沿用岗位与部门，Offer 按实际发送成功的候选人数统计。"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api._pagination import PageOut, apply_q_ilike, count_total, paginate_params
from app.api.auth import get_current_user
from app.api.jobs import JobDemandIn, validate_job_org
from app.domain.models import Candidate, Job, Offer, OrgUnit, User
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
        .where(Job.tenant_id == current.tenant_id)
    )
    return apply_org_filter(stmt, org_column=Job.org_unit_id, scope=scope)


@router.get("/", response_model=PageOut[DemandOut])
def list_demands(
    db: Database,
    current: CurrentUser,
    p: Annotated[tuple[int, int, str | None], Depends(paginate_params)],
) -> PageOut[DemandOut]:
    limit, offset, q = p
    stmt = apply_q_ilike(_demand_query(db, current), q, Job.title, OrgUnit.name, Job.id)
    total = count_total(db, stmt)
    rows = db.execute(
        stmt.order_by(Job.created_at.desc(), Job.id.desc()).limit(limit).offset(offset)
    ).all()
    return PageOut[DemandOut](
        items=[
            DemandOut.model_validate(job).model_copy(
                update={"org_unit_name": org_name, "offer_count": offer_count}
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


@router.put(
    "/{job_id}",
    response_model=DemandOut,
    dependencies=[Depends(require_permission(PERM_WRITE_JOBS))],
)
def update_demand(
    job_id: str,
    body: JobDemandIn,
    request: Request,
    db: Database,
    current: CurrentUser,
) -> DemandOut:
    job = db.get(Job, job_id)
    if not job or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    validate_job_org(db, current, body.org_unit_id)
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
        detail={"before": before, "after": after},
        request=request,
    )
    db.commit()
    job, org_name, offer_count = db.execute(
        _demand_query(db, current).where(Job.id == job_id)
    ).one()
    return DemandOut.model_validate(job).model_copy(
        update={"org_unit_name": org_name, "offer_count": offer_count}
    )
