"""拾光HR个人工作台的 FastMCP 工具和 Streamable HTTP 应用。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Literal

from fastapi import HTTPException
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy.orm import Session

from app.domain.models import User
from app.infra.db import SessionLocal
from app.mcp.auth import get_current_mcp_principal
from app.services.interview_calendar import (
    ResolvedOwnerIdentity,
    list_calendar_tasks,
    prepare_calendar,
    record_calendar_result,
)

mcp = FastMCP(
    "拾光HR个人工作台",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(
        # 私有化部署地址不固定，MCP 只依赖个人 Bearer 令牌鉴权，不限制 Host。
        enable_dns_rebinding_protection=False,
    ),
)


@contextmanager
def _principal_session() -> Iterator[tuple[Session, User]]:
    principal = get_current_mcp_principal()
    with SessionLocal() as db:
        current = db.get(User, principal.user_id)
        if (
            current is None
            or current.status != "active"
            or current.tenant_id != principal.tenant_id
        ):
            raise ToolError("当前 MCP 用户已失效")
        yield db, current


def _raise_tool_error(exc: HTTPException) -> None:
    # 只向 MCP 客户端返回业务摘要，不透出堆栈、密文或第三方原始响应。
    raise ToolError(str(exc.detail)) from None


@mcp.tool()
def list_interview_calendar_tasks(
    statuses: list[str] | None = None,
    scheduled_from: datetime | None = None,
    scheduled_before: datetime | None = None,
    limit: int = 50,
) -> list[dict]:
    """列出当前 freeaihr 用户有权处理的面试日程任务。"""
    try:
        with _principal_session() as (db, current):
            return [
                item.model_dump(mode="json")
                for item in list_calendar_tasks(
                    db,
                    current,
                    statuses=statuses,
                    scheduled_from=scheduled_from,
                    scheduled_before=scheduled_before,
                    limit=limit,
                )
            ]
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def prepare_interview_calendar(round_id: str) -> dict:
    """重新校验真实排期数据并抢占一次日程创建操作。"""
    try:
        with _principal_session() as (db, current):
            return prepare_calendar(
                db,
                current,
                round_id=round_id,
            ).model_dump(mode="json")
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def record_interview_calendar_result(
    round_id: str,
    operation_id: str,
    result_status: Literal["success", "failed", "uncertain"],
    schedule_id: str | None = None,
    error_summary: str | None = None,
    resolved_owners: list[ResolvedOwnerIdentity] | None = None,
) -> dict:
    """回写当前操作的创建结果和已唯一确认的需求人企微账号。"""
    try:
        with _principal_session() as (db, current):
            return record_calendar_result(
                db,
                current,
                round_id=round_id,
                operation_id=operation_id,
                result_status=result_status,
                schedule_id=schedule_id,
                error_summary=error_summary,
                resolved_owners=resolved_owners or (),
            ).model_dump(mode="json")
    except HTTPException as exc:
        _raise_tool_error(exc)


mcp_http_app = mcp.streamable_http_app()
