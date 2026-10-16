"""按登录用户选择 LLM Provider。

LLM 密钥属于个人配置。调用方必须传入租户和用户 ID，只读取该用户自己激活的
``LLMProvider``；没有配置时直接报错，不使用租户级、``.env`` 或 mock 兜底。
模型字符串保持用户输入的原值，具体路由由 :mod:`app.integrations.llm.provider`
在调用时判断。
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models import LLMProvider
from app.infra.crypto import decrypt


class LLMConfigurationError(RuntimeError):
    """当前登录用户没有可用的个人 LLM 配置。"""


@dataclass
class ResolvedProvider:
    """业务层使用的扁平结构。

    业务侧始终走真实配置；``is_mock`` 仅为保持旧数据结构兼容，不再由解析器返回。
    """

    base_url: str | None
    api_key: str | None
    model: str
    source: str  # db
    is_mock: bool = False


def resolve_provider(
    db: Session,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> ResolvedProvider:
    """读取当前登录用户激活的 Provider，未配置时给出可操作的错误。"""
    if not tenant_id or not user_id:
        raise LLMConfigurationError("LLM 配置必须绑定当前登录用户，请先登录后配置个人 Provider")

    row = db.scalars(
        select(LLMProvider)
        .where(
            LLMProvider.tenant_id == tenant_id,
            LLMProvider.created_by == user_id,
            LLMProvider.is_active.is_(True),
        )
        .limit(1)
    ).first()
    if row is None:
        raise LLMConfigurationError("当前登录用户未配置或未激活 LLM，请到「系统 → LLM 配置」添加个人 Provider")

    api_key = decrypt(row.api_key_encrypted)
    if not api_key:
        raise LLMConfigurationError("当前登录用户的 LLM API key 无法解密，请重新保存个人 Provider")
    return ResolvedProvider(
        base_url=row.base_url,
        api_key=api_key,
        model=row.model,
        source="db",
        is_mock=False,
    )
