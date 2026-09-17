"""MCP Streamable HTTP 的个人令牌 Bearer 鉴权。"""
from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy.orm import Session
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.infra.db import SessionLocal
from app.services.mcp_tokens import authenticate_personal_token


@dataclass(frozen=True)
class McpPrincipal:
    user_id: str
    tenant_id: str


current_mcp_principal: ContextVar[McpPrincipal | None] = ContextVar(
    "current_mcp_principal",
    default=None,
)


def get_current_mcp_principal() -> McpPrincipal:
    principal = current_mcp_principal.get()
    if principal is None:
        raise RuntimeError("MCP 请求缺少认证身份")
    return principal


def parse_bearer(headers: list[tuple[bytes, bytes]]) -> str | None:
    values = [value.decode("latin-1") for name, value in headers if name.lower() == b"authorization"]
    if len(values) != 1:
        return None
    parts = values[0].split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1]


class McpBearerAuthMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        session_factory: Callable[[], Session] = SessionLocal,
    ) -> None:
        self.app = app
        self.session_factory = session_factory

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        token = parse_bearer(scope.get("headers", []))
        with self.session_factory() as db:
            user = authenticate_personal_token(db, token) if token else None
            principal = McpPrincipal(user.id, user.tenant_id) if user else None
        if principal is None:
            await JSONResponse(
                {"detail": "无效或已失效的 MCP 令牌"},
                status_code=401,
            )(scope, receive, send)
            return

        reset = current_mcp_principal.set(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            current_mcp_principal.reset(reset)
