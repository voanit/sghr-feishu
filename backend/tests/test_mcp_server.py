"""MCP Bearer 鉴权与 Streamable HTTP 协议测试。"""
from __future__ import annotations

import json
import uuid
from urllib.parse import quote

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
        "open_recruitment_workbench",
        "get_recruitment_overview",
        "list_candidates",
        "get_candidate_detail",
        "list_positions",
        "preview_interview_invite",
        "confirm_interview_invite",
        "preview_offer",
        "confirm_offer",
        "schedule_interview_round",
        "get_interview_calendar_task",
        "list_interview_calendar_tasks",
        "prepare_interview_calendar",
        "record_interview_calendar_result",
    }


def test_mcp_protocol_accepts_any_host_and_serves_workbench(monkeypatch) -> None:
    pytest.importorskip("mcp", reason="当前后端镜像未安装 pyproject 新增的 MCP SDK")
    from app.mcp import server
    from app.mcp.auth import McpBearerAuthMiddleware

    plaintext, user = _token()
    monkeypatch.setattr(server, "SessionLocal", TestingSession)
    assert server.WORKBENCH_URI.startswith("ui://freeaihr/recruitment-workbench/")
    assert server.WORKBENCH_VERSION in server.WORKBENCH_URI
    app = McpBearerAuthMiddleware(server.mcp_http_app, session_factory=TestingSession)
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

        def rpc(method: str, params: dict) -> dict:
            response = client.post("/", headers={
                "Authorization": f"Bearer {plaintext}",
                "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            assert response.status_code == 200
            return response.json()

        tools = rpc("tools/list", {})["result"]["tools"]
        opening = next(tool for tool in tools if tool["name"] == "open_recruitment_workbench")
        assert opening["_meta"]["ui"]["resourceUri"] == server.WORKBENCH_URI
        candidates_tool = next(tool for tool in tools if tool["name"] == "list_candidates")
        assert set(candidates_tool["inputSchema"]["properties"]) == {
            "keyword",
            "job_id",
            "recruitment_status",
            "interview_status",
            "limit",
            "offset",
        }
        schedule_tool = next(tool for tool in tools if tool["name"] == "schedule_interview_round")
        assert set(schedule_tool["inputSchema"]["properties"]) == {
            "candidate_id",
            "job_id",
            "scheduled_at",
            "scheduled_end_at",
            "stage",
            "round_no",
            "location",
            "meeting_url",
            "meeting_no",
            "notify_email",
            "group_id",
            "notify_candidate_email",
            "notify_group",
        }
        candidate_result = rpc(
            "tools/call",
            {"name": "list_candidates", "arguments": {"limit": 20, "offset": 0}},
        )["result"]
        assert candidate_result["structuredContent"] == {
            "items": [],
            "total": 0,
            "limit": 20,
            "offset": 0,
        }
        result = rpc("tools/call", {"name": "open_recruitment_workbench",
                                    "arguments": {"period": "today"}})["result"]
        assert result["structuredContent"]["period"] == "today"
        assert result["_meta"] == opening["_meta"]
        html = rpc("resources/read", {"uri": server.WORKBENCH_URI})["result"]["contents"][0]
        assert html["mimeType"] == "text/html;profile=mcp-app"
        assert "拾光招聘工作台" in html["text"]
        assert "<script" in html["text"]
        assert "callServerTool" in html["text"]
        assert "get_candidate_detail" in html["text"]
        assert "candidate-detail" in html["text"]
        uri = "freeaihr://workbench/tasks/" + quote(json.dumps({"offset": 100}), safe="")
        data = rpc("resources/read", {"uri": uri})["result"]["contents"][0]
        page = json.loads(data["text"])
        assert page["items"] == []
        assert page["offset"] == 100
        invalid_uri = "freeaihr://workbench/tasks/" + quote('{"tenant_id":"injected"}', safe="")
        assert "error" in rpc("resources/read", {"uri": invalid_uri})
        with TestingSession() as db:
            db.get(User, user.id).role = "viewer"
            db.commit()
        assert "error" in rpc("resources/read", {"uri": uri})
        assert rpc("tools/call", {"name": "open_recruitment_workbench", "arguments": {}})["result"]["isError"]
