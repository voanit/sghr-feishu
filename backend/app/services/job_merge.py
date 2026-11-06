"""岗位人工归并：迁移招聘关联，保留源JD、评分和发送快照。"""
from __future__ import annotations

from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.domain.models import (
    Candidate,
    Interview,
    InterviewRound,
    InterviewStage,
    InterviewTurn,
    Job,
    JobOwnerLink,
    Offer,
    QuestionSet,
    Resume,
    ResumeJobMatch,
    WeComSendRecord,
)
from app.services.audit import write_audit
from app.services.permissions import ensure_can_see, get_org_scope


def job_family_ids(db: Session, job: Job) -> list[str]:
    """归并来源始终指向最终岗位，读取历史时包含全部来源。"""
    return [job.id, *db.scalars(select(Job.id).where(
        Job.tenant_id == job.tenant_id, Job.merged_into_job_id == job.id,
        Job.org_unit_id == job.org_unit_id,
    )).all()]


def merge_job(db: Session, *, source_id: str, target_id: str, current, request) -> Job:
    if source_id == target_id:
        raise HTTPException(400, "不能归并到自身")
    jobs = {job.id: job for job in db.scalars(select(Job).where(
        Job.id.in_(sorted([source_id, target_id])), Job.tenant_id == current.tenant_id,
    ).order_by(Job.id).with_for_update().execution_options(populate_existing=True))}
    if len(jobs) != 2:
        raise HTTPException(404, "岗位不存在")
    source, target = jobs[source_id], jobs[target_id]
    scope = get_org_scope(db, current)
    for job in (source, target):
        ensure_can_see(scope, job.org_unit_id)
    if source.org_unit_id != target.org_unit_id:
        raise HTTPException(400, "请先统一两个岗位的部门归属，再归并，避免改变部门数据可见范围")
    if source.merged_into_job_id == target.id:
        return target
    if source.merged_into_job_id or target.merged_into_job_id or not target.is_standard:
        raise HTTPException(409, "来源需为未归并岗位，目标需为标准岗位")
    family = job_family_ids(db, source)
    # 任务运行期间不能更换实时JD；锁定岗位与匹配worker共用，防止检查后启动旧任务。
    active = (
        db.scalar(select(Interview.id).where(Interview.job_id.in_(family), Interview.status == "in_progress").limit(1))
        or db.scalar(select(ResumeJobMatch.id).where(ResumeJobMatch.job_id.in_(family), ResumeJobMatch.status.in_(["pending", "matching"])).limit(1))
        or db.scalar(select(QuestionSet.id).where(QuestionSet.job_id.in_(family), QuestionSet.status.in_(["pending", "generating"])).limit(1))
        or db.scalar(select(InterviewTurn.id).join(Interview, Interview.id == InterviewTurn.interview_id).where(
            Interview.job_id.in_(family), InterviewTurn.score_status.in_(["pending", "scoring"]),
        ).limit(1))
    )
    if active:
        raise HTTPException(409, "来源岗位有进行中的面试、匹配或出题任务，请结束后归并")
    # 不合并历史月计划，保留每个来源的目标记录，统计按岗位族汇总。
    moved: dict[str, list[str]] = {}
    for model, column in (
        (Candidate, Candidate.applied_job_id), (Resume, Resume.applied_job_id),
        (Interview, Interview.job_id), (InterviewRound, InterviewRound.job_id),
        (InterviewStage, InterviewStage.job_id), (Offer, Offer.job_id),
        (WeComSendRecord, WeComSendRecord.job_id),
    ):
        moved[model.__tablename__] = list(db.scalars(select(model.id).where(column.in_(family))))
        db.execute(update(model).where(column.in_(family)).values({column.key: target.id}))
    target_owners = set(db.scalars(select(JobOwnerLink.owner_id).where(JobOwnerLink.job_id == target.id)))
    for owner_id in db.scalars(select(JobOwnerLink.owner_id).where(JobOwnerLink.job_id.in_(family)).distinct()):
        if owner_id not in target_owners:
            db.add(JobOwnerLink(job_id=target.id, owner_id=owner_id))
    # 所有评分保留原JD与ID，目标页聚合展示，不覆盖同一简历的另一份历史评分。
    scores = list(db.scalars(select(ResumeJobMatch.id).where(ResumeJobMatch.job_id.in_(family))))
    # 两个台账合为一岗时需求人数相加；薪资/备注保留目标值，源值仍可回溯。
    if source.demand_enabled:
        target.required_headcount = ((target.required_headcount or 0) if target.demand_enabled else 0) + (source.required_headcount or 0)
        target.demand_enabled = True
    target.aliases = list(dict.fromkeys([*(target.aliases or []), source.title, *(source.aliases or [])]))
    for member in db.scalars(select(Job).where(Job.id.in_(family))):
        member.merged_into_job_id = target.id
        member.status = "closed"
        member.demand_enabled = False
        member.updated_at = datetime.now(UTC).replace(tzinfo=None)
    write_audit(db, actor=current, entity_type="job", entity_id=source.id, action="merge",
                detail={"target_id": target.id, "source_ids": family, "moved": moved, "preserved_scores": scores}, request=request)
    db.commit()
    return target
