"""企业微信基础配置、内部群目录和绑定就绪校验。

使用内存 SQLite + FastAPI 依赖覆盖，不连接项目默认 PostgreSQL，更不会调用真实企微。
"""
from __future__ import annotations

from collections.abc import Generator

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import wecom as wecom_api
from app.api.auth import get_current_user
from app.api.wecom import router
from app.domain.models import (
    AuditLog,
    Base,
    Candidate,
    Job,
    JobOwner,
    JobOwnerLink,
    Resume,
    Tenant,
    User,
    WeComIntegrationConfig,
    WeComInternalGroup,
    WeComSendRecord,
)
from app.infra.crypto import decrypt, encrypt
from app.infra.db import get_db
from app.integrations.wecom import WeComError
from app.integrations.wecom import client as wecom_client

engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
Base.metadata.create_all(bind=engine)

app = FastAPI()
app.include_router(router, prefix="/api")
_current_user_id = {"value": ""}


def _test_db() -> Generator[Session, None, None]:
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()


def _test_current(db: Session = Depends(get_db)) -> User:
    user = db.get(User, _current_user_id["value"])
    assert user is not None
    return user


app.dependency_overrides[get_db] = _test_db
app.dependency_overrides[get_current_user] = _test_current
client = TestClient(app)


def _make_tenant_user(*, role: str = "admin") -> tuple[Tenant, User]:
    with TestingSession() as db:
        tenant = Tenant(name="企微测试租户")
        db.add(tenant)
        db.flush()
        user = User(
            tenant_id=tenant.id,
            email=f"{tenant.id}@example.com",
            password_hash="unused",
            role=role,
        )
        db.add(user)
        db.commit()
        return tenant, user


def _as(user: User) -> None:
    _current_user_id["value"] = user.id


def test_webhook_file_client_uses_upload_and_file_protocol(monkeypatch) -> None:
    requests: list[dict] = []

    def fake_post(url: str, **kwargs):
        requests.append({"url": url, **kwargs})
        if url.endswith("/webhook/upload_media"):
            return type(
                "Response",
                (),
                {"status_code": 200, "json": lambda self: {"errcode": 0, "media_id": "m1"}},
            )()
        return type(
            "Response",
            (),
            {"status_code": 200, "json": lambda self: {"errcode": 0}},
        )()

    monkeypatch.setattr(wecom_client.httpx, "post", fake_post)
    webhook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=unit-test-key"
    media_id = wecom_client.upload_webhook_file(
        webhook,
        filename="候选人.pdf",
        data=b"%PDF-test",
        mime_type="application/pdf",
    )
    assert media_id == "m1"
    assert requests[0]["params"] == {"key": "unit-test-key", "type": "file"}
    assert requests[0]["files"]["media"] == (
        "候选人.pdf",
        b"%PDF-test",
        "application/pdf",
    )

    assert wecom_client.send_webhook_file(webhook, media_id)[0] is True
    assert requests[1]["json"] == {"msgtype": "file", "file": {"media_id": "m1"}}


def test_config_encrypts_secret_and_never_returns_it() -> None:
    tenant, admin = _make_tenant_user()
    _as(admin)
    secret = "wecom-secret-must-not-leak"

    response = client.put(
        "/api/wecom/config",
        json={
            "corp_id": "ww-test-corp",
            "agent_id": "1000002",
            "secret": secret,
            "is_enabled": True,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["secret_set"] is True
    assert secret not in response.text
    assert "secret_masked" not in response.json()

    with TestingSession() as db:
        row = db.scalars(
            select(WeComIntegrationConfig).where(
                WeComIntegrationConfig.tenant_id == tenant.id
            )
        ).one()
        assert row.secret_encrypted != secret
        assert decrypt(row.secret_encrypted) == secret
        assert db.query(AuditLog).filter(
            AuditLog.tenant_id == tenant.id,
            AuditLog.entity_type == "wecom_config",
            AuditLog.action == "create",
        ).count() == 1


def test_group_crud_is_tenant_scoped_and_webhook_never_returns() -> None:
    first_tenant, first_admin = _make_tenant_user()
    _second_tenant, second_admin = _make_tenant_user()
    _as(first_admin)
    webhook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=unit-test-key"

    created = client.post(
        "/api/wecom/groups",
        json={
            "name": "技术面试官群",
            "provider": "webhook",
            "webhook_url": webhook,
            "description": "仅内部面试官",
            "is_enabled": True,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["webhook_set"] is True
    assert webhook not in created.text
    group_id = body["id"]

    updated = client.put(
        f"/api/wecom/groups/{group_id}", json={"is_enabled": False}
    )
    assert updated.status_code == 200
    assert updated.json()["is_enabled"] is False

    _as(second_admin)
    assert client.get("/api/wecom/groups").json() == []
    assert client.put(
        f"/api/wecom/groups/{group_id}", json={"is_enabled": True}
    ).status_code == 404

    with TestingSession() as db:
        row = db.get(WeComInternalGroup, group_id)
        assert row is not None and row.tenant_id == first_tenant.id
        assert decrypt(row.webhook_url_encrypted or "") == webhook


def test_user_binding_is_unique_within_tenant() -> None:
    _tenant, first_user = _make_tenant_user()
    with TestingSession() as db:
        second_user = User(
            tenant_id=first_user.tenant_id,
            email="second@example.com",
            password_hash="unused",
            role="hr",
        )
        db.add(second_user)
        db.commit()

    _as(first_user)
    first = client.put(
        "/api/wecom/me-binding", json={"wecom_userid": "zhangsan"}
    )
    assert first.status_code == 200 and first.json()["is_bound"] is True

    _as(second_user)
    duplicate = client.put(
        "/api/wecom/me-binding", json={"wecom_userid": "zhangsan"}
    )
    assert duplicate.status_code == 409


class _MemoryStore:
    async def get(self, key: str) -> bytes:
        assert key == "resumes/test/resume.pdf"
        return b"%PDF-1.4 unit test resume"


def _make_resume_share_data(tenant: Tenant) -> tuple[Candidate, Resume, Job, JobOwner, WeComInternalGroup]:
    with TestingSession() as db:
        candidate = Candidate(
            tenant_id=tenant.id,
            name="张三<@all>",
            stage="interviewing",
        )
        job = Job(
            tenant_id=tenant.id,
            title="后端工程师",
            level="intermediate",
            description="",
            skills=[],
        )
        owner = JobOwner(
            tenant_id=tenant.id,
            name="技术负责人",
            wecom_userid="tech-owner",
        )
        group = WeComInternalGroup(
            tenant_id=tenant.id,
            name="技术面试官群",
            provider="webhook",
            webhook_url_encrypted=encrypt(
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=unit-test-key"
            ),
            is_enabled=True,
        )
        db.add_all([candidate, job, owner, group])
        db.flush()
        resume = Resume(
            tenant_id=tenant.id,
            candidate_id=candidate.id,
            file_name="张三-后端工程师.pdf",
            file_size=26,
            file_mime="application/pdf",
            storage_key="resumes/test/resume.pdf",
            source="upload",
            parsed_data={"skills": ["Python", "FastAPI"]},
            applied_job_id=job.id,
            work_years="5年",
            city="北京",
        )
        db.add_all([resume, JobOwnerLink(job_id=job.id, owner_id=owner.id)])
        db.commit()
        return candidate, resume, job, owner, group


def test_resume_share_sends_card_and_file_once_without_changing_stage(monkeypatch) -> None:
    tenant, admin = _make_tenant_user()
    _as(admin)
    candidate, resume, job, owner, group = _make_resume_share_data(tenant)
    calls: list[tuple[str, object]] = []

    def fake_markdown(webhook_url: str, content: str) -> tuple[bool, str]:
        calls.append(("card", content))
        assert webhook_url.endswith("unit-test-key")
        assert "张三&lt;@all&gt;" in content
        assert "<@tech-owner>" in content
        assert "后端工程师" in content
        assert "HR 备注：建议进入复试，避免 &lt;@all&gt;" in content
        return True, "ok"

    def fake_upload(
        webhook_url: str,
        *,
        filename: str,
        data: bytes,
        mime_type: str,
    ) -> str:
        calls.append(("upload", filename))
        assert webhook_url.endswith("unit-test-key")
        assert data.startswith(b"%PDF-")
        assert mime_type == "application/pdf"
        return "media-unit-test"

    def fake_file(webhook_url: str, media_id: str) -> tuple[bool, str]:
        calls.append(("file", media_id))
        assert webhook_url.endswith("unit-test-key")
        return True, "ok"

    monkeypatch.setattr(wecom_api, "build_object_store", lambda: _MemoryStore())
    monkeypatch.setattr(wecom_api, "send_webhook_markdown", fake_markdown)
    monkeypatch.setattr(wecom_api, "upload_webhook_file", fake_upload)
    monkeypatch.setattr(wecom_api, "send_webhook_file", fake_file)
    payload = {
        "candidate_id": candidate.id,
        "resume_id": resume.id,
        "group_id": group.id,
        "owner_ids": [owner.id],
        "note": "建议进入复试，避免 <@all>",
        "idempotency_key": "resume-share-unit-1",
    }

    first = client.post("/api/wecom/resume-shares", json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "success"
    assert [step["status"] for step in first.json()["steps"]] == [
        "success",
        "success",
        "success",
    ]
    second = client.post("/api/wecom/resume-shares", json=payload)
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    changed_note = client.post(
        "/api/wecom/resume-shares",
        json={**payload, "note": "同一个幂等键不能更换备注"},
    )
    assert changed_note.status_code == 409
    assert [name for name, _ in calls] == ["card", "upload", "file"]

    with TestingSession() as db:
        stored_candidate = db.get(Candidate, candidate.id)
        assert stored_candidate is not None and stored_candidate.stage == "interviewing"
        record = db.scalars(
            select(WeComSendRecord).where(
                WeComSendRecord.idempotency_key == "resume-share-unit-1"
            )
        ).one()
        assert decrypt(record.external_reference_encrypted or "") == "media-unit-test"
        assert record.payload_summary["file_size"] == resume.file_size
        assert record.payload_summary["note"] == "建议进入复试，避免 <@all>"
        assert db.query(AuditLog).filter(
            AuditLog.entity_type == "wecom_send_record",
            AuditLog.action == "resume_share",
            AuditLog.result == "success",
        ).count() == 1


def test_resume_share_allows_name_only_owner_and_no_mention(monkeypatch) -> None:
    tenant, admin = _make_tenant_user()
    _as(admin)
    candidate, resume, _job, owner, group = _make_resume_share_data(tenant)
    with TestingSession() as db:
        row = db.get(JobOwner, owner.id)
        assert row is not None
        row.wecom_userid = None
        db.commit()
    calls: list[str] = []

    def fake_markdown(_webhook_url: str, content: str) -> tuple[bool, str]:
        calls.append(content)
        assert "技术负责人" in content
        assert "<@" not in content
        return True, "ok"

    monkeypatch.setattr(wecom_api, "build_object_store", lambda: _MemoryStore())
    monkeypatch.setattr(wecom_api, "send_webhook_markdown", fake_markdown)
    monkeypatch.setattr(
        wecom_api,
        "upload_webhook_file",
        lambda *_args, **_kwargs: "media-name-only-owner",
    )
    monkeypatch.setattr(
        wecom_api,
        "send_webhook_file",
        lambda *_args: (True, "ok"),
    )
    response = client.post(
        "/api/wecom/resume-shares",
        json={
            "candidate_id": candidate.id,
            "resume_id": resume.id,
            "group_id": group.id,
            "owner_ids": [owner.id],
            "idempotency_key": "resume-share-name-only",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "success"
    assert len(calls) == 1


def test_resume_share_retries_only_failed_file_step(monkeypatch) -> None:
    tenant, admin = _make_tenant_user()
    _as(admin)
    candidate, resume, _job, owner, group = _make_resume_share_data(tenant)
    calls: list[str] = []
    fail_once = {"value": True}

    monkeypatch.setattr(wecom_api, "build_object_store", lambda: _MemoryStore())
    monkeypatch.setattr(
        wecom_api,
        "send_webhook_markdown",
        lambda *_args: (calls.append("card") or (True, "ok")),
    )
    monkeypatch.setattr(
        wecom_api,
        "upload_webhook_file",
        lambda *_args, **_kwargs: (calls.append("upload") or "media-unit-test"),
    )

    def fake_file(*_args) -> tuple[bool, str]:
        calls.append("file")
        if fail_once["value"]:
            fail_once["value"] = False
            raise WeComError("发送简历文件失败：unit test")
        return True, "ok"

    monkeypatch.setattr(wecom_api, "send_webhook_file", fake_file)
    payload = {
        "candidate_id": candidate.id,
        "resume_id": resume.id,
        "group_id": group.id,
        "owner_ids": [owner.id],
        "idempotency_key": "resume-share-retry-1",
    }

    failed = client.post("/api/wecom/resume-shares", json=payload)
    assert failed.status_code == 200
    assert failed.json()["status"] == "failed"
    retried = client.post("/api/wecom/resume-shares", json=payload)
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "success"
    assert calls == ["card", "upload", "file", "upload", "file"]


def test_resume_share_rejects_blank_idempotency_key() -> None:
    _tenant, admin = _make_tenant_user()
    _as(admin)
    response = client.post(
        "/api/wecom/resume-shares",
        json={
            "candidate_id": "candidate",
            "resume_id": "resume",
            "group_id": "group",
            "owner_ids": ["owner"],
            "idempotency_key": "        ",
        },
    )
    assert response.status_code == 422


def test_resume_share_rejects_invalid_owner_userid(monkeypatch) -> None:
    tenant, admin = _make_tenant_user()
    _as(admin)
    candidate, resume, _job, owner, group = _make_resume_share_data(tenant)
    with TestingSession() as db:
        row = db.get(JobOwner, owner.id)
        assert row is not None
        row.wecom_userid = "all"
        db.commit()
    monkeypatch.setattr(wecom_api, "build_object_store", lambda: _MemoryStore())

    response = client.post(
        "/api/wecom/resume-shares",
        json={
            "candidate_id": candidate.id,
            "resume_id": resume.id,
            "group_id": group.id,
            "owner_ids": [owner.id],
            "idempotency_key": "resume-share-invalid-owner",
        },
    )
    assert response.status_code == 400
    assert "账号格式无效" in response.json()["detail"]


def test_resume_share_rejects_group_and_owner_outside_scope(monkeypatch) -> None:
    tenant, admin = _make_tenant_user()
    other_tenant, _other_admin = _make_tenant_user()
    _as(admin)
    candidate, resume, _job, owner, group = _make_resume_share_data(tenant)
    _other_candidate, _other_resume, other_job, other_owner, other_group = (
        _make_resume_share_data(other_tenant)
    )
    monkeypatch.setattr(wecom_api, "build_object_store", lambda: _MemoryStore())

    base = {
        "candidate_id": candidate.id,
        "resume_id": resume.id,
        "owner_ids": [owner.id],
        "idempotency_key": "resume-share-scope-1",
    }
    wrong_group = client.post(
        "/api/wecom/resume-shares", json={**base, "group_id": other_group.id}
    )
    assert wrong_group.status_code == 404

    wrong_owner = client.post(
        "/api/wecom/resume-shares",
        json={
            **base,
            "group_id": group.id,
            "owner_ids": [other_owner.id],
            "idempotency_key": "resume-share-scope-2",
        },
    )
    assert wrong_owner.status_code == 400

    with TestingSession() as db:
        row = db.get(Resume, resume.id)
        assert row is not None
        row.applied_job_id = other_job.id
        db.commit()
    wrong_job = client.post(
        "/api/wecom/resume-shares",
        json={
            **base,
            "group_id": group.id,
            "idempotency_key": "resume-share-scope-3",
        },
    )
    assert wrong_job.status_code == 400
    assert "岗位不存在" in wrong_job.json()["detail"]


def test_job_owner_readiness_requires_all_internal_owners_bound() -> None:
    tenant, admin = _make_tenant_user()
    _as(admin)
    with TestingSession() as db:
        job = Job(
            tenant_id=tenant.id,
            title="后端工程师",
            level="intermediate",
            description="",
            skills=[],
        )
        owner = JobOwner(tenant_id=tenant.id, name="技术负责人")
        db.add_all([job, owner])
        db.flush()
        db.add(JobOwnerLink(job_id=job.id, owner_id=owner.id))
        db.commit()
        job_id = job.id
        owner_id = owner.id

    not_ready = client.get(f"/api/wecom/jobs/{job_id}/readiness")
    assert not_ready.status_code == 200
    assert not_ready.json()["ready_for_calendar"] is False
    assert not_ready.json()["missing_owner_names"] == ["技术负责人"]

    with TestingSession() as db:
        owner = db.get(JobOwner, owner_id)
        assert owner is not None
        owner.wecom_userid = "tech-owner"
        db.commit()

    ready = client.get(f"/api/wecom/jobs/{job_id}/readiness")
    assert ready.status_code == 200
    assert ready.json()["ready_for_calendar"] is True
    assert ready.json()["missing_owner_names"] == []
