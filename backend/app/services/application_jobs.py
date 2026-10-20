"""简历应聘岗位解析后的岗位创建与复用。

简历文件名中的 ``job_title`` 保留原始应聘岗位文字。本服务提取核心岗位名称，
按租户和组织范围复用岗位；没有可复用岗位时创建一个招聘中的待完善岗位。
"""
from __future__ import annotations

import re

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.domain.models import Job, JobVersion


def _job_keyword(title: str) -> str:
    """去除级别及开发岗冗余后缀，保留技术方向和岗位职责，避免按子串误归类。"""
    title = re.sub(r"\s+", "", title)
    keyword = re.sub(r"^(?:中高级|初级|中级|高级|资深)", "", title)
    keyword = re.sub(
        r"(?:中高级|初级|中级|高级|资深)(?=开发|研发|工程师|测试|运维|设计)",
        "",
        keyword,
    )
    keyword = re.sub(r"(开发|研发)工程师$", r"\1", keyword)
    return keyword or title


def resolve_application_job(
    db: Session,
    *,
    tenant_id: str,
    job_title: str | None,
    org_unit_id: str | None,
    actor_user_id: str | None = None,
) -> Job | None:
    """按简历核心岗位名返回真实岗位；不存在时创建招聘中的待完善岗位。

    有组织归属时优先复用同组织岗位，其次复用租户共享岗位；不会把候选人关联到
    其他组织的同类岗位。原始岗位文字仍由候选人和简历留档，没有岗位名时返回 ``None``。
    """
    title = (job_title or "").strip()[:128]
    if not title:
        return None
    title = _job_keyword(title)

    stmt = select(Job.id, Job.title).where(Job.tenant_id == tenant_id)
    if org_unit_id:
        stmt = stmt.where(
            or_(Job.org_unit_id == org_unit_id, Job.org_unit_id.is_(None))
        ).order_by(Job.org_unit_id.is_(None))
    else:
        stmt = stmt.where(Job.org_unit_id.is_(None))

    # 同组织优先，其次优先核心名称；兼容已有带级别的岗位，但不改名或迁移历史关联。
    stmt = stmt.order_by(
        (func.lower(func.trim(Job.title)) == title.lower()).desc(),
        Job.created_at.asc(),
        Job.id.asc(),
    )
    for job_id, existing_title in db.execute(stmt):
        if _job_keyword(existing_title).casefold() == title.casefold():
            return db.get(Job, job_id)

    # 简历自动创建的岗位立即进入招聘中；职责、技能与等级由 HR 后续补充。
    job = Job(
        tenant_id=tenant_id,
        org_unit_id=org_unit_id,
        title=title,
        level="intermediate",
        status="open",
        description="",
        skills=[],
        created_by=actor_user_id,
        publish_status="draft",
        current_version=1,
    )
    db.add(job)
    db.flush()
    # 自动岗位同样保留首版快照；邮箱同步没有操作人时使用明确的系统标识。
    db.add(
        JobVersion(
            tenant_id=tenant_id,
            job_id=job.id,
            version_no=1,
            change_kind="auto_create_from_resume",
            change_note="根据简历文件名自动创建，岗位信息待完善",
            title=job.title,
            level=job.level,
            description=job.description,
            skills=[],
            publish_status=job.publish_status,
            author_id=actor_user_id or "system",
            author_email="系统自动创建",
        )
    )
    db.flush()
    return job
