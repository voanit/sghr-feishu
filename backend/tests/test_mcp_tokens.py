"""WorkBuddy 个人 MCP 令牌的摘要存储、认证和用户隔离测试。"""
from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Annotated

import pytest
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
        "token_encrypted",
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
    )

    with TestingSession() as db:
        _tenant, user = _make_user(db)
        row, plaintext = create_personal_token(db, user, name="WorkBuddy")
        assert plaintext.startswith("sghr_mcp_")
        assert row.token_hash != plaintext
        assert row.token_encrypted is not None
        assert plaintext not in row.token_encrypted
        assert plaintext not in repr(row.__dict__)
        assert authenticate_personal_token(db, plaintext).id == user.id
        db.refresh(row)
        assert row.last_used_at is not None

        row.revoked_at = _now()
        db.commit()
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


def test_delete_personal_token_removes_active_and_legacy_revoked_rows() -> None:
    from app.services.mcp_tokens import create_personal_token, delete_personal_token

    with TestingSession() as db:
        tenant, user = _make_user(db)
        _same_tenant, other_user = _make_user(db, tenant=tenant)
        active_row, _active_plaintext = create_personal_token(db, user, name="Active")
        revoked_row, _revoked_plaintext = create_personal_token(db, user, name="Revoked")
        revoked_row.revoked_at = _now()
        db.commit()

        assert delete_personal_token(db, other_user, active_row.id) is False
        assert db.get(models.McpPersonalToken, active_row.id) is not None

        assert delete_personal_token(db, user, active_row.id) is True
        assert db.get(models.McpPersonalToken, active_row.id) is None

        assert delete_personal_token(db, user, revoked_row.id) is True
        assert db.get(models.McpPersonalToken, revoked_row.id) is None


def test_token_secret_service_enforces_owner_lifecycle_and_history() -> None:
    from app.services import mcp_tokens

    assert callable(getattr(mcp_tokens, "get_personal_token_secret", None))
    assert getattr(mcp_tokens, "McpTokenNotFoundError", None) is not None
    assert getattr(mcp_tokens, "McpTokenSecretUnavailableError", None) is not None

    with TestingSession() as db:
        tenant, user = _make_user(db)
        _same_tenant, other_user = _make_user(db, tenant=tenant)
        row, plaintext = mcp_tokens.create_personal_token(db, user, name="Viewable")

        assert mcp_tokens.get_personal_token_secret(db, user, row.id) == plaintext
        with pytest.raises(mcp_tokens.McpTokenNotFoundError):
            mcp_tokens.get_personal_token_secret(db, other_user, row.id)

        row.revoked_at = _now()
        db.commit()
        with pytest.raises(mcp_tokens.McpTokenSecretUnavailableError):
            mcp_tokens.get_personal_token_secret(db, user, row.id)

        expired_row, _expired_plaintext = mcp_tokens.create_personal_token(
            db,
            user,
            name="Expired",
            expires_at=_now() + timedelta(minutes=1),
        )
        expired_row.expires_at = _now() - timedelta(seconds=1)
        db.commit()
        with pytest.raises(mcp_tokens.McpTokenSecretUnavailableError):
            mcp_tokens.get_personal_token_secret(db, user, expired_row.id)

        historical_row, _historical_plaintext = mcp_tokens.create_personal_token(
            db, user, name="Historical"
        )
        historical_row.token_encrypted = None
        db.commit()
        with pytest.raises(mcp_tokens.McpTokenSecretUnavailableError):
            mcp_tokens.get_personal_token_secret(db, user, historical_row.id)


def test_token_api_returns_plaintext_without_cache_and_isolates_users() -> None:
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
        _other_tenant, third_user = _make_user(db)

    current_user_id["value"] = first_user.id
    created = client.post(
        "/api/mcp-tokens",
        json={"name": "我的 WorkBuddy", "expires_at": None},
    )
    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "no-store"
    plaintext = created.json()["token"]
    token_id = created.json()["id"]

    with TestingSession() as db:
        row = db.scalar(
            select(McpPersonalToken).where(McpPersonalToken.id == token_id)
        )
        assert row is not None
        assert row.user_id == first_user.id
        assert row.token_hash == hash_mcp_token(plaintext)
        assert row.token_encrypted is not None
        token_hash = row.token_hash
        encrypted = row.token_encrypted

    revealed = client.get(f"/api/mcp-tokens/{token_id}/secret")
    assert revealed.status_code == 200, revealed.text
    assert revealed.json() == {"token": plaintext}
    assert revealed.headers["cache-control"] == "no-store"

    listed = client.get("/api/mcp-tokens")
    assert listed.status_code == 200
    assert listed.json()[0]["id"] == token_id
    assert plaintext not in listed.text
    assert "token_hash" not in listed.text
    assert "token_encrypted" not in listed.text

    current_user_id["value"] = second_user.id
    assert client.get("/api/mcp-tokens").json() == []
    assert client.delete(f"/api/mcp-tokens/{token_id}").status_code == 404
    other_user_reveal = client.get(f"/api/mcp-tokens/{token_id}/secret")
    assert other_user_reveal.status_code == 404
    assert plaintext not in other_user_reveal.text
    assert token_hash not in other_user_reveal.text
    assert encrypted not in other_user_reveal.text

    current_user_id["value"] = third_user.id
    assert client.get(f"/api/mcp-tokens/{token_id}/secret").status_code == 404

    current_user_id["value"] = first_user.id
    assert client.delete(f"/api/mcp-tokens/{token_id}").status_code == 204
    deleted_reveal = client.get(f"/api/mcp-tokens/{token_id}/secret")
    assert deleted_reveal.status_code == 404
    assert plaintext not in deleted_reveal.text
    assert token_hash not in deleted_reveal.text
    assert encrypted not in deleted_reveal.text
    assert client.get("/api/mcp-tokens").json() == []

    legacy_revoked = client.post("/api/mcp-tokens", json={"name": "Legacy revoked"})
    assert legacy_revoked.status_code == 201, legacy_revoked.text
    legacy_revoked_id = legacy_revoked.json()["id"]
    with TestingSession() as db:
        legacy_revoked_row = db.get(McpPersonalToken, legacy_revoked_id)
        assert legacy_revoked_row is not None
        legacy_revoked_row.revoked_at = _now()
        db.commit()
    assert client.delete(f"/api/mcp-tokens/{legacy_revoked_id}").status_code == 204
    assert all(
        token["id"] != legacy_revoked_id
        for token in client.get("/api/mcp-tokens").json()
    )

    expired = client.post(
        "/api/mcp-tokens",
        json={
            "name": "Expired",
            "expires_at": (_now() + timedelta(minutes=1)).isoformat(),
        },
    )
    assert expired.status_code == 201, expired.text
    expired_token_id = expired.json()["id"]
    expired_plaintext = expired.json()["token"]
    with TestingSession() as db:
        expired_row = db.get(McpPersonalToken, expired_token_id)
        assert expired_row is not None
        expired_row.expires_at = _now() - timedelta(seconds=1)
        db.commit()
        expired_encrypted = expired_row.token_encrypted
        expired_hash = expired_row.token_hash
    expired_reveal = client.get(f"/api/mcp-tokens/{expired_token_id}/secret")
    assert expired_reveal.status_code == 409
    assert expired_plaintext not in expired_reveal.text
    assert expired_encrypted not in expired_reveal.text
    assert expired_hash not in expired_reveal.text

    historical = client.post("/api/mcp-tokens", json={"name": "Historical"})
    assert historical.status_code == 201, historical.text
    historical_token_id = historical.json()["id"]
    historical_plaintext = historical.json()["token"]
    with TestingSession() as db:
        historical_row = db.get(McpPersonalToken, historical_token_id)
        assert historical_row is not None
        historical_row.token_encrypted = None
        historical_hash = historical_row.token_hash
        db.commit()
    historical_reveal = client.get(f"/api/mcp-tokens/{historical_token_id}/secret")
    assert historical_reveal.status_code == 409
    assert historical_plaintext not in historical_reveal.text
    assert historical_hash not in historical_reveal.text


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
