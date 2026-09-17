"""WorkBuddy 个人 MCP 令牌的摘要存储、认证和用户隔离测试。"""
from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.auth import get_current_user
from app.domain import models
from app.domain.models import Base, InterviewRound, Tenant, User
from app.infra.db import get_db

engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
Base.metadata.create_all(bind=engine)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _make_user(db: Session, *, tenant: Tenant | None = None) -> tuple[Tenant, User]:
    tenant = tenant or Tenant(name=f"mcp-{uuid.uuid4().hex[:8]}")
    if tenant.id is None:
        db.add(tenant)
        db.flush()
    user = User(
        tenant_id=tenant.id,
        email=f"mcp-{uuid.uuid4().hex[:8]}@example.com",
        password_hash="unused",
        role="hr",
    )
    db.add(user)
    db.commit()
    return tenant, user


def test_mcp_personal_token_schema() -> None:
    token_model = getattr(models, "McpPersonalToken", None)
    assert token_model is not None
    columns = token_model.__table__.columns
    assert set(columns.keys()) == {
        "id",
        "tenant_id",
        "user_id",
        "name",
        "token_hash",
        "last_used_at",
        "expires_at",
        "revoked_at",
        "created_at",
    }
    assert columns["token_hash"].unique is True


def test_interview_round_has_workbuddy_calendar_lock_fields() -> None:
    columns = InterviewRound.__table__.columns
    assert "calendar_source" in columns
    assert "calendar_operation_id" in columns
    assert "calendar_operation_started_at" in columns


def test_token_service_stores_hash_and_rejects_revoked_expired_or_disabled() -> None:
    from app.services.mcp_tokens import (
        authenticate_personal_token,
        create_personal_token,
        revoke_personal_token,
    )

    with TestingSession() as db:
        _tenant, user = _make_user(db)
        row, plaintext = create_personal_token(db, user, name="WorkBuddy")
        assert plaintext.startswith("sghr_mcp_")
        assert row.token_hash != plaintext
        assert plaintext not in repr(row.__dict__)
        assert authenticate_personal_token(db, plaintext).id == user.id
        db.refresh(row)
        assert row.last_used_at is not None

        assert revoke_personal_token(db, user, row.id) is True
        assert authenticate_personal_token(db, plaintext) is None

        expired_row, expired_plaintext = create_personal_token(
            db,
            user,
            name="Expired",
            expires_at=_now() + timedelta(minutes=1),
        )
        expired_row.expires_at = _now() - timedelta(seconds=1)
        db.commit()
        assert authenticate_personal_token(db, expired_plaintext) is None

        active_row, active_plaintext = create_personal_token(db, user, name="Disabled")
        user.status = "disabled"
        db.commit()
        assert authenticate_personal_token(db, active_plaintext) is None
        assert active_row.revoked_at is None


def test_token_api_returns_plaintext_once_and_isolates_users() -> None:
    from app.api.mcp_tokens import router
    from app.domain.models import McpPersonalToken
    from app.infra.mcp_tokens import hash_mcp_token

    app = FastAPI()
    app.include_router(router, prefix="/api")
    current_user_id = {"value": ""}

    def test_db() -> Generator[Session, None, None]:
        with TestingSession() as db:
            yield db

    def test_current(db: Annotated[Session, Depends(get_db)]) -> User:
        user = db.get(User, current_user_id["value"])
        assert user is not None
        return user

    app.dependency_overrides[get_db] = test_db
    app.dependency_overrides[get_current_user] = test_current
    client = TestClient(app)

    with TestingSession() as db:
        tenant, first_user = _make_user(db)
        _same_tenant, second_user = _make_user(db, tenant=tenant)

    current_user_id["value"] = first_user.id
    created = client.post(
        "/api/mcp-tokens",
        json={"name": "我的 WorkBuddy", "expires_at": None},
    )
    assert created.status_code == 201, created.text
    plaintext = created.json()["token"]
    token_id = created.json()["id"]

    with TestingSession() as db:
        row = db.scalar(
            select(McpPersonalToken).where(McpPersonalToken.id == token_id)
        )
        assert row is not None
        assert row.user_id == first_user.id
        assert row.token_hash == hash_mcp_token(plaintext)

    listed = client.get("/api/mcp-tokens")
    assert listed.status_code == 200
    assert listed.json()[0]["id"] == token_id
    assert plaintext not in listed.text
    assert "token_hash" not in listed.text

    current_user_id["value"] = second_user.id
    assert client.get("/api/mcp-tokens").json() == []
    assert client.delete(f"/api/mcp-tokens/{token_id}").status_code == 404

    current_user_id["value"] = first_user.id
    assert client.delete(f"/api/mcp-tokens/{token_id}").status_code == 204

    revoked = client.get("/api/mcp-tokens")
    assert revoked.status_code == 200
    assert revoked.json()[0]["revoked_at"] is not None


def test_token_api_rejects_expiration_in_the_past() -> None:
    from app.api.mcp_tokens import router

    app = FastAPI()
    app.include_router(router, prefix="/api")

    with TestingSession() as db:
        _tenant, user = _make_user(db)

    def test_db() -> Generator[Session, None, None]:
        with TestingSession() as db:
            yield db

    def test_current(db: Annotated[Session, Depends(get_db)]) -> User:
        current = db.get(User, user.id)
        assert current is not None
        return current

    app.dependency_overrides[get_db] = test_db
    app.dependency_overrides[get_current_user] = test_current
    response = TestClient(app).post(
        "/api/mcp-tokens",
        json={"name": "Expired", "expires_at": (_now() - timedelta(minutes=1)).isoformat()},
    )
    assert response.status_code == 422
