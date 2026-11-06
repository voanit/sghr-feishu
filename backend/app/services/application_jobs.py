"""将简历原始应聘名称匹配到HR维护的标准岗位。

简历文件名中的 ``job_title`` 保留原始应聘岗位文字。本服务提取核心岗位名称，
按租户和组织范围匹配岗位及已确认别名；无法唯一识别时留待人工关联。
"""
from __future__ import annotations

import re

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.domain.models import Job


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
    """仅匹配标准岗位，不因未知名称扩增岗位。

    有组织归属时优先复用同组织岗位，其次复用租户共享岗位；不会把候选人关联到
    其他组织的同类岗位。原始岗位文字仍由候选人和简历留档，没有岗位名时返回 ``None``。
    """
    title = (job_title or "").strip()[:128]
    if not title:
        return None
    title = _job_keyword(title)

    stmt = select(Job).where(Job.tenant_id == tenant_id, Job.is_standard.is_(True), Job.merged_into_job_id.is_(None))
    if org_unit_id:
        stmt = stmt.where(
            or_(Job.org_unit_id == org_unit_id, Job.org_unit_id.is_(None))
        ).order_by(Job.org_unit_id.is_(None))
    else:
        stmt = stmt.where(Job.org_unit_id.is_(None))

    matches = [job for job in db.scalars(stmt) if any(
        _job_keyword(name).casefold() == title.casefold()
        for name in (job.title, *(job.aliases or []))
    )]
    # 同组织优先；同一范围存在多个真实匹配时不能随意挑选，交给HR确认。
    own = [job for job in matches if job.org_unit_id == org_unit_id]
    matches = own or matches
    if len(matches) != 1:
        return None
    # 与归并共用岗位行锁，并刷新identity map，避免旧名称匹配后又写回归并源。
    job = db.scalar(select(Job).where(Job.id == matches[0].id).with_for_update().execution_options(populate_existing=True))
    return job if job and job.merged_into_job_id is None else None
