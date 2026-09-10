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
- 自动分组改从结构化 ``job_title`` 读取;旧复合姓名前缀仅作兜底。
"""
from __future__ import annotations

import hashlib
import logging

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.domain.models import Candidate
from app.services.auto_group import auto_group_candidate_by_name

logger = logging.getLogger(__name__)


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

    if candidate is None:
        candidate = Candidate(
            tenant_id=tenant_id,
            org_unit_id=org_unit_id,
            name=name,
            job_title=job_title,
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
        # 优先按结构化岗位自动分组;名字前缀兜底(auto_group 内部处理)
        try:
            auto_group_candidate_by_name(db, candidate=candidate)
        except Exception:  # noqa: BLE001 — 自动分组失败不应阻塞候选人创建主链路
            logger.exception("自动分组失败 candidate=%s", candidate.id)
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
