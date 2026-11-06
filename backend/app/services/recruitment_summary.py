"""需求、月目标与招聘事实统计，按组织范围读取，不用简历日期代替入职日期。"""
from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import func, or_, select, union
from sqlalchemy.orm import Session

from app.domain.models import (
    Candidate,
    Interview,
    InterviewRound,
    InterviewStage,
    Job,
    JobMonthlyTarget,
    Resume,
)
from app.services.permissions import apply_org_filter, get_org_scope


def recruitment_summary(db: Session, current, month: str | None) -> dict:
    tz = ZoneInfo("Asia/Shanghai")
    month = month or datetime.now(tz).strftime("%Y-%m")
    if not "0002-01" <= month <= "9998-12":
        raise HTTPException(422, "统计月份需在0002-01至9998-12之间")
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=tz)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    start, end = (value.astimezone(UTC).replace(tzinfo=None) for value in (start, end))
    tid, scope = current.tenant_id, get_org_scope(db, current)
    jobs = list(db.scalars(apply_org_filter(select(Job).where(Job.tenant_id == tid), org_column=Job.org_unit_id, scope=scope)))
    canonical = {job.id: job.merged_into_job_id or job.id for job in jobs}
    active = [job for job in jobs if job.merged_into_job_id is None]
    items = {job.id: dict(id=job.id, title=job.title,
                         required_headcount=job.required_headcount if job.demand_enabled else None,
                         monthly_target=None, resumes=0, interview_candidates=0, interview_rounds=0,
                         onboarded=0, completion_percentage=None) for job in active}
    targets = db.execute(select(JobMonthlyTarget.job_id, JobMonthlyTarget.target).where(
        JobMonthlyTarget.tenant_id == tid, JobMonthlyTarget.month == month)).all()
    for jid, target in targets:
        row = items.get(canonical.get(jid))
        if row is not None:
            row['monthly_target'] = (row['monthly_target'] or 0) + target
    candidate_ids = apply_org_filter(select(Candidate.id).where(Candidate.tenant_id == tid), org_column=Candidate.org_unit_id, scope=scope)
    resume_rows = db.execute(select(Resume.applied_job_id, func.count()).where(
        Resume.tenant_id == tid, Resume.candidate_id.in_(candidate_ids)).group_by(Resume.applied_job_id)).all()
    unclassified = 0
    for jid, count in resume_rows:
        row = items.get(canonical.get(jid))
        if row is None:
            unclassified += count
        else:
            row['resumes'] += count
    # 真人按已开始/已结束的事实；AI必须确实开始答题。排期、未开始邀请与取消不计。
    rounds = select(InterviewRound.job_id.label('job_id'), InterviewRound.candidate_id.label('candidate_id')).where(
        InterviewRound.tenant_id == tid, InterviewRound.candidate_id.in_(candidate_ids),
        InterviewRound.status.in_(['in_progress', 'passed', 'failed']))
    ai = select(Interview.job_id, Interview.candidate_id).where(
        Interview.tenant_id == tid, Interview.candidate_id.in_(candidate_ids), Interview.mode == 'remote',
        Interview.status != 'abandoned', or_(Interview.candidate_started_at.is_not(None), Interview.status == 'done'))
    people = union(rounds, ai).subquery()
    all_interviewed = set()
    by_job: dict[str, set[str]] = {}
    for jid, cid in db.execute(select(people)):
        all_interviewed.add(cid)
        by_job.setdefault(canonical.get(jid, jid), set()).add(cid)
    for jid, people_set in by_job.items():
        if jid in items:
            items[jid]['interview_candidates'] = len(people_set)
    # 场次优先保留真人轮次；已绑定真人轮次的AI会话不再重复加一场。
    sessions = db.execute(select(InterviewRound.job_id, InterviewRound.interview_id).where(
        InterviewRound.tenant_id == tid, InterviewRound.candidate_id.in_(candidate_ids),
        InterviewRound.status.in_(['in_progress', 'passed', 'failed']))).all()
    linked = {iid for _, iid in sessions if iid}
    ai_sessions = db.execute(select(Interview.job_id, Interview.id).where(
        Interview.tenant_id == tid, Interview.candidate_id.in_(candidate_ids), Interview.mode == 'remote',
        Interview.status != 'abandoned', or_(Interview.candidate_started_at.is_not(None), Interview.status == 'done'))).all()
    for jid, _ in [*sessions, *((jid, iid) for jid, iid in ai_sessions if iid not in linked)]:
        if canonical.get(jid) in items:
            items[canonical[jid]]['interview_rounds'] += 1
    onboarded = db.execute(select(InterviewStage.job_id, InterviewStage.candidate_id).where(
        InterviewStage.tenant_id == tid, InterviewStage.candidate_id.in_(candidate_ids),
        InterviewStage.stage == 'onboard', InterviewStage.result == 'passed',
        InterviewStage.entered_at >= start, InterviewStage.entered_at < end)).all()
    all_onboarded, assigned = set(), set()
    onboard_by_job: dict[str, set[str]] = {}
    for jid, cid in onboarded:
        all_onboarded.add(cid)
        if canonical.get(jid) in items:
            assigned.add(cid)
            onboard_by_job.setdefault(canonical[jid], set()).add(cid)
    for jid, cids in onboard_by_job.items():
        items[jid]['onboarded'] = len(cids)
    for row in items.values():
        if row['monthly_target']:
            row['completion_percentage'] = round(row['onboarded'] / row['monthly_target'] * 100, 1)
    target_total = sum(row['monthly_target'] or 0 for row in items.values())
    return dict(month=month, jobs=sorted(items.values(), key=lambda row: row['title'].casefold()),
                totals=dict(required_headcount=sum(row['required_headcount'] or 0 for row in items.values()),
                            monthly_target=target_total, resumes=sum(count for _, count in resume_rows),
                            interview_candidates=len(all_interviewed), interview_rounds=sum(row['interview_rounds'] for row in items.values()),
                            onboarded=len(all_onboarded), completion_percentage=round(len(assigned) / target_total * 100, 1) if target_total else None),
                unclassified_resumes=unclassified, unassigned_onboarded=len(all_onboarded - assigned))
