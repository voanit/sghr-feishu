"""需求台账的隔离回归验证，不连接业务数据库或发送真实邮件。"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import demands, jobs
from app.api.auth import get_current_user
from app.domain.models import (
    AuditLog,
    Base,
    Candidate,
    Job,
    JobVersion,
    Offer,
    OrgUnit,
    Tenant,
    User,
)
from app.infra.db import get_db


@pytest.fixture
def context(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        tenant = Tenant(name="需求测试租户")
        other_tenant = Tenant(name="其他租户")
        db.add_all([tenant, other_tenant])
        db.flush()
        department = OrgUnit(tenant_id=tenant.id, name="研发部")
        hidden_department = OrgUnit(tenant_id=tenant.id, name="财务部")
        foreign_department = OrgUnit(tenant_id=other_tenant.id, name="其他研发部")
        db.add_all([department, hidden_department, foreign_department])
        db.flush()
        hr = User(
            tenant_id=tenant.id, org_unit_id=department.id,
            email="demand-hr@example.test", password_hash="unused", role="hr",
        )
        job = Job(
            tenant_id=tenant.id, org_unit_id=department.id,
            title="Java开发", publish_status="published", current_version=3, demand_enabled=True,
        )
        shared_job = Job(tenant_id=tenant.id, title="共享岗位", demand_enabled=True)
        hidden_job = Job(
            tenant_id=tenant.id, org_unit_id=hidden_department.id, title="财务经理", demand_enabled=True
        )
        foreign_job = Job(tenant_id=other_tenant.id, title="其他租户岗位")
        db.add_all([hr, job, shared_job, hidden_job, foreign_job])
        db.commit()

        app = FastAPI()
        app.include_router(jobs.router, prefix="/api")
        app.include_router(demands.router, prefix="/api")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: hr
        enqueue_calls = []
        monkeypatch.setattr(jobs, "_enqueue_match_eval", lambda *args: enqueue_calls.append(args))
        with TestClient(app) as client:
            yield {
                "db": db, "client": client, "tenant": tenant, "other_tenant": other_tenant,
                "hr": hr, "department": department, "hidden_department": hidden_department,
                "foreign_department": foreign_department, "job": job, "shared_job": shared_job,
                "hidden_job": hidden_job, "foreign_job": foreign_job, "enqueue_calls": enqueue_calls,
            }
    engine.dispose()


def _candidate(context, *, org_id=None, tenant_id=None):
    candidate = Candidate(
        tenant_id=tenant_id or context["tenant"].id, org_unit_id=org_id, name="候选人"
    )
    context["db"].add(candidate)
    context["db"].flush()
    return candidate


def _offer(context, candidate, *, delivery="sent", status="sent", job=None, tenant_id=None):
    offer = Offer(
        tenant_id=tenant_id or context["tenant"].id,
        candidate_id=candidate.id, job_id=(job or context["job"]).id,
        delivery_status=delivery, status=status,
    )
    context["db"].add(offer)
    return offer


def test_successful_offers_are_distinct_and_include_responses(context):
    """接受、拒绝、过期不抹去成功发送事实；草稿、排队、发送中和失败不计数。"""
    for status in ("sent", "accepted", "rejected", "expired"):
        candidate = _candidate(context, org_id=context["department"].id)
        _offer(context, candidate, status=status)
        _offer(context, candidate, status=status)
    for delivery in ("not_requested", "ready", "queued", "sending", "failed"):
        _offer(context, _candidate(context), delivery=delivery)
    foreign = _candidate(context, tenant_id=context["other_tenant"].id)
    _offer(context, foreign)
    _offer(context, _candidate(context), tenant_id=context["other_tenant"].id)
    context["db"].commit()
    response = context["client"].get("/api/demands/", params={"q": "Java"})
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    assert row["offer_count"] == 4
    assert row["required_headcount"] is None
    assert row["org_unit_name"] == "研发部"


def test_org_tenant_filters_search_and_pagination(context):
    visible = _candidate(context, org_id=context["department"].id)
    hidden = _candidate(context, org_id=context["hidden_department"].id)
    _offer(context, visible, job=context["shared_job"])
    _offer(context, hidden, job=context["shared_job"])
    context["db"].commit()
    client = context["client"]
    data = client.get("/api/demands/").json()
    assert data["total"] == 2
    assert {row["id"] for row in data["items"]} == {context["job"].id, context["shared_job"].id}
    shared = next(row for row in data["items"] if row["id"] == context["shared_job"].id)
    assert shared["offer_count"] == 1
    assert client.get("/api/demands/", params={"q": "研发部"}).json()["total"] == 1
    assert client.get("/api/demands/", params={"q": context["job"].id}).json()["total"] == 1
    first = client.get("/api/demands/?limit=1&offset=0").json()
    second = client.get("/api/demands/?limit=1&offset=1").json()
    assert first["total"] == second["total"] == 2
    assert first["items"][0]["id"] != second["items"][0]["id"]
    assert client.get("/api/demands/org-options").json() == [
        {"id": context["department"].id, "name": "研发部"}
    ]
    context["hr"].role = "admin"
    context["db"].commit()
    assert client.get("/api/demands/").json()["total"] == 3
    shared = client.get("/api/demands/", params={"q": "共享"}).json()["items"][0]
    assert shared["offer_count"] == 2


def test_metadata_update_preserves_job_governance_and_writes_audit(context):
    job, db, client = context["job"], context["db"], context["client"]
    payload = {
        "org_unit_id": context["department"].id, "required_headcount": 5,
        "salary_range": " 20-30K ", "demand_note": " 紧急需求 ",
        "offer_count": 99, "month": "2026-11", "monthly_target": 2,
    }
    response = client.put(f"/api/demands/{job.id}", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["offer_count"] == 0
    assert response.json()["monthly_target"] == 2
    db.expire_all()
    assert job.required_headcount == 5
    assert job.salary_range == "20-30K"
    assert job.demand_note == "紧急需求"
    assert job.title == "Java开发"
    assert job.publish_status == "published"
    assert job.current_version == 3
    assert db.scalar(select(func.count()).select_from(JobVersion)) == 0
    assert not context["enqueue_calls"]
    audit = db.scalar(select(AuditLog).where(AuditLog.action == "demand_update"))
    assert audit.detail["before"]["required_headcount"] is None
    assert audit.detail["after"]["required_headcount"] == 5
    # 原 JD 编辑表单未传需求字段时，不能覆盖台账已填写的信息。
    response = client.put(f"/api/jobs/{job.id}", json={"title": job.title})
    assert response.status_code == 200, response.text
    db.expire_all()
    assert job.required_headcount == 5
    assert job.salary_range == "20-30K"


def test_create_demand_reuses_job_create_and_keeps_legacy_defaults(context):
    client, db = context["client"], context["db"]
    response = client.post("/api/jobs/", json={
        "title": "测试开发", "org_unit_id": context["department"].id,
        "required_headcount": 2, "salary_range": "15-20K", "demand_note": "补招",
    })
    assert response.status_code == 201, response.text
    job = db.get(Job, response.json()["id"])
    assert job.required_headcount == 2
    assert job.salary_range == "15-20K"
    assert job.publish_status == "draft"
    # 建岗不会自动回填需求台账，HR明确添加并保存该月目标后才展示。
    assert not job.demand_enabled
    assert client.put(f"/api/demands/{job.id}", json={"org_unit_id": context["department"].id, "month": "2026-11", "monthly_target": 2}).status_code == 200
    assert db.scalar(select(func.count()).select_from(JobVersion).where(JobVersion.job_id == job.id)) == 1
    assert context["enqueue_calls"] == [(job.id, context["hr"].id)]
    legacy = client.post("/api/jobs/", json={"title": "旧表单创建"})
    assert legacy.status_code == 201, legacy.text
    assert db.get(Job, legacy.json()["id"]).org_unit_id == context["department"].id
    shared = client.post("/api/jobs/", json={"title": "共享创建", "org_unit_id": None})
    assert shared.status_code == 201, shared.text
    assert db.get(Job, shared.json()["id"]).org_unit_id is None


def test_write_permissions_org_validation_and_invalid_headcount(context):
    client = context["client"]
    url = f"/api/demands/{context['job'].id}"
    for key in ("hidden_job", "foreign_job"):
        assert client.put(f"/api/demands/{context[key].id}", json={"month": "2026-11"}).status_code == 404
    for key in ("hidden_department", "foreign_department"):
        body = {"org_unit_id": context[key].id, "month": "2026-11"}
        assert client.put(url, json=body).status_code == 404
        assert client.post("/api/jobs/", json={"title": "不允许", **body}).status_code == 404
    for count in (-1, 1.5, True, 2147483648):
        assert client.put(url, json={"required_headcount": count, "month": "2026-11"}).status_code == 422
    context["hr"].role = "viewer"
    context["db"].commit()
    assert client.get("/api/demands/").status_code == 200
    assert client.put(url, json={"month": "2026-11"}).status_code == 403
    assert client.post("/api/jobs/", json={"title": "不允许"}).status_code == 403
