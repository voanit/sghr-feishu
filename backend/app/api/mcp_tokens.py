"""当前登录用户的 WorkBuddy MCP 个人令牌管理 API。"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.domain.models import McpPersonalToken, User
from app.infra.db import get_db
from app.services.mcp_tokens import (
    create_personal_token,
    list_personal_tokens,
    revoke_personal_token,
)

router = APIRouter(prefix="/mcp-tokens", tags=["mcp-tokens"])
DbDep = Annotated[Session, Depends(get_db)]
CurrentUserDep = Annotated[User, Depends(get_current_user)]


class McpTokenCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    expires_at: datetime | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("令牌名称不能为空")
        return value


class McpTokenOut(BaseModel):
    id: str
    name: str
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class McpTokenCreatedOut(McpTokenOut):
    token: str = Field(description="只在创建响应中返回一次的明文令牌")


def _token_out(row: McpPersonalToken) -> McpTokenOut:
    return McpTokenOut(
        id=row.id,
        name=row.name,
        last_used_at=row.last_used_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


@router.post("", response_model=McpTokenCreatedOut, status_code=status.HTTP_201_CREATED)
def create_token(
    body: McpTokenCreateIn,
    db: DbDep,
    current: CurrentUserDep,
) -> McpTokenCreatedOut:
    try:
        row, plaintext = create_personal_token(
            db,
            current,
            name=body.name,
            expires_at=body.expires_at,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    return McpTokenCreatedOut(**_token_out(row).model_dump(), token=plaintext)


@router.get("", response_model=list[McpTokenOut])
def list_tokens(
    db: DbDep,
    current: CurrentUserDep,
) -> list[McpTokenOut]:
    return [_token_out(row) for row in list_personal_tokens(db, current)]


@router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_token(
    token_id: str,
    db: DbDep,
    current: CurrentUserDep,
) -> Response:
    if not revoke_personal_token(db, current, token_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="令牌不存在")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
