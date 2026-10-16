"""LLM 模型路由测试。"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.domain.models import Base, LLMProvider, Tenant, User
from app.infra.crypto import encrypt
from app.integrations.llm.provider import chat
from app.integrations.llm.registry import ResolvedProvider, resolve_provider


@pytest.mark.parametrize("model", ["codeplan/gpt-5.6-sol", "xpai/gpt-5.6-sol"])
def test_unknown_model_prefix_uses_openai_compatible_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    import litellm

    captured: dict[str, object] = {}

    def unknown_provider(**_kwargs: object) -> None:
        raise RuntimeError("unknown provider")

    def completion(**kwargs: object) -> object:
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]
        )

    monkeypatch.setattr(litellm, "get_llm_provider", unknown_provider)
    monkeypatch.setattr(litellm, "completion", completion)

    result = chat(
        [{"role": "user", "content": "ping"}],
        provider=ResolvedProvider(
            base_url="https://llm.example.com/v1",
            api_key="test-key",
            model=model,
            source="test",
        ),
    )

    assert result == "ok"
    assert captured["model"] == model
    assert captured["api_base"] == "https://llm.example.com/v1"
    assert captured["custom_llm_provider"] == "openai"
    # 自定义 OpenAI 兼容模型可能是 reasoning 模型，不能强行传 temperature=0.7。
    assert "temperature" not in captured


def test_known_model_prefix_keeps_litellm_native_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import litellm

    captured: dict[str, object] = {}
    monkeypatch.setattr(litellm, "get_llm_provider", lambda **_kwargs: None)

    def completion(**kwargs: object) -> object:
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]
        )

    monkeypatch.setattr(litellm, "completion", completion)

    chat(
        [{"role": "user", "content": "ping"}],
        provider=ResolvedProvider(
            base_url="https://api.deepseek.com/v1",
            api_key="test-key",
            model="deepseek/deepseek-chat",
            source="test",
        ),
    )

    assert "custom_llm_provider" not in captured
    assert captured["temperature"] == 0.7


def test_resolve_provider_is_scoped_to_logged_in_user() -> None:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    with Session(engine) as db:
        tenant = Tenant(name=f"llm-{uuid.uuid4().hex[:8]}")
        first = User(
            tenant_id=tenant.id,
            email=f"first-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="unused",
            role="admin",
        )
        second = User(
            tenant_id=tenant.id,
            email=f"second-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="unused",
            role="admin",
        )
        db.add(tenant)
        db.flush()
        first.tenant_id = tenant.id
        second.tenant_id = tenant.id
        db.add_all([first, second])
        db.flush()
        db.add_all(
            [
                LLMProvider(
                    tenant_id=tenant.id,
                    created_by=first.id,
                    name="first",
                    api_key_encrypted=encrypt("first-key"),
                    model="xpai/first",
                    is_active=True,
                ),
                LLMProvider(
                    tenant_id=tenant.id,
                    created_by=second.id,
                    name="second",
                    api_key_encrypted=encrypt("second-key"),
                    model="codeplan/second",
                    is_active=True,
                ),
            ]
        )
        db.commit()

        assert resolve_provider(db, tenant.id, first.id).model == "xpai/first"
        assert resolve_provider(db, tenant.id, second.id).model == "codeplan/second"
