"""WorkBuddy 面试日程工作台的权限、数据范围和幂等状态机测试。"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.domain.models import (
    Base,
    Candidate,
    Interview,
    InterviewRound,
    Job,
    JobOwner,
    JobOwnerLink,
    OrgUnit,
    Tenant,
    User,
)

engine = create_engine(
    "sqlite+pysqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Base.metadata.create_all(bind=engine)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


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


def _calendar_context(db: Session) -> SimpleNamespace:
    tenant = Tenant(name=f"calendar-{uuid.uuid4().hex[:8]}")
    other_tenant = Tenant(name=f"calendar-other-{uuid.uuid4().hex[:8]}")
    db.add_all([tenant, other_tenant])
    db.flush()

    visible_org = OrgUnit(tenant_id=tenant.id, name="研发中心", kind="department")
    hidden_org = OrgUnit(tenant_id=tenant.id, name="销售中心", kind="department")
    db.add_all([visible_org, hidden_org])
    db.flush()
    hr_user = User(
        tenant_id=tenant.id,
        org_unit_id=visible_org.id,
        email=f"hr-{uuid.uuid4().hex[:8]}@example.com",
        password_hash="unused",
        role="hr",
        wecom_userid="hr-wecom",
    )
    viewer = User(
        tenant_id=tenant.id,
        org_unit_id=visible_org.id,
        email=f"viewer-{uuid.uuid4().hex[:8]}@example.com",
        password_hash="unused",
        role="viewer",
        wecom_userid="viewer-wecom",
    )
    unbound_hr = User(
        tenant_id=tenant.id,
        org_unit_id=visible_org.id,
        email=f"unbound-{uuid.uuid4().hex[:8]}@example.com",
        password_hash="unused",
        role="hr",
    )
    other_hr = User(
        tenant_id=other_tenant.id,
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        password_hash="unused",
        role="hr",
        wecom_userid="other-wecom",
    )
    db.add_all([hr_user, viewer, unbound_hr, other_hr])

    visible_candidate = Candidate(
        tenant_id=tenant.id,
        org_unit_id=visible_org.id,
        name="候选人甲",
    )
    visible_job = Job(
        tenant_id=tenant.id,
        org_unit_id=visible_org.id,
        title="后端工程师",
        level="intermediate",
        description="",
        skills=[],
    )
    hidden_candidate = Candidate(
        tenant_id=tenant.id,
        org_unit_id=hidden_org.id,
        name="候选人乙",
    )
    hidden_job = Job(
        tenant_id=tenant.id,
        org_unit_id=hidden_org.id,
        title="销售经理",
        level="intermediate",
        description="",
        skills=[],
    )
    other_candidate = Candidate(tenant_id=other_tenant.id, name="其他租户候选人")
    other_job = Job(
        tenant_id=other_tenant.id,
        title="其他岗位",
        level="intermediate",
        description="",
        skills=[],
    )
    db.add_all(
        [
            visible_candidate,
            visible_job,
            hidden_candidate,
            hidden_job,
            other_candidate,
            other_job,
        ]
    )
    db.flush()

    start = _now() + timedelta(days=1)
    visible_round = InterviewRound(
        tenant_id=tenant.id,
        candidate_id=visible_candidate.id,
        job_id=visible_job.id,
        stage="initial",
        round_no=1,
        status="scheduled",
        scheduled_at=start,
        scheduled_end_at=start + timedelta(hours=1),
        location="第一会议室",
        calendar_status="queued",
        calendar_attendee_emails=[hr_user.email, "manual@example.com"],
    )
    hidden_round = InterviewRound(
        tenant_id=tenant.id,
        candidate_id=hidden_candidate.id,
        job_id=hidden_job.id,
        stage="second",
        round_no=2,
        status="scheduled",
        scheduled_at=start + timedelta(hours=2),
        scheduled_end_at=start + timedelta(hours=3),
        calendar_status="queued",
    )
    other_round = InterviewRound(
        tenant_id=other_tenant.id,
        candidate_id=other_candidate.id,
        job_id=other_job.id,
        stage="final",
        round_no=3,
        status="scheduled",
        scheduled_at=start + timedelta(hours=4),
        scheduled_end_at=start + timedelta(hours=5),
        calendar_status="queued",
    )
    owner = JobOwner(
        tenant_id=tenant.id,
        name="研发负责人",
        email="owner@example.com",
        wecom_userid="owner-wecom",
    )
    db.add_all([visible_round, hidden_round, other_round, owner])
    db.flush()
    db.add(JobOwnerLink(job_id=visible_job.id, owner_id=owner.id))
    db.commit()
    return SimpleNamespace(
        tenant=tenant,
        hr_user=hr_user,
        viewer=viewer,
        unbound_hr=unbound_hr,
        other_hr=other_hr,
        visible_candidate=visible_candidate,
        visible_job=visible_job,
        visible_round=visible_round,
        hidden_round=hidden_round,
        other_round=other_round,
        owner=owner,
    )


def test_list_tasks_applies_tenant_and_org_scope() -> None:
    from app.services.interview_calendar import list_calendar_tasks

    with _session() as db:
        context = _calendar_context(db)
        tasks = list_calendar_tasks(db, context.hr_user)
        assert [task.round_id for task in tasks] == [context.visible_round.id]
        assert tasks[0].candidate_name == "候选人甲"
        assert tasks[0].owners[0].wecom_userid == "owner-wecom"
        assert tasks[0].attendee_emails == [
            context.hr_user.email,
            "manual@example.com",
        ]


def test_workbench_pages_complete_history_with_scoped_statistics() -> None:
    from app.services.interview_calendar import list_workbench_tasks

    with _session() as db:
        context = _calendar_context(db)
        for index in range(105):
            start = datetime(2025, 1, 1) + timedelta(days=index)
            candidate = Candidate(tenant_id=context.tenant.id,
                                  org_unit_id=context.visible_candidate.org_unit_id,
                                  name=f"历史候选人{index}")
            db.add(candidate)
            db.flush()
            db.add(InterviewRound(
                tenant_id=context.tenant.id,
                candidate_id=candidate.id,
                job_id=context.visible_job.id,
                stage="initial", round_no=index + 10,
                status="cancelled" if index == 0 else "completed",
                scheduled_at=start, scheduled_end_at=start + timedelta(hours=1),
                calendar_status="success",
            ))
        db.flush()
        page = list_workbench_tasks(db, context.hr_user, limit=20, offset=100)
        assert page.total == 106
        assert len(page.items) == 6
        assert page.items[-1].round_status == "cancelled"
        assert page.summary == {"total": 106, "pending": 1, "attention": 0,
                                "success": 104, "sending": 0, "cancelled": 1}
        pending = list_workbench_tasks(db, context.hr_user, status_filter="pending")
        assert pending.total == 1
        assert pending.summary == page.summary  # 指标统计整个时间范围，不受当前分页和状态筛选影响。
        assert pending.items[0].round_id == context.visible_round.id
        with pytest.raises(HTTPException) as denied:
            list_workbench_tasks(db, context.viewer)
        assert denied.value.status_code == 403


def test_workbench_overview_includes_recruitment_data_in_scope() -> None:
    from app.services.interview_calendar import list_workbench_tasks

    with _session() as db:
        context = _calendar_context(db)
        db.add(
            Interview(
                tenant_id=context.tenant.id,
                job_id=context.visible_job.id,
                candidate_id=context.visible_candidate.id,
                mode="remote",
                status="in_progress",
                level="intermediate",
                question_count=5,
                kinds=["tech"],
                started_at=_now(),
            )
        )
        db.commit()

        page = list_workbench_tasks(db, context.hr_user)

        assert page.overview.candidate_total == 1
        assert page.overview.job_total == 1
        assert page.overview.interview_total == 1
        assert page.overview.candidates[0].name == "候选人甲"
        assert page.overview.jobs[0].title == "后端工程师"
        assert page.overview.interviews[0].status == "in_progress"


def test_workbench_date_range_and_exact_task_respect_permissions() -> None:
    from app.services.interview_calendar import get_calendar_task, list_workbench_tasks

    with _session() as db:
        context = _calendar_context(db)
        context.visible_round.scheduled_at = datetime(2026, 9, 17, 16)
        context.visible_round.scheduled_end_at = datetime(2026, 9, 17, 17)
        db.flush()
        start = datetime(2026, 9, 18, tzinfo=timezone(timedelta(hours=8)))
        page = list_workbench_tasks(db, context.hr_user,
                                    scheduled_from=start, scheduled_before=start + timedelta(days=1))
        assert page.total == 1
        assert get_calendar_task(db, context.hr_user, context.visible_round.id).round_id == context.visible_round.id
        for row in (context.hidden_round, context.other_round):
            with pytest.raises(HTTPException):
                get_calendar_task(db, context.hr_user, row.id)
        with pytest.raises(HTTPException):
            list_workbench_tasks(db, context.hr_user, offset=-1)
        with pytest.raises(HTTPException):
            list_workbench_tasks(db, context.hr_user, status_filter="unknown")


def test_calendar_task_serializes_stored_utc_time_with_timezone() -> None:
    from app.services.interview_calendar import list_calendar_tasks

    with _session() as db:
        context = _calendar_context(db)
        task = list_calendar_tasks(db, context.hr_user)[0]
        assert task.scheduled_at.tzinfo is UTC
        assert task.scheduled_end_at.tzinfo is UTC
        assert task.model_dump(mode="json")["scheduled_at"].endswith("Z")


def test_list_tasks_filters_by_timezone_aware_schedule_range() -> None:
    from app.services.interview_calendar import list_calendar_tasks

    with _session() as db:
        context = _calendar_context(db)
        start = context.visible_round.scheduled_at.replace(tzinfo=UTC).astimezone(
            timezone(timedelta(hours=8))
        )
        tasks = list_calendar_tasks(
            db,
            context.hr_user,
            scheduled_from=start,
            scheduled_before=start + timedelta(hours=1),
        )
        assert [task.round_id for task in tasks] == [context.visible_round.id]
        assert list_calendar_tasks(
            db,
            context.hr_user,
            scheduled_from=start + timedelta(hours=1),
            scheduled_before=start + timedelta(hours=2),
        ) == []


def test_list_tasks_rejects_naive_or_reversed_schedule_range() -> None:
    from app.services.interview_calendar import list_calendar_tasks

    with _session() as db:
        context = _calendar_context(db)
        start = context.visible_round.scheduled_at
        with pytest.raises(HTTPException) as exc:
            list_calendar_tasks(db, context.hr_user, scheduled_from=start)
        assert exc.value.status_code == 422

        aware_start = start.replace(tzinfo=UTC)
        with pytest.raises(HTTPException) as exc:
            list_calendar_tasks(
                db,
                context.hr_user,
                scheduled_from=aware_start,
                scheduled_before=aware_start,
            )
        assert exc.value.status_code == 422


def test_prepare_moves_allowed_state_to_sending_once() -> None:
    from app.services.interview_calendar import prepare_calendar

    with _session() as db:
        context = _calendar_context(db)
        prepared = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        assert prepared.operation_id
        assert prepared.already_created is False
        assert context.visible_round.calendar_status == "sending"
        with pytest.raises(HTTPException) as exc:
            prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        assert exc.value.status_code == 409


def test_stale_sending_becomes_uncertain_and_cannot_retry() -> None:
    from app.services.interview_calendar import prepare_calendar

    with _session() as db:
        context = _calendar_context(db)
        context.visible_round.calendar_status = "sending"
        context.visible_round.calendar_operation_started_at = _now() - timedelta(minutes=16)
        context.hr_user.wecom_userid = None
        db.query(JobOwnerLink).filter(JobOwnerLink.job_id == context.visible_job.id).delete()
        db.commit()

        with pytest.raises(HTTPException) as exc:
            prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        assert exc.value.status_code == 409
        db.refresh(context.visible_round)
        assert context.visible_round.calendar_status == "uncertain"


def test_result_requires_matching_operation_and_success_is_idempotent() -> None:
    from app.infra.crypto import decrypt
    from app.services.interview_calendar import prepare_calendar, record_calendar_result

    with _session() as db:
        context = _calendar_context(db)
        prepared = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        with pytest.raises(HTTPException) as exc:
            record_calendar_result(
                db,
                context.hr_user,
                round_id=context.visible_round.id,
                operation_id="wrong-operation",
                result_status="success",
                schedule_id="schedule-test",
            )
        assert exc.value.status_code == 409

        result = record_calendar_result(
            db,
            context.hr_user,
            round_id=context.visible_round.id,
            operation_id=prepared.operation_id or "",
            result_status="success",
            schedule_id="schedule-test",
        )
        assert result.calendar_status == "success"
        assert result.calendar_source == "workbuddy"
        assert decrypt(context.visible_round.wecom_schedule_id_encrypted or "") == "schedule-test"

        repeated_result = record_calendar_result(
            db,
            context.hr_user,
            round_id=context.visible_round.id,
            operation_id=prepared.operation_id or "",
            result_status="success",
            schedule_id="schedule-test",
        )
        assert repeated_result.calendar_status == "success"

        with pytest.raises(HTTPException) as exc:
            record_calendar_result(
                db,
                context.hr_user,
                round_id=context.visible_round.id,
                operation_id=prepared.operation_id or "",
                result_status="success",
                schedule_id="another-schedule",
            )
        assert exc.value.status_code == 409

        context.hr_user.wecom_userid = None
        db.query(JobOwnerLink).filter(JobOwnerLink.job_id == context.visible_job.id).delete()
        db.commit()
        repeated = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        assert repeated.already_created is True
        assert repeated.operation_id == prepared.operation_id


def test_prepare_requires_permission_and_current_user_binding() -> None:
    from app.services.interview_calendar import prepare_calendar

    with _session() as db:
        context = _calendar_context(db)
        with pytest.raises(HTTPException) as exc:
            prepare_calendar(db, context.viewer, round_id=context.visible_round.id)
        assert exc.value.status_code == 403

        with pytest.raises(HTTPException) as exc:
            prepare_calendar(db, context.unbound_hr, round_id=context.visible_round.id)
        assert exc.value.status_code == 422

        db.query(JobOwnerLink).filter(JobOwnerLink.job_id == context.visible_job.id).delete()
        db.commit()
        prepared = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        assert prepared.attendee_emails == [context.hr_user.email, "manual@example.com"]


def test_prepare_uses_snapshot_when_owner_has_no_email() -> None:
    from app.services.interview_calendar import prepare_calendar

    with _session() as db:
        context = _calendar_context(db)
        context.owner.wecom_userid = None
        context.owner.email = None
        db.commit()
        prepared = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        assert prepared.attendee_emails == [context.hr_user.email, "manual@example.com"]


def test_prepare_hides_cross_tenant_and_cross_org_rounds() -> None:
    from app.services.interview_calendar import prepare_calendar

    with _session() as db:
        context = _calendar_context(db)
        for round_id in (context.hidden_round.id, context.other_round.id):
            with pytest.raises(HTTPException) as exc:
                prepare_calendar(db, context.hr_user, round_id=round_id)
            assert exc.value.status_code == 404


def test_failed_can_retry_but_uncertain_cannot() -> None:
    from app.services.interview_calendar import prepare_calendar, record_calendar_result

    with _session() as db:
        context = _calendar_context(db)
        first = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        record_calendar_result(
            db,
            context.hr_user,
            round_id=context.visible_round.id,
            operation_id=first.operation_id or "",
            result_status="failed",
            error_summary="成员忙闲查询失败",
        )
        second = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        assert second.operation_id != first.operation_id

        record_calendar_result(
            db,
            context.hr_user,
            round_id=context.visible_round.id,
            operation_id=second.operation_id or "",
            result_status="uncertain",
            error_summary="请求超时",
        )
        with pytest.raises(HTTPException) as exc:
            prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        assert exc.value.status_code == 409


def test_result_updates_only_real_unbound_job_owner() -> None:
    from app.services.interview_calendar import (
        ResolvedOwnerIdentity,
        prepare_calendar,
        record_calendar_result,
    )

    with _session() as db:
        context = _calendar_context(db)
        context.owner.wecom_userid = None
        unrelated = JobOwner(
            tenant_id=context.tenant.id,
            name="无关需求人",
            email="unrelated@example.com",
        )
        db.add(unrelated)
        db.commit()
        prepared = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)

        with pytest.raises(HTTPException) as exc:
            record_calendar_result(
                db,
                context.hr_user,
                round_id=context.visible_round.id,
                operation_id=prepared.operation_id or "",
                result_status="success",
                schedule_id="schedule-test",
                resolved_owners=(
                    ResolvedOwnerIdentity(owner_id=unrelated.id, wecom_userid="wrong-owner"),
                ),
            )
        assert exc.value.status_code == 422

        result = record_calendar_result(
            db,
            context.hr_user,
            round_id=context.visible_round.id,
            operation_id=prepared.operation_id or "",
            result_status="success",
            schedule_id="schedule-test",
            resolved_owners=(
                ResolvedOwnerIdentity(owner_id=context.owner.id, wecom_userid="resolved-owner"),
            ),
        )
        assert result.owners[0].wecom_userid == "resolved-owner"


def test_result_rejects_overwriting_binding_and_sanitizes_error_summary() -> None:
    from app.services.interview_calendar import (
        ResolvedOwnerIdentity,
        prepare_calendar,
        record_calendar_result,
    )

    with _session() as db:
        context = _calendar_context(db)
        prepared = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        with pytest.raises(HTTPException) as exc:
            record_calendar_result(
                db,
                context.hr_user,
                round_id=context.visible_round.id,
                operation_id=prepared.operation_id or "",
                result_status="success",
                schedule_id="schedule-test",
                resolved_owners=(
                    ResolvedOwnerIdentity(
                        owner_id=context.owner.id,
                        wecom_userid="different-owner",
                    ),
                ),
            )
        assert exc.value.status_code == 409

        result = record_calendar_result(
            db,
            context.hr_user,
            round_id=context.visible_round.id,
            operation_id=prepared.operation_id or "",
            result_status="failed",
            error_summary=("上游错误\n" * 200),
        )
        assert result.calendar_error is not None
        assert len(result.calendar_error) <= 500
        assert "\n" not in result.calendar_error


def test_success_requires_schedule_id() -> None:
    from app.services.interview_calendar import prepare_calendar, record_calendar_result

    with _session() as db:
        context = _calendar_context(db)
        prepared = prepare_calendar(db, context.hr_user, round_id=context.visible_round.id)
        with pytest.raises(HTTPException) as exc:
            record_calendar_result(
                db,
                context.hr_user,
                round_id=context.visible_round.id,
                operation_id=prepared.operation_id or "",
                result_status="success",
            )
        assert exc.value.status_code == 422


def test_resolved_owner_identity_rejects_blank_values() -> None:
    from app.services.interview_calendar import ResolvedOwnerIdentity

    with pytest.raises(ValidationError):
        ResolvedOwnerIdentity(owner_id="owner-id", wecom_userid="   ")
