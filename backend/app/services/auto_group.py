"""按岗位自动分组。

背景(用户白板需求):候选人名字形如 ``【python高级开发工程师 北京 30 50K】李毅``,
取 ``【`` 与第一个空格之间的内容作为岗位名(如 ``python高级开发工程师``),
自动创建(或复用)同名 ``CandidateGroup`` 并把候选人归入;名字里没有该模式则不分组。

设计:
- 纯追加式:只创建分组 + 加成员关联,不删除 / 不改动既有分组关系
- 幂等:候选人已在同名分组则跳过;同名分组已存在则复用(不重复创建)
- 不写审计(自动化行为,避免刷审计中心);由调用方决定是否落审计

用法:在候选人创建后调用 ``auto_group_candidate_by_name(...)``。
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models import Candidate, CandidateGroup, CandidateGroupMember

# 匹配 【...】内、以空格结尾的岗位名;若无空格则取整个中括号内容
_JOB_TITLE_RE = re.compile(r"【([^】]+?)(?:\s|】)")


def _extract_job_title(name: str) -> str | None:
    """从候选人名字里提取岗位名。形如「【python高级开发工程师 北京 30 50K】李毅」。

    规则:取 ``【`` 与 ``】`` 之间、以第一个空格分隔的前段;无空格则取整段;
    parse 失败或内容为空返回 ``None``(不分组)。
    """
    m = _JOB_TITLE_RE.search(name or "")
    if not m:
        return None
    title = m.group(1).strip()
    return title or None


def auto_group_candidate_by_name(
    db: Session,
    *,
    candidate: Candidate,
    actor_user_id: str | None = None,
) -> bool:
    """把候选人自动归入岗位同名分组。

    2026-09 起优先读结构化 ``candidate.job_title``(解析器拆字段后,name 已是
    干净人名);结构化字段为空时,退回旧的「复合姓名前缀」解析,兼容历史数据。
    返回 ``True`` 表示发生了分组动作(建组或加成员),``False`` 表示未匹配到岗位名。
    """
    title = (candidate.job_title or "").strip() or _extract_job_title(candidate.name)
    if not title:
        return False

    # 查/建同名分组
    group = db.scalars(
        select(CandidateGroup).where(
            CandidateGroup.tenant_id == candidate.tenant_id,
            CandidateGroup.name == title,
        )
    ).first()
    if group is None:
        group = CandidateGroup(
            tenant_id=candidate.tenant_id,
            name=title,
            description="按岗位自动分组",
            created_by=actor_user_id,
        )
        db.add(group)
        db.flush()

    # 幂等:已在组内则跳过
    exists = db.scalars(
        select(CandidateGroupMember.id).where(
            CandidateGroupMember.group_id == group.id,
            CandidateGroupMember.candidate_id == candidate.id,
        )
    ).first()
    if exists:
        return False

    db.add(
        CandidateGroupMember(
            group_id=group.id,
            candidate_id=candidate.id,
        )
    )
    db.flush()
    return True