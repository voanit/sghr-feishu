"""真人面试排期的邮件、企微日程和群通知测试。"""
from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

os.environ.setdefault("MACHINE_FINGERPRINT_OVERRIDE", "test-round-notify")
os.environ.setdefault("CELERY_TASK_ALWAYS_EAGER", "true")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import settings  # noqa: E402

settings.machine_fingerprint_override = "test-round-notify"
settings.celery_task_always_eager = True

from app.domain.models import (  # noqa: E402
    Candidate,
    InterviewRound,
    Job,
    JobOwner,
    JobOwnerLink,
    SMTPAccount,
    Tenant,
    User,
    WeComIntegrationConfig,
    WeComInternalGroup,
)
from app.infra.crypto import encrypt  # noqa: E402
from app.infra.db import SessionLocal, engine  # noqa: E402
from app.infra.security import hash_password  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema():
    from app.domain.models import Base

    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def db_session():
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture
def context(db_session, client):
    tenant = Tenant(name=f"round-{uuid.uuid4().hex[:8]}")
    db_session.add(tenant)
    db_session.flush()
    admin = User(
        tenant_id=tenant.id,
        email=f"hr-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("test1234"),
        role="admin",
    )
    candidate = Candidate(
        tenant_id=tenant.id,
        name="候选人乙",
        display_email="round-candidate@example.com",
    )
    job = Job(
        tenant_id=tenant.id,
        title="产品经理",
        level="intermediate",
        description="",
        skills=[],
    )
    owner = JobOwner(
        tenant_id=tenant.id,
        name="业务负责人",
        title="教研总监",
        email="owner@example.com",
        wecom_userid="owner-a",
    )
    group = WeComInternalGroup(
        tenant_id=tenant.id,
        name="面试群",
        provider="webhook",
        webhook_url_encrypted=encrypt(
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=round-test"
        ),
        is_enabled=True,
    )
    wecom = WeComIntegrationConfig(
        tenant_id=tenant.id,
        corp_id="corp-test",
        agent_id="100001",
        secret_encrypted=encrypt("secret-test"),
        is_enabled=True,
    )
    db_session.add_all([admin, candidate, job, owner, group, wecom])
    db_session.flush()
    smtp = SMTPAccount(
        tenant_id=tenant.id,
        host="smtp.example.com",
        port=587,
        use_tls=True,
        username="noreply@example.com",
        password_encrypted=encrypt("secret"),
        from_email="noreply@example.com",
        from_name="测试招聘组",
        is_enabled=True,
        created_by=admin.id,
    )
    db_session.add(smtp)
    db_session.add(JobOwnerLink(job_id=job.id, owner_id=owner.id))
    db_session.commit()
    login = client.post(
        "/api/auth/login",
        json={"email": admin.email, "password": "test1234"},
    )
    assert login.status_code == 200
    yield candidate, job, group, login.json()["access_token"]

    db_session.query(InterviewRound).filter(InterviewRound.tenant_id == tenant.id).delete()
    db_session.query(JobOwnerLink).filter(JobOwnerLink.job_id == job.id).delete()
    db_session.query(JobOwner).filter(JobOwner.tenant_id == tenant.id).delete()
    db_session.query(WeComInternalGroup).filter(WeComInternalGroup.tenant_id == tenant.id).delete()
    db_session.query(WeComIntegrationConfig).filter(WeComIntegrationConfig.tenant_id == tenant.id).delete()
    db_session.query(SMTPAccount).filter(SMTPAccount.tenant_id == tenant.id).delete()
    db_session.query(Job).filter(Job.tenant_id == tenant.id).delete()
    db_session.query(Candidate).filter(Candidate.tenant_id == tenant.id).delete()
    db_session.query(User).filter(User.tenant_id == tenant.id).delete()
    db_session.delete(tenant)
    db_session.commit()


def _payload(group_id: str) -> dict:
    start = datetime.now(UTC) + timedelta(days=1)
    return {
        "stage": "initial",
        "round_no": 1,
        "scheduled_at": start.isoformat(),
        "scheduled_end_at": (start + timedelta(hours=1)).isoformat(),
        "location": "第一会议室",
        "meeting_url": "https://meeting.example.com/room",
        "meeting_no": "ROOM-2026",
        "notify_email": "round-candidate@example.com",
        "group_id": group_id,
        "notify_candidate_email": True,
        "notify_group": True,
    }


def test_round_schedule_prepares_candidate_email_for_confirmation(
    client, context, monkeypatch, db_session
):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    calls: list[str] = []
    sent: list[dict] = []
    contact = client.put(
        "/api/users/me/contact",
        headers={"Authorization": f"Bearer {token}"},
        json={"contact_name": "赵老师", "contact_phone": "13800138002"},
    )
    assert contact.status_code == 200, contact.text
    monkeypatch.setattr(
        task,
        "create_schedule",
        lambda *_a, **_k: pytest.fail("不应创建企微日程"),
        raising=False,
    )
    monkeypatch.setattr(
        task,
        "update_schedule",
        lambda *_a, **_k: pytest.fail("不应更新企微日程"),
        raising=False,
    )
    monkeypatch.setattr(task, "send_webhook_markdown", lambda *_a, **_k: calls.append("group") or (True, "ok"))
    monkeypatch.setattr(
        task,
        "send_email",
        lambda *_a, **kwargs: (calls.append("email"), sent.append(kwargs)),
    )

    response = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=_payload(group.id),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "scheduled"
    assert body["calendar_status"] == "not_requested"
    assert body["group_notify_status"] == "not_requested"
    assert body["candidate_email_status"] == "draft"
    assert calls == []
    assert sent == []
    assert body["calendar_attendee_emails"] == [
        client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        ).json()["email"],
        "owner@example.com",
    ]

    preview = client.get(
        f"/api/rounds/{body['id']}/candidate-email",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["recipient_email"] == "round-candidate@example.com"
    assert "面试官岗位：教研总监" in preview.json()["text"]
    assert "会议号：ROOM-2026" in preview.json()["text"]
    assert "预计时长：60分钟" in preview.json()["text"]
    assert "联系人：赵老师" in preview.json()["text"]

    confirmed = client.post(
        f"/api/rounds/{body['id']}/candidate-email/send",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "confirmation": "确认发送",
            "recipient_email": "round-candidate@example.com",
            "subject": "修改后的初试邀请",
            "text": "HR确认后的正文",
            "html": "<p>HR确认后的正文</p>",
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["candidate_email_status"] == "success"
    assert calls == ["email"]
    assert sent[0]["subject"] == "修改后的初试邀请"
    assert sent[0]["text"] == "HR确认后的正文"
    db_session.expire_all()
    row = db_session.get(InterviewRound, body["id"])
    assert row is not None
    assert row.wecom_schedule_id_encrypted is None
    assert db_session.get(Candidate, candidate.id).stage == "scheduled"


def test_round_attendees_allow_manual_email_and_ignore_blank_interviewer_title(
    client, context, monkeypatch, db_session
):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    monkeypatch.setattr(task, "send_webhook_markdown", lambda *_a, **_k: (True, "ok"))
    payload = _payload(group.id)
    payload["calendar_attendee_emails"] = [
        "owner@example.com",
        "EXTRA@example.com",
        "extra@example.com",
    ]
    created = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert created.status_code == 201, created.text
    assert created.json()["calendar_attendee_emails"] == [
        "owner@example.com",
        "extra@example.com",
    ]

    owner = db_session.query(JobOwner).filter(JobOwner.tenant_id == job.tenant_id).first()
    assert owner is not None
    owner.title = None
    db_session.commit()
    payload["stage"] = "second"
    created_without_title = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert created_without_title.status_code == 201, created_without_title.text
    preview = client.get(
        f"/api/rounds/{created_without_title.json()['id']}/candidate-email",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert preview.status_code == 200, preview.text
    assert "面试官岗位" not in preview.json()["text"]


@pytest.mark.parametrize(
    ("round_status", "candidate_stage"),
    [
        ("in_progress", "interviewing"),
        ("passed", "passed"),
        ("failed", "rejected"),
        ("no_show", "rejected"),
    ],
)
def test_round_result_updates_candidate_stage(
    client,
    context,
    monkeypatch,
    db_session,
    round_status,
    candidate_stage,
):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    monkeypatch.setattr(task, "send_webhook_markdown", lambda *_a, **_k: (True, "ok"))
    monkeypatch.setattr(task, "send_email", lambda *_a, **_k: None)
    created = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=_payload(group.id),
    )
    assert created.status_code == 201

    updated = client.put(
        f"/api/rounds/{created.json()['id']}",
        headers={"Authorization": f"Bearer {token}"},
        json={"status": round_status},
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == round_status
    db_session.expire_all()
    assert db_session.get(Candidate, candidate.id).stage == candidate_stage


def test_round_reschedule_does_not_update_legacy_calendar(client, context, monkeypatch):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    monkeypatch.setattr(
        task,
        "create_schedule",
        lambda *_a, **_k: pytest.fail("不应创建企微日程"),
        raising=False,
    )
    group_calls: list[str] = []
    monkeypatch.setattr(
        task,
        "send_webhook_markdown",
        lambda *_a, **_k: group_calls.append("group") or (True, "ok"),
    )
    monkeypatch.setattr(task, "send_email", lambda *_a, **_k: None)
    created = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=_payload(group.id),
    )
    assert created.status_code == 201
    monkeypatch.setattr(
        task,
        "update_schedule",
        lambda *_a, **_k: pytest.fail("不应更新企微日程"),
        raising=False,
    )
    payload = _payload(group.id)
    payload.pop("stage")
    payload.pop("round_no")
    response = client.post(
        f"/api/rounds/{created.json()['id']}/reschedule",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert response.status_code == 200, response.text
    assert response.json()["calendar_status"] == "not_requested"
    assert response.json()["group_notify_status"] == "not_requested"
    assert group_calls == []


def test_cancel_deletes_only_legacy_app_calendar(
    client, context, monkeypatch, db_session
):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    monkeypatch.setattr(task, "send_webhook_markdown", lambda *_a, **_k: (True, "ok"))
    monkeypatch.setattr(task, "send_email", lambda *_a, **_k: None)
    created = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=_payload(group.id),
    )
    assert created.status_code == 201
    deleted: list[str] = []
    monkeypatch.setattr(task, "delete_schedule", lambda *_a, **_k: deleted.append("legacy"))
    row = db_session.get(InterviewRound, created.json()["id"])
    assert row is not None
    row.calendar_source = "legacy_app"
    row.calendar_status = "success"
    row.wecom_schedule_id_encrypted = encrypt("legacy-schedule")
    db_session.commit()
    cancelled = client.post(
        f"/api/rounds/{created.json()['id']}/cancel",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["calendar_status"] == "cancelled"
    assert deleted == ["legacy"]


def test_cancel_workbuddy_calendar_requires_manual_wecom_action(
    client, context, monkeypatch, db_session
):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    monkeypatch.setattr(task, "send_webhook_markdown", lambda *_a, **_k: (True, "ok"))
    monkeypatch.setattr(task, "send_email", lambda *_a, **_k: None)
    created = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=_payload(group.id),
    )
    assert created.status_code == 201
    row = db_session.get(InterviewRound, created.json()["id"])
    assert row is not None
    row.calendar_source = "workbuddy"
    row.calendar_status = "success"
    row.wecom_schedule_id_encrypted = encrypt("workbuddy-schedule")
    db_session.commit()
    monkeypatch.setattr(
        task,
        "delete_schedule",
        lambda *_a, **_k: pytest.fail("WorkBuddy 日程不应使用旧应用删除"),
    )

    cancelled = client.post(
        f"/api/rounds/{created.json()['id']}/cancel",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["calendar_status"] == "success"
    assert cancelled.json()["calendar_error"] == "该日程由 WorkBuddy 创建，请在企业微信中取消"


def test_cancelled_round_can_be_scheduled_again(client, context, monkeypatch, db_session):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    monkeypatch.setattr(task, "send_webhook_markdown", lambda *_a, **_k: (True, "ok"))
    monkeypatch.setattr(task, "send_email", lambda *_a, **_k: None)
    created = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=_payload(group.id),
    )
    assert created.status_code == 201
    cancelled = client.post(
        f"/api/rounds/{created.json()['id']}/cancel",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    scheduled_again = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=_payload(group.id),
    )

    assert scheduled_again.status_code == 201, scheduled_again.text
    assert scheduled_again.json()["id"] == created.json()["id"]
    assert scheduled_again.json()["status"] == "scheduled"
    db_session.expire_all()
    assert db_session.get(InterviewRound, created.json()["id"]).status == "scheduled"


def test_retry_requires_failed_notification(client, context, monkeypatch):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    monkeypatch.setattr(task, "send_webhook_markdown", lambda *_a, **_k: (True, "ok"))
    monkeypatch.setattr(task, "send_email", lambda *_a, **_k: None)
    payload = _payload(group.id)
    payload["notify_candidate_email"] = False
    payload["notify_group"] = False
    created = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert created.status_code == 201
    assert created.json()["status"] == "pending"

    retried = client.post(
        f"/api/rounds/{created.json()['id']}/notify",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert retried.status_code == 409
    assert retried.json()["detail"] == "没有失败的通知可重试"


def test_failed_candidate_email_keeps_edited_snapshot_for_reconfirmation(
    client, context, monkeypatch, db_session
):
    candidate, job, group, token = context
    from app.workers.tasks import round_notification as task

    attempts = 0

    def fail_once(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise task.SMTPSendError("模拟发送失败")

    monkeypatch.setattr(task, "send_email", fail_once)
    payload = _payload(group.id)
    payload["notify_group"] = False
    created = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert created.status_code == 201
    round_id = created.json()["id"]
    edited = {
        "confirmation": "确认发送",
        "recipient_email": "round-candidate@example.com",
        "subject": "保留的编辑主题",
        "text": "保留的编辑正文",
        "html": "<p>保留的编辑正文</p>",
    }
    failed = client.post(
        f"/api/rounds/{round_id}/candidate-email/send",
        headers={"Authorization": f"Bearer {token}"},
        json=edited,
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["candidate_email_status"] == "failed"

    preview = client.get(
        f"/api/rounds/{round_id}/candidate-email",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["subject"] == edited["subject"]
    assert preview.json()["text"] == edited["text"]

    retried = client.post(
        f"/api/rounds/{round_id}/candidate-email/send",
        headers={"Authorization": f"Bearer {token}"},
        json=edited,
    )

    assert retried.status_code == 200, retried.text
    assert retried.json()["candidate_email_status"] == "success"
    assert attempts == 2
    db_session.expire_all()
    round_row = db_session.get(InterviewRound, round_id)
    assert round_row is not None
    assert round_row.candidate_email_subject == edited["subject"]
    assert round_row.candidate_email_text == edited["text"]
