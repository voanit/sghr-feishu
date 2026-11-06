"""候选人去重 + 写入。

策略:
- 邮箱与手机号哈希(SHA-256 截 16 hex)各一列,按租户隔离
- 命中任一哈希即视为同一候选人,合并(用最近一次解析结果更新 display_*)
- 都没命中:创建新候选人

哈希用 SHA-256,salt 是租户 ID,降低跨租户暴力枚举风险。

结构化画像(2026-09):
- ``job_title`` / ``city`` / ``salary`` / ``work_years`` 来自简历文件名解析
  (见 ``resume_parser.parse_filename_meta``);候选人行存「最近一次上传」的画像,
  每份简历自己的画像落在 ``resumes`` 行上,互不覆盖证据。
- ``job_title`` 同时解析为真实 ``Job``；仅复用HR维护的标准岗位，无法识别时待人工关联，
  候选人记录最近一份简历对应的 ``applied_job_id``。
"""
from __future__ import annotations

import hashlib

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.domain.models import Candidate
from app.services.application_jobs import resolve_application_job


def _hash(value: str | None, salt: str) -> str | None:
    if not value:
        return None
    return hashlib.sha256(f"{salt}::{value.strip().lower()}".encode()).hexdigest()[:32]


def upsert_candidate(
    db: Session,
    *,
    tenant_id: str,
    name: str,
    email: str | None,
    phone: str | None,
    org_unit_id: str | None = None,
    job_title: str | None = None,
    city: str | None = None,
    salary: str | None = None,
    work_years: str | None = None,
    actor_user_id: str | None = None,
    applied_job_id: str | None = None,
) -> Candidate:
    e_hash = _hash(email, tenant_id)
    p_hash = _hash(phone, tenant_id)

    stmt = select(Candidate).where(Candidate.tenant_id == tenant_id)
    matchers = []
    if e_hash:
        matchers.append(Candidate.email_hash == e_hash)
    if p_hash:
        matchers.append(Candidate.phone_hash == p_hash)
    candidate: Candidate | None = None
    if matchers:
        candidate = db.scalars(stmt.where(or_(*matchers)).limit(1)).first()

    application_job = resolve_application_job(
        db,
        tenant_id=tenant_id,
        job_title=job_title,
        org_unit_id=candidate.org_unit_id if candidate is not None else org_unit_id,
        actor_user_id=actor_user_id,
    ) if applied_job_id is None else None
    resolved_job_id = applied_job_id or (application_job.id if application_job else None)

    if candidate is None:
        candidate = Candidate(
            tenant_id=tenant_id,
            org_unit_id=org_unit_id,
            name=name,
            job_title=job_title,
            applied_job_id=resolved_job_id,
            city=city,
            salary=salary,
            work_years=work_years,
            email_hash=e_hash,
            phone_hash=p_hash,
            display_email=email,
            display_phone=phone,
        )
        db.add(candidate)
        db.flush()
        return candidate

    # 合并:用最新一次解析的画像覆盖展示信息(简历行各自留档,这里只更新候选人汇总)。
    # org_unit_id 不在这里覆盖 — 同一候选人首次落在哪个组织就属于哪个组织,
    # 避免不同部门交替上传同一份简历时,候选人在两个部门间反复迁移。
    if name and (not candidate.name or candidate.name == "未识别"):
        candidate.name = name
    if email:
        candidate.email_hash = e_hash
        candidate.display_email = email
    if phone:
        candidate.phone_hash = p_hash
        candidate.display_phone = phone
    # 画像字段:新一轮上传带出非空值才覆盖(空解析不抹掉旧画像)
    if job_title:
        candidate.job_title = job_title
        candidate.applied_job_id = resolved_job_id
    if applied_job_id is not None:
        candidate.applied_job_id = applied_job_id
    if city:
        candidate.city = city
    if salary:
        candidate.salary = salary
    if work_years:
        candidate.work_years = work_years
    db.flush()
    return candidate


def update_candidate_contact(
    db: Session,
    *,
    candidate: Candidate,
    name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
) -> Candidate:
    """手动更新候选人的姓名 / 邮箱 / 手机(给 PATCH /resumes/{id} 用)。

    语义:
    - ``None`` = 此字段不动
    - 空串    = 清空(display 与 hash 都置 None)
    - 其它    = 写入并重算 hash(用 candidate.tenant_id 作 salt,与
                :func:`upsert_candidate` 保持一致,后续上传同一邮箱/手机
                的简历仍能命中同一候选人)

    name 为空串视作"不动"(避免误清空)。
    """
    if name is not None:
        n = name.strip()
        if n:
            candidate.name = n[:128]
    if email is not None:
        e = email.strip()
        candidate.display_email = e or None
        candidate.email_hash = _hash(e, candidate.tenant_id) if e else None
    if phone is not None:
        p = phone.strip()
        candidate.display_phone = p or None
        candidate.phone_hash = _hash(p, candidate.tenant_id) if p else None
    db.flush()
    return candidate
