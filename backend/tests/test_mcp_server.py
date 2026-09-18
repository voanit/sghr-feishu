"""MCP Bearer 鉴权与 Streamable HTTP 协议测试。"""
from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.domain.models import Base, Tenant, User
from app.services.mcp_tokens import create_personal_token

engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
Base.metadata.create_all(bind=engine)


def _token() -> tuple[str, User]:
    with TestingSession() as db:
        tenant = Tenant(name=f"mcp-server-{uuid.uuid4().hex[:8]}")
        db.add(tenant)
        db.flush()
        user = User(
            tenant_id=tenant.id,
            email=f"mcp-server-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="unused",
            role="hr",
        )
        db.add(user)
        db.commit()
        _row, plaintext = create_personal_token(db, user, name="协议测试")
        return plaintext, user


def _auth_client() -> TestClient:
    from app.mcp.auth import McpBearerAuthMiddleware, get_current_mcp_principal

    inner = FastAPI()

    @inner.post("/")
    def principal() -> dict[str, str]:
        current = get_current_mcp_principal()
        return {"user_id": current.user_id, "tenant_id": current.tenant_id}

    return TestClient(McpBearerAuthMiddleware(inner, session_factory=TestingSession))


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer invalid-token"},
    ],
)
def test_mcp_rejects_missing_or_invalid_bearer(headers: dict[str, str]) -> None:
    response = _auth_client().post("/", headers=headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "无效或已失效的 MCP 令牌"}


def test_mcp_bearer_sets_only_immutable_user_identity() -> None:
    plaintext, user = _token()
    response = _auth_client().post(
        "/",
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert response.status_code == 200
    assert response.json() == {"user_id": user.id, "tenant_id": user.tenant_id}


def test_mcp_protocol_lists_exact_tools_when_sdk_is_available() -> None:
    pytest.importorskip("mcp", reason="当前后端镜像未安装 pyproject 新增的 MCP SDK")
    from app.mcp.server import mcp

    assert set(mcp._tool_manager._tools) == {  # noqa: SLF001
        "list_interview_calendar_tasks",
        "prepare_interview_calendar",
        "record_interview_calendar_result",
    }


def test_mcp_protocol_accepts_any_host() -> None:
    pytest.importorskip("mcp", reason="当前后端镜像未安装 pyproject 新增的 MCP SDK")
    from app.mcp.auth import McpBearerAuthMiddleware
    from app.mcp.server import mcp_http_app

    plaintext, _user = _token()
    app = McpBearerAuthMiddleware(mcp_http_app, session_factory=TestingSession)
    with TestClient(app) as client:
        response = client.post(
            "/",
            headers={
                "Authorization": f"Bearer {plaintext}",
                "Host": "mcp.any-company.example:9443",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "host-test", "version": "1.0"},
                },
            },
        )

    assert response.status_code == 200, response.text
