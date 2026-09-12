"""简历应聘岗位解析后的岗位创建与复用。

简历文件名中的 ``job_title`` 是候选人的真实应聘岗位，不是人才分组。本服务按
租户和组织范围复用同名岗位；没有可复用岗位时创建一个待完善的草稿岗位。
"""
from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.domain.models import Job, JobVersion


def resolve_application_job(
    db: Session,
    *,
    tenant_id: str,
    job_title: str | None,
    org_unit_id: str | None,
    actor_user_id: str | None = None,
) -> Job | None:
    """按简历岗位名返回真实岗位；不存在时创建草稿岗位。

    有组织归属时优先复用同组织岗位，其次复用租户共享岗位；不会把候选人关联到
    其他组织的同名岗位。没有岗位名时返回 ``None``。
    """
    title = (job_title or "").strip()[:128]
    if not title:
        return None

    stmt = select(Job).where(
        Job.tenant_id == tenant_id,
        func.lower(func.trim(Job.title)) == title.lower(),
    )
    if org_unit_id:
        stmt = stmt.where(
            or_(Job.org_unit_id == org_unit_id, Job.org_unit_id.is_(None))
        ).order_by(Job.org_unit_id.is_(None), Job.created_at.asc())
    else:
        stmt = stmt.where(Job.org_unit_id.is_(None)).order_by(Job.created_at.asc())

    job = db.scalars(stmt.limit(1)).first()
    if job is not None:
        return job

    # 文件名只能提供岗位名称，职责、技能与等级需 HR 在岗位页补充后再提交审批。
    job = Job(
        tenant_id=tenant_id,
        org_unit_id=org_unit_id,
        title=title,
        level="intermediate",
        # 信息只有岗位名，先暂停，避免在 JD 未完善前进入全量 AI 匹配。
        status="paused",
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
