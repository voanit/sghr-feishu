"""招聘工作台 MCP 只读查询的租户、组织和字段契约测试。"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.domain.models import (
    Base,
    Candidate,
    Interview,
    InterviewRound,
    Job,
    Offer,
    OrgUnit,
    Resume,
    Tenant,
    User,
)
from app.infra.crypto import encrypt
from app.infra.invite_tokens import generate_invite_token, hash_invite_token

engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
Base.metadata.create_all(bind=engine)


@contextmanager
def _session():
    connection = engine.connect()
    transaction = connection.begin()
    db = Session(bind=connection, expire_on_commit=False)
    try:
        yield db
    finally:
        db.close()
        transaction.rollback()
        connection.close()


def _context(db: Session):
    tenant = Tenant(name=f"mcp-recruitment-{uuid.uuid4().hex[:8]}")
    other_tenant = Tenant(name=f"mcp-other-{uuid.uuid4().hex[:8]}")
    db.add_all([tenant, other_tenant])
    db.flush()
    org = OrgUnit(tenant_id=tenant.id, name="研发中心", kind="department")
    hidden_org = OrgUnit(tenant_id=tenant.id, name="销售中心", kind="department")
    db.add_all([org, hidden_org])
    db.flush()
    hr = User(
        tenant_id=tenant.id,
        org_unit_id=org.id,
        email=f"hr-{uuid.uuid4().hex[:8]}@example.com",
        password_hash="unused",
        role="hr",
    )
    db.add(hr)
    visible = Candidate(
        tenant_id=tenant.id,
        org_unit_id=org.id,
        name="张三",
        display_email="zhangsan@example.com",
        display_phone="13800000000",
        job_title="后端工程师",
        city="上海",
        stage="interviewing",
        tags=["重点", "Java"],
    )
    hidden = Candidate(
        tenant_id=tenant.id,
        org_unit_id=hidden_org.id,
        name="李四",
        stage="pending_contact",
    )
    other = Candidate(tenant_id=other_tenant.id, name="王五")
    job = Job(
        tenant_id=tenant.id,
        org_unit_id=org.id,
        title="后端工程师",
        level="intermediate",
        description="",
        skills=["Python"],
    )
    hidden_job = Job(
        tenant_id=tenant.id,
        org_unit_id=hidden_org.id,
        title="销售经理",
        level="intermediate",
        description="",
        skills=[],
    )
    db.add_all([visible, hidden, other, job, hidden_job])
    db.flush()
    started_at = datetime(2026, 9, 18, 2, tzinfo=UTC).replace(tzinfo=None)
    invite_token = generate_invite_token()
    interview = Interview(
        tenant_id=tenant.id,
        job_id=job.id,
        candidate_id=visible.id,
        mode="remote",
        status="done",
        level="intermediate",
        question_count=5,
        kinds=["tech"],
        started_at=started_at,
        finished_at=started_at + timedelta(hours=1),
        summary={"recommendation": "推荐进入下一轮", "average": 88},
        invite_token_hash=hash_invite_token(invite_token),
        invite_token_encrypted=encrypt(invite_token),
        notify_email="zhangsan@example.com",
        delivery="email",
        invite_email_status="not_requested",
    )
    round_row = InterviewRound(
        tenant_id=tenant.id,
        candidate_id=visible.id,
        job_id=job.id,
        interview_id=interview.id,
        stage="initial",
        status="scheduled",
        scheduled_at=started_at,
        scheduled_end_at=started_at + timedelta(hours=1),
        calendar_status="queued",
    )
    resume = Resume(
        tenant_id=tenant.id,
        candidate_id=visible.id,
        file_name="张三-后端工程师.pdf",
        file_size=10,
        file_mime="application/pdf",
        storage_key="resumes/test.pdf",
        source="upload",
        parse_status="done",
        parsed_data={"skills": ["Python", "SQL"]},
        applied_job_id=job.id,
    )
    db.add_all([interview, round_row, resume])
    offer = Offer(
        tenant_id=tenant.id,
        candidate_id=visible.id,
        job_id=job.id,
        salary="30K",
        recipient_email="zhangsan@example.com",
        subject_snapshot="录用通知",
        text_snapshot="请查收 Offer",
        html_snapshot="<p>请查收 Offer</p>",
        delivery_status="ready",
    )
    db.add(offer)
    db.commit()
    return type(
        "Context",
        (),
        {
            "tenant": tenant,
            "hr": hr,
            "visible": visible,
            "job": job,
            "round": round_row,
            "interview": interview,
            "offer": offer,
        },
    )


def test_recruitment_queries_return_scoped_overview_candidates_and_positions() -> None:
    from app.services.recruitment_mcp import (
        get_candidate_detail,
        get_recruitment_overview,
        list_candidates,
        list_positions,
    )

    with _session() as db:
        context = _context(db)
        overview = get_recruitment_overview(db, context.hr)
        assert overview["candidate_total"] == 1
        assert overview["job_total"] == 1
        assert overview["ai_interview_total"] == 1
        assert overview["pending_schedule_total"] == 1
        assert overview["funnel"]["interviewing"] == 1

        candidates = list_candidates(db, context.hr, keyword="张三", limit=10, offset=0)
        assert candidates["total"] == 1
        assert candidates["items"][0]["display_email"] == "zhangsan@example.com"
        assert candidates["items"][0]["last_interview_status"] == "done"
        assert list_candidates(db, context.hr, interview_status="in_progress")["total"] == 0

        detail = get_candidate_detail(db, context.hr, context.visible.id)
        assert detail["display_phone"] == "13800000000"
        assert detail["tags"] == ["重点", "Java"]
        assert detail["resumes"][0]["file_name"] == "张三-后端工程师.pdf"
        assert detail["interview_history"][0]["status"] == "done"

        positions = list_positions(db, context.hr, status="open", limit=10, offset=0)
        assert positions["total"] == 1
        assert positions["items"][0]["title"] == "后端工程师"


def test_recruitment_queries_validate_paging_and_visibility() -> None:
    from app.services.recruitment_mcp import get_candidate_detail, list_candidates

    with _session() as db:
        context = _context(db)
        with pytest.raises(HTTPException) as exc:
            list_candidates(db, context.hr, limit=0)
        assert exc.value.status_code == 422
        with pytest.raises(HTTPException) as exc:
            get_candidate_detail(db, context.hr, "missing")
        assert exc.value.status_code == 404


def test_schedule_interview_round_reschedules_cancelled_round_without_notifications() -> None:
    from app.services.recruitment_mcp import schedule_interview_round

    with _session() as db:
        context = _context(db)
        context.round.status = "cancelled"
        db.commit()
        result = schedule_interview_round(
            db,
            context.hr,
            candidate_id=context.visible.id,
            job_id=context.job.id,
            stage="initial",
            scheduled_at=datetime(2026, 9, 21, 19, tzinfo=UTC),
            scheduled_end_at=datetime(2026, 9, 21, 20, tzinfo=UTC),
        )

        assert result["action"] == "rescheduled"
        assert result["round_id"] == context.round.id
        assert result["calendar_status"] == "not_requested"
        assert result["candidate_email_status"] == "not_requested"
        assert result["group_notify_status"] == "not_requested"
        db.refresh(context.round)
        assert context.round.status == "pending"
        assert context.round.scheduled_at == datetime(2026, 9, 21, 19)
        assert context.round.scheduled_end_at == datetime(2026, 9, 21, 20)


def test_schedule_interview_round_reuses_pending_round_and_rejects_naive_time() -> None:
    from app.services.recruitment_mcp import schedule_interview_round

    with _session() as db:
        context = _context(db)
        result = schedule_interview_round(
            db,
            context.hr,
            candidate_id=context.visible.id,
            job_id=context.job.id,
            stage="initial",
            scheduled_at=datetime(2026, 9, 21, 19, tzinfo=UTC),
            scheduled_end_at=datetime(2026, 9, 21, 20, tzinfo=UTC),
        )
        assert result["action"] == "rescheduled"
        assert result["round_id"] == context.round.id
        assert result["scheduled_at"] == "2026-09-21T19:00:00Z"

        with pytest.raises(HTTPException) as exc:
            schedule_interview_round(
                db,
                context.hr,
                candidate_id=context.visible.id,
                job_id=context.job.id,
                stage="second",
                scheduled_at=datetime(2026, 9, 21, 19),
                scheduled_end_at=datetime(2026, 9, 21, 20),
            )
        assert exc.value.status_code == 422


def test_schedule_interview_round_treats_empty_group_id_as_unselected() -> None:
    from app.services.recruitment_mcp import schedule_interview_round

    with _session() as db:
        context = _context(db)
        result = schedule_interview_round(
            db,
            context.hr,
            candidate_id=context.visible.id,
            job_id=context.job.id,
            stage="second",
            scheduled_at=datetime(2026, 9, 21, 19, tzinfo=UTC),
            scheduled_end_at=datetime(2026, 9, 21, 20, tzinfo=UTC),
            group_id="",
        )

        round_row = db.get(InterviewRound, result["round_id"])
        assert round_row is not None
        assert round_row.group_id is None


def test_schedule_interview_round_moves_contacted_candidate_to_scheduled() -> None:
    from app.services.recruitment_mcp import schedule_interview_round

    with _session() as db:
        context = _context(db)
        context.visible.stage = "contacted"
        db.commit()

        schedule_interview_round(
            db,
            context.hr,
            candidate_id=context.visible.id,
            job_id=context.job.id,
            stage="initial",
            scheduled_at=datetime(2026, 9, 21, 19, tzinfo=UTC),
            scheduled_end_at=datetime(2026, 9, 21, 20, tzinfo=UTC),
        )

        db.refresh(context.visible)
        assert context.visible.stage == "scheduled"


def test_email_preview_requires_explicit_confirmation_and_is_idempotent(monkeypatch) -> None:
    from app.services.recruitment_mcp import (
        confirm_interview_invite,
        confirm_offer,
        preview_interview_invite,
        preview_offer,
    )

    with _session() as db:
        context = _context(db)
        preview = preview_interview_invite(db, context.hr, context.interview.id)
        assert preview["recipient_email"] == "zhangsan@example.com"
        assert preview["confirmation_required"] is True
        assert "<面试专属链接>" in preview["text"]

        offer_token = generate_invite_token()
        context.offer.response_token_hash = hash_invite_token(offer_token)
        context.offer.response_token_encrypted = encrypt(offer_token)

        def prepare_preview(_db, offer, *, smtp):
            offer.subject_snapshot = "录用通知"
            offer.text_snapshot = f"查看：http://localhost/o/{offer_token}"
            offer.html_snapshot = f"<a href='http://localhost/o/{offer_token}'>查看</a>"
            offer.delivery_status = "ready"

        monkeypatch.setattr("app.services.recruitment_mcp.prepare_offer_document", prepare_preview)
        offer_preview = preview_offer(db, context.hr, context.offer.id)
        assert "<Offer确认链接>" in offer_preview["text"]
        assert offer_token not in offer_preview["html"]

        sent = []
        monkeypatch.setattr(
            "app.workers.tasks.email.send_invite_email.delay",
            lambda *args: sent.append(args),
        )
        with pytest.raises(HTTPException) as exc:
            confirm_interview_invite(db, context.hr, context.interview.id, "发送")
        assert exc.value.status_code == 400
        result = confirm_interview_invite(db, context.hr, context.interview.id, "确认发送")
        assert result["delivery_status"] == "queued"
        assert sent
        context.interview.invite_email_status = "sent"
        db.commit()
        with pytest.raises(HTTPException) as exc:
            confirm_interview_invite(db, context.hr, context.interview.id, "确认发送")
        assert exc.value.status_code == 409

        sent_offer = []
        monkeypatch.setattr(
            "app.workers.tasks.email.send_offer_email.delay",
            lambda *args: sent_offer.append(args),
        )
        offer_result = confirm_offer(db, context.hr, context.offer.id, "确认发送")
        assert offer_result["delivery_status"] == "queued"
        assert sent_offer
