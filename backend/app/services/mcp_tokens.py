"""绑定当前用户与租户的个人 MCP 令牌服务。"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.domain.models import McpPersonalToken, User
from app.infra.mcp_tokens import generate_mcp_token, hash_mcp_token


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _as_utc_naive(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def create_personal_token(
    db: Session,
    user: User,
    *,
    name: str,
    expires_at: datetime | None = None,
) -> tuple[McpPersonalToken, str]:
    normalized_name = name.strip()
    normalized_expires_at = _as_utc_naive(expires_at)
    if not normalized_name:
        raise ValueError("令牌名称不能为空")
    if normalized_expires_at is not None and normalized_expires_at <= _utcnow_naive():
        raise ValueError("过期时间必须晚于当前时间")

    plaintext = generate_mcp_token()
    row = McpPersonalToken(
        tenant_id=user.tenant_id,
        user_id=user.id,
        name=normalized_name,
        token_hash=hash_mcp_token(plaintext),
        expires_at=normalized_expires_at,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, plaintext


def authenticate_personal_token(db: Session, plaintext: str) -> User | None:
    now = _utcnow_naive()
    row = db.scalar(
        select(McpPersonalToken).where(
            McpPersonalToken.token_hash == hash_mcp_token(plaintext),
            McpPersonalToken.revoked_at.is_(None),
            or_(McpPersonalToken.expires_at.is_(None), McpPersonalToken.expires_at > now),
        )
    )
    if row is None:
        return None

    user = db.get(User, row.user_id)
    if user is None or user.status != "active" or user.tenant_id != row.tenant_id:
        return None

    row.last_used_at = now
    db.commit()
    return user


def list_personal_tokens(db: Session, user: User) -> list[McpPersonalToken]:
    return list(
        db.scalars(
            select(McpPersonalToken)
            .where(
                McpPersonalToken.user_id == user.id,
                McpPersonalToken.tenant_id == user.tenant_id,
            )
            .order_by(McpPersonalToken.created_at.desc())
        ).all()
    )


def revoke_personal_token(db: Session, user: User, token_id: str) -> bool:
    row = db.scalar(
        select(McpPersonalToken).where(
            McpPersonalToken.id == token_id,
            McpPersonalToken.user_id == user.id,
            McpPersonalToken.tenant_id == user.tenant_id,
        )
    )
    if row is None:
        return False
    if row.revoked_at is None:
        row.revoked_at = _utcnow_naive()
        db.commit()
    return True
