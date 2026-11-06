"""Offer 邮件、专属附件和候选人响应闭环测试。

测试运行在调用方提供的独立数据库，SMTP 始终 monkeypatch，不发送真实邮件。
"""
from __future__ import annotations

import os
import uuid

os.environ.setdefault("MACHINE_FINGERPRINT_OVERRIDE", "test-offer-delivery")
os.environ.setdefault("CELERY_TASK_ALWAYS_EAGER", "true")
os.environ.setdefault("STORAGE_ROOT", "/tmp/shiguang-hr-offer-tests")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import settings  # noqa: E402

settings.machine_fingerprint_override = "test-offer-delivery"
settings.celery_task_always_eager = True
settings.storage_root = "/tmp/shiguang-hr-offer-tests"

from app.domain.models import (  # noqa: E402
    Candidate,
    EmailTemplate,
    Job,
    Offer,
    SMTPAccount,
    Tenant,
    User,
)
from app.infra.crypto import decrypt, encrypt  # noqa: E402
from app.infra.db import SessionLocal, engine  # noqa: E402
from app.infra.security import hash_password  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _create_schema():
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
    tenant = Tenant(name=f"Offer测试-{uuid.uuid4().hex[:8]}")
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
        name="候选人甲",
        display_email="candidate@example.com",
    )
    job = Job(
        tenant_id=tenant.id,
        title="Python工程师",
        level="intermediate",
        description="",
        skills=["Python"],
    )
    db_session.add_all([admin, candidate, job])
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
    db_session.commit()
    login = client.post(
        "/api/auth/login",
        json={"email": admin.email, "password": "test1234"},
    )
    assert login.status_code == 200
    yield tenant, admin, candidate, job, login.json()["access_token"]

    db_session.query(Offer).filter(Offer.tenant_id == tenant.id).delete()
    db_session.query(EmailTemplate).filter(EmailTemplate.tenant_id == tenant.id).delete()
    db_session.query(SMTPAccount).filter(SMTPAccount.tenant_id == tenant.id).delete()
    db_session.query(Job).filter(Job.tenant_id == tenant.id).delete()
    db_session.query(Candidate).filter(Candidate.tenant_id == tenant.id).delete()
    db_session.query(User).filter(User.tenant_id == tenant.id).delete()
    db_session.delete(tenant)
    db_session.commit()


def _create_offer(client, token, candidate, job):
    response = client.post(
        "/api/offers",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "candidate_id": candidate.id,
            "job_id": job.id,
            "salary": "15K/月",
            "pay_date": "2026-10-08T00:00:00",
            "work_location": "北京市海淀区海龙大厦H座1426",
            "probation": "3个月",
            "recipient_email": "candidate@example.com",
            "note": "请携带身份证件办理入职。",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_offer_templates_are_selected_by_offer_type(client, context):
    _tenant, _admin, candidate, job, token = context
    for offer_type, expected, forbidden in (
        ("fresh_graduate", "招商银行储蓄卡（原件及复印件 1 张）", "试用期"),
        ("social", "上一家公司的离职证明原件", "试用期"),
        ("intern", "薪资300元/天", "上一家公司的离职证明"),
    ):
        payload = {
            "candidate_id": candidate.id,
            "job_id": job.id,
            "offer_type": offer_type,
            "pay_date": "2026-10-08T00:00:00",
            "work_location": "北京海淀区万泉商务花园602",
            "recipient_email": "candidate@example.com",
        }
        if offer_type == "intern":
            payload["salary"] = "300"
        response = client.post(
            "/api/offers", headers={"Authorization": f"Bearer {token}"}, json=payload
        )
        assert response.status_code == 201, response.text
        prepared = client.post(
            f"/api/offers/{response.json()['id']}/prepare",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert prepared.status_code == 200, prepared.text
        body = prepared.json()["text_snapshot"]
        assert prepared.json()["subject_snapshot"] == "拾光伴学-录用通知书"
        assert expected in body
        assert forbidden not in body


def test_intern_offer_requires_salary_and_rejects_attachment(client, context):
    _tenant, _admin, candidate, job, token = context
    response = client.post(
        "/api/offers",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "candidate_id": candidate.id,
            "job_id": job.id,
            "offer_type": "intern",
            "pay_date": "2026-10-08T00:00:00",
            "work_location": "北京市海淀区海龙大厦H座1426",
            "recipient_email": "candidate@example.com",
        },
    )
    assert response.status_code == 400
    assert "薪资" in response.text

    response = client.post(
        "/api/offers",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "candidate_id": candidate.id,
            "job_id": job.id,
            "offer_type": "intern",
            "salary": "300",
            "pay_date": "2026-10-08T00:00:00",
            "work_location": "北京市海淀区海龙大厦H座1426",
            "recipient_email": "candidate@example.com",
        },
    )
    assert response.status_code == 201, response.text
    attachment = client.post(
        f"/api/offers/{response.json()['id']}/attachment",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("通知书.pdf", b"attachment", "application/pdf")},
    )
    assert attachment.status_code == 400
    assert "实习生" in attachment.text


def test_offer_prepare_generates_email_snapshot_without_pdf(client, context, db_session):
    tenant, _admin, candidate, job, token = context
    offer = _create_offer(client, token, candidate, job)
    prepared = client.post(
        f"/api/offers/{offer['id']}/prepare",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["has_pdf"] is False
    assert prepared.json()["delivery_status"] == "ready"
    assert prepared.json()["subject_snapshot"]
    assert prepared.json()["text_snapshot"]
    assert prepared.json()["html_snapshot"]
    assert client.get(
        f"/api/offers/{offer['id']}/pdf",
        headers={"Authorization": f"Bearer {token}"},
    ).status_code == 404
    db_session.expire_all()
    row = db_session.get(Offer, offer["id"])
    assert row is not None
    assert row.offer_letter_storage_key is None
    assert row.offer_letter_sha256 is None
    assert decrypt(row.response_token_encrypted or "")

    db_session.add(
        EmailTemplate(
            tenant_id=tenant.id,
            kind="offer",
            subject_template="专属录用通知 - {{candidate_name}}",
            text_template="{{candidate_name}}，岗位：{{job_title}}，发件人：{{sender_name}}",
            html_template="<p>{{candidate_name}}，岗位：<b>{{job_title}}</b></p>",
        )
    )
    db_session.commit()
    custom_preview = client.post(
        f"/api/offers/{offer['id']}/prepare",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert custom_preview.status_code == 200, custom_preview.text
    assert custom_preview.json()["subject_snapshot"] == "拾光伴学-录用通知书"
    assert "发件人：测试招聘组" in custom_preview.json()["text_snapshot"]
    assert custom_preview.json()["html_snapshot"] == "<p>候选人甲，岗位：<b>Python工程师</b></p>"
    assert custom_preview.json()["has_pdf"] is False


def test_offer_send_and_candidate_accept(client, context, monkeypatch, db_session):
    _tenant, _admin, candidate, job, token = context
    contact = client.put(
        "/api/users/me/contact",
        headers={"Authorization": f"Bearer {token}"},
        json={"contact_name": "陈老师", "contact_phone": "13800138003"},
    )
    assert contact.status_code == 200, contact.text
    offer = _create_offer(client, token, candidate, job)
    attachment = client.post(
        f"/api/offers/{offer['id']}/attachment",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("候选人甲-入职材料.pdf", b"candidate-specific", "application/pdf")},
    )
    assert attachment.status_code == 200, attachment.text
    assert attachment.json()["has_attachment"] is True
    assert attachment.json()["attachment_file_name"] == "候选人甲-入职材料.pdf"
    sent: list[dict] = []
    from app.workers.tasks import email as email_task

    def fake_send(_cfg, **kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(email_task, "send_email", fake_send)
    prepared = client.post(
        f"/api/offers/{offer['id']}/prepare",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert prepared.status_code == 200, prepared.text
    response = client.post(
        f"/api/offers/{offer['id']}/send",
        headers={"Authorization": f"Bearer {token}"},
        json={"confirmation": "确认发送"},
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "sent"
    assert response.json()["delivery_status"] == "sent"
    assert len(sent) == 1
    assert sent[0]["to"] == "candidate@example.com"
    assert sent[0]["attachments"] == [
        (
            "候选人甲-入职材料.pdf",
            b"candidate-specific",
            "application/pdf",
        )
    ]
    assert sent[0]["subject"] == prepared.json()["subject_snapshot"]
    assert sent[0]["text"] == prepared.json()["text_snapshot"]
    assert sent[0]["html"] == prepared.json()["html_snapshot"]
    assert "候选人甲老师，您好：" in sent[0]["text"]
    assert "入职安排：2026年10月8日9：00" in sent[0]["text"]
    assert "请邮件回复确认" in sent[0]["text"]

    db_session.expire_all()
    row = db_session.get(Offer, offer["id"])
    assert row is not None
    response_token = decrypt(row.response_token_encrypted or "")
    assert response_token
    public = client.get(f"/api/o/{response_token}")
    assert public.status_code == 200
    assert public.json()["job_title"] == "Python工程师"

    accepted = client.post(
        f"/api/o/{response_token}/decision",
        json={"decision": "accepted", "note": "确认接受"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "accepted"
    db_session.expire_all()
    assert db_session.get(Candidate, candidate.id).stage == "offer_pending"
    row = db_session.get(Offer, offer["id"])
    assert row is not None and row.response_note == "确认接受"

    conflict = client.post(
        f"/api/o/{response_token}/decision",
        json={"decision": "rejected"},
    )
    assert conflict.status_code == 409


def test_offer_send_failure_does_not_mark_sent(client, context, monkeypatch, db_session):
    _tenant, _admin, candidate, job, token = context
    offer = _create_offer(client, token, candidate, job)
    from app.integrations.email.smtp_sender import SMTPSendError
    from app.workers.tasks import email as email_task

    monkeypatch.setattr(
        email_task,
        "send_email",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(SMTPSendError("模拟拒收")),
    )
    prepared = client.post(
        f"/api/offers/{offer['id']}/prepare",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert prepared.status_code == 200, prepared.text
    response = client.post(
        f"/api/offers/{offer['id']}/send",
        headers={"Authorization": f"Bearer {token}"},
        json={"confirmation": "确认发送"},
    )
    assert response.status_code == 202
    assert response.json()["status"] == "draft"
    assert response.json()["delivery_status"] == "failed"
    assert "模拟拒收" in (response.json()["delivery_error"] or "")
    db_session.expire_all()
    row = db_session.get(Offer, offer["id"])
    assert row is not None
    assert row.sent_at is None
