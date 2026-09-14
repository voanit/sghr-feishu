"""功能状态与资源额度计算。

当前私有化部署不按版本、授权状态或签发内容限制功能和资源数量。
保留原有状态结构与调用入口，避免已有数据和部署配置需要迁移；所有已知功能
始终开启，所有业务配额均表示无限。"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TypedDict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.domain.models import Job, License, Resume, User
from app.infra.license.fingerprint import get_machine_fingerprint
from app.infra.license.verifier import (
    LicenseInvalid,
    is_expired,
    verify_signature,
)

# 系统所有已知功能位。私有化部署全部开启。
ALL_FEATURES = (
    "resume.upload",
    "resume.email",
    "interview.text",
    "interview.voice",
    "match.evaluate",
    "report.export",
    "team.multi",
)

# 保留版本键以兼容旧数据和 API 响应，但每档统一为全功能、无限额度。
_UNLIMITED_QUOTAS = {
    "max_resumes_per_month": -1,
    "max_hr_users": -1,
    "max_jobs": -1,
}

EDITIONS: dict[str, dict] = {
    edition: {
        "features": frozenset(ALL_FEATURES),
        "quotas": dict(_UNLIMITED_QUOTAS),
    }
    for edition in ("community", "professional", "enterprise")
}

# 旧 lic 兼容:历史 plan 字段值映射到新 edition。
# "standard" 是老的"全功能"档,继续给到 professional 不破坏现有客户体验。
_PLAN_ALIAS = {"standard": "professional"}

# license 缺失或失效时回退的 edition(已有数据保留,只卡新增)。
_FALLBACK_EDITION = "community"

# 历史保留(已被 EDITIONS 替代,但导出供旧调用方兼容)。
ALWAYS_ON = EDITIONS[_FALLBACK_EDITION]["features"]


class LicenseState(TypedDict):
    plan: str
    edition: str
    expires_at: str | None
    days_remaining: int
    machine_fingerprint: str
    source: str
    customer_id: str | None
    features: dict[str, bool]
    quotas: dict[str, int]


def _features_dict(enabled: frozenset[str] | set[str]) -> dict[str, bool]:
    return {f: (f in enabled) for f in ALL_FEATURES}


def _resolve_edition(plan: str) -> str:
    """payload 里的 plan 字段 → 实际生效的 edition。

    - 直接命中 EDITIONS(community/professional/enterprise) → 原样返回
    - 命中 _PLAN_ALIAS(老 standard 等) → alias 后返回
    - 都不命中 → 回退到 community(防御性,签发端已限定取值)
    """
    if plan in EDITIONS:
        return plan
    aliased = _PLAN_ALIAS.get(plan)
    if aliased and aliased in EDITIONS:
        return aliased
    return _FALLBACK_EDITION


def _community_fallback() -> LicenseState:
    """无可用 License 时永久启用 Community 版，不再按租户创建时间计试用期。"""
    edition = _FALLBACK_EDITION
    return LicenseState(
        plan=edition,
        edition=edition,
        expires_at=None,
        days_remaining=0,
        machine_fingerprint=get_machine_fingerprint(),
        source="none",
        customer_id=None,
        features=_features_dict(EDITIONS[edition]["features"]),
        quotas=dict(EDITIONS[edition]["quotas"]),
    )


def _from_payload(payload: dict) -> LicenseState:
    expired = is_expired(payload)  # type: ignore[arg-type]
    fp = get_machine_fingerprint()
    if expired:
        edition = _FALLBACK_EDITION
        return LicenseState(
            plan=payload["plan"],
            edition=edition,
            expires_at=payload["expires_at"],
            days_remaining=0,
            machine_fingerprint=fp,
            source="expired",
            customer_id=payload.get("customer_id"),
            features=_features_dict(EDITIONS[edition]["features"]),
            quotas=dict(EDITIONS[edition]["quotas"]),
        )
    exp_dt = datetime.fromisoformat(payload["expires_at"].replace("Z", "+00:00"))
    days = max(0, (exp_dt.date() - date.today()).days)
    edition = _resolve_edition(payload["plan"])
    # 私有化部署不再按签发内容裁剪功能；旧授权文件缺少某功能时也保持全功能可用。
    enabled = EDITIONS[edition]["features"]
    return LicenseState(
        plan=payload["plan"],
        edition=edition,
        expires_at=payload["expires_at"],
        days_remaining=days,
        machine_fingerprint=fp,
        source="active",
        customer_id=payload.get("customer_id"),
        features=_features_dict(enabled),
        quotas=dict(EDITIONS[edition]["quotas"]),
    )


def get_license_state(db: Session) -> LicenseState:
    row = db.scalars(select(License).order_by(License.id.desc()).limit(1)).first()
    if not row:
        return _community_fallback()
    try:
        payload = verify_signature(row.lic_payload, row.lic_signature)
    except LicenseInvalid:
        # 库中 License 无效时回退永久 Community 版。
        return _community_fallback()
    if payload.get("machine_fingerprint") != get_machine_fingerprint():
        # 机器指纹不一致表示需重新激活，当前实例仍可使用 Community 版。
        return _community_fallback()
    return _from_payload(payload)


def is_feature_enabled(db: Session, feature: str) -> bool:
    return get_license_state(db)["features"].get(feature, False)


# ---------- 配额(usage / check) ----------
#
# usage 是租户级的(每个租户独立计数),与 license_state(机器级)正交。
# 因此 usage 函数显式接 tenant_id,不走全局缓存。聚合用与 metrics.py 同款的
# SQL count pattern,单条查询 O(log n),不做对象存储遍历。

# 配额 key → 友好提示文案(触顶时返回给前端用)
QUOTA_LABELS = {
    "max_resumes_per_month": "近 30 天上传简历数",
    "max_hr_users": "HR / 管理员账号数",
    "max_jobs": "岗位数",
}


def get_tenant_usage(db: Session, tenant_id: str) -> dict[str, int]:
    """租户当前用量。配额 key 一一对应:

    - ``max_resumes_per_month`` → 近 30 天 ``Resume.created_at`` 计数
    - ``max_hr_users``          → ``User.role IN ('admin','hr')`` 计数
    - ``max_jobs``              → ``Job`` 计数
    """
    cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=30)
    resumes_30d = int(
        db.scalar(
            select(func.count(Resume.id)).where(
                Resume.tenant_id == tenant_id,
                Resume.created_at >= cutoff,
            )
        )
        or 0
    )
    hr_users = int(
        db.scalar(
            select(func.count(User.id)).where(
                User.tenant_id == tenant_id,
                User.role.in_(("admin", "hr")),
            )
        )
        or 0
    )
    jobs = int(
        db.scalar(
            select(func.count(Job.id)).where(Job.tenant_id == tenant_id)
        )
        or 0
    )
    return {
        "max_resumes_per_month": resumes_30d,
        "max_hr_users": hr_users,
        "max_jobs": jobs,
    }


def check_quota(db: Session, tenant_id: str, key: str) -> tuple[bool, int, int]:
    """是否还能再加一个该 key 对应的资源。

    返回 ``(ok, current_usage, quota_limit)``:
    - ``quota_limit == -1`` 表示无限,``ok`` 恒为 True
    - 否则 ``ok = current_usage < quota_limit``

    用法:在写入路径(POST 上传 / 创建)调用,触顶 → 抛 402。
    """
    state = get_license_state(db)
    limit = state["quotas"].get(key)
    if limit is None:
        # 未知 key,防御性放行(代码 bug 时不应阻塞业务)
        return True, 0, -1
    if limit == -1:
        return True, 0, -1
    usage = get_tenant_usage(db, tenant_id).get(key, 0)
    return usage < limit, usage, limit
