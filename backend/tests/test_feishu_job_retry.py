"""历史混合归岗恢复批处理只读定位来源，实际写入交给受锁入库服务。"""
import json
from types import SimpleNamespace

import pytest


class Lock:
    def __init__(self):
        self.held = False

    def acquire(self, **_kwargs):
        if self.held:
            return False
        self.held = True
        return True

    def reacquire(self):
        return self.held

    def release(self):
        self.held = False


class Redis:
    def __init__(self):
        self.values = {}
        self.locks = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value
        return True

    def lock(self, key, **_kwargs):
        return self.locks.setdefault(key, Lock())


class Client:
    def __init__(self):
        self.sources = [
            {"record_id": "rec_source_a", "fields": {
                "归岗依据": [{"type": "text", "text": "岗位分析暂不可用，保留原件等待确认归岗"}],
                "关联应聘": ["rec_app_a"], "邮箱连接": ["rec_mail_a"],
            }},
            {"record_id": "rec_source_b", "fields": {
                "归岗依据": "岗位分析暂不可用，保留原件等待确认归岗",
                "关联应聘": ["rec_app_a"], "邮箱连接": ["rec_mail_a"],
            }},
            {"record_id": "rec_source_c", "fields": {
                "归岗依据": "岗位分析暂不可用，保留原件等待确认归岗",
                "关联应聘": ["rec_app_b"], "邮箱连接": ["rec_mail_b"],
            }},
        ]
        self.mailboxes = {
            "rec_mail_a": {"飞书所有人": [{"id": "ou_owner_a"}]},
            "rec_mail_b": {"飞书所有人": []},
        }

    def search_records(self, _table, _filter, **_kwargs):
        return self.sources

    def get_record(self, _table, record_id):
        return {"record_id": record_id, "fields": self.mailboxes[record_id]}


class Intake:
    def __init__(self, owner, calls):
        self.owner = owner
        self.calls = calls

    def retry_job_analysis(self, source_id):
        self.calls.append((self.owner, source_id))
        return {"status": "updated", "source_count": 2}


def runtime(client=None, redis=None):
    return SimpleNamespace(client=client or Client(), redis=redis or Redis(), prefix="shiguang-hr:feishu:test")


def test_batch_groups_shared_application_and_reports_unowned_without_ids():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    calls = []
    test_runtime = runtime()

    summary = retry_job_analysis_batch(
        test_runtime,
        tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications", "邮箱连接": "tbl_mailboxes"},
        limit=100,
        intake_factory=lambda owner: Intake(owner, calls),
    )

    assert calls == [("ou_owner_a", "rec_source_a")]
    assert summary == {
        "scanned_sources": 3,
        "candidate_applications": 2,
        "attempted_applications": 1,
        "result_counts": {"updated": 1, "unowned_mailbox": 1},
        "review_reason_counts": {},
        "updated_sources": 2,
        "phase": "scan",
        "cycle_complete": True,
        "pending_retry_applications": 0,
    }
    assert "rec_" not in str(summary) and "ou_" not in str(summary)


def test_hybrid_strategy_uses_new_batch_state_key_and_preserves_old_state():
    from app.workers.feishu_job_retry import _default_state_key

    tables = {"投递来源": "tbl_sources", "应聘记录": "tbl_applications", "邮箱连接": "tbl_mailboxes"}
    old_key = "shiguang-hr:feishu:test:job-retry:legacy-generation:batch-state"
    shared_redis = Redis()
    shared_redis.set(old_key, json.dumps({"version": 1, "phase": "retry"}))

    new_key = _default_state_key(runtime(redis=shared_redis), tables)

    assert ":job-retry:hybrid-v2:" in new_key
    assert new_key != old_key
    assert shared_redis.get(old_key) == json.dumps({"version": 1, "phase": "retry"})


def test_batch_limit_counts_unique_applications():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    client = Client()
    client.mailboxes["rec_mail_b"]["飞书所有人"] = [{"id": "ou_owner_b"}]
    calls = []

    summary = retry_job_analysis_batch(
        runtime(client),
        tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications", "邮箱连接": "tbl_mailboxes"},
        limit=1,
        intake_factory=lambda owner: Intake(owner, calls),
    )

    assert calls == [("ou_owner_a", "rec_source_a")]
    assert summary["attempted_applications"] == 1
    assert summary["candidate_applications"] == 2


def test_batch_isolates_one_application_failure_and_counts_incomplete_source():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    client = Client()
    client.sources.append({"record_id": "rec_incomplete", "fields": {
        "归岗依据": "岗位分析暂不可用，保留原件等待确认归岗",
        "关联应聘": [], "邮箱连接": ["rec_mail_a"],
    }})
    client.mailboxes["rec_mail_b"]["飞书所有人"] = [{"id": "ou_owner_b"}]
    calls = []

    class FailingIntake(Intake):
        def retry_job_analysis(self, source_id):
            self.calls.append((self.owner, source_id))
            if self.owner == "ou_owner_a":
                raise RuntimeError("temporary")
            return {"status": "updated", "source_count": 1}

    summary = retry_job_analysis_batch(
        runtime(client),
        tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications", "邮箱连接": "tbl_mailboxes"},
        limit=100,
        intake_factory=lambda owner: FailingIntake(owner, calls),
    )

    assert calls == [("ou_owner_a", "rec_source_a"), ("ou_owner_b", "rec_source_c")]
    assert summary["result_counts"] == {"incomplete_relation": 1, "retry_error": 1, "updated": 1}
    assert summary["updated_sources"] == 1


@pytest.mark.parametrize("limit", [0, -1, 101, True])
def test_batch_limit_must_be_bounded_positive_integer(limit):
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    with pytest.raises(ValueError, match="1 至 100"):
        retry_job_analysis_batch(runtime(), tables={
            "投递来源": "tbl_sources", "应聘记录": "tbl_applications", "邮箱连接": "tbl_mailboxes",
        }, limit=limit, intake_factory=lambda owner: Intake(owner, []))


def test_batch_cursor_advances_past_reviewed_application_across_processes():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    client = Client()
    client.sources.append({"record_id": "rec_source_d", "fields": {
        "归岗依据": "岗位分析暂不可用，保留原件等待确认归岗",
        "关联应聘": ["rec_app_c"], "邮箱连接": ["rec_mail_c"],
    }})
    client.mailboxes.update({
        "rec_mail_b": {"飞书所有人": [{"id": "ou_owner_b"}]},
        "rec_mail_c": {"飞书所有人": [{"id": "ou_owner_c"}]},
    })
    shared_redis = Redis()
    calls = []

    class ReviewIntake(Intake):
        def retry_job_analysis(self, source_id):
            self.calls.append((self.owner, source_id))
            return {"status": "needs_review", "source_count": 1}

    summaries = []
    for _ in range(3):
        summaries.append(retry_job_analysis_batch(
            runtime(client, shared_redis),
            tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                    "邮箱连接": "tbl_mailboxes"},
            limit=1,
            intake_factory=lambda owner: ReviewIntake(owner, calls),
        ))

    assert calls == [
        ("ou_owner_a", "rec_source_a"),
        ("ou_owner_b", "rec_source_c"),
        ("ou_owner_c", "rec_source_d"),
    ]
    assert [summary["cycle_complete"] for summary in summaries] == [False, False, True]
    assert all("rec_" not in str(summary) and "ou_" not in str(summary) for summary in summaries)


def test_batch_reports_allowlisted_review_reasons_without_record_data():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    client = Client()
    client.sources = client.sources[:2]
    calls = []

    class ReviewIntake(Intake):
        def retry_job_analysis(self, source_id):
            self.calls.append((self.owner, source_id))
            return {
                "status": "needs_review", "reason": "job_unresolved",
                "review_reason": "analyzer_evidence_invalid", "source_count": 2,
            }

    summary = retry_job_analysis_batch(
        runtime(client),
        tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                "邮箱连接": "tbl_mailboxes"},
        limit=1,
        intake_factory=lambda owner: ReviewIntake(owner, calls),
    )

    assert summary["review_reason_counts"] == {"analyzer_evidence_invalid": 1}
    assert "rec_" not in str(summary) and "ou_" not in str(summary)


@pytest.mark.parametrize("review_reason", ["rec_private_ou_private", ["rec_private"], {"id": "ou_private"}])
def test_batch_redacts_unknown_review_reason(review_reason):
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    client = Client()
    client.sources = client.sources[:2]

    class ReviewIntake(Intake):
        def retry_job_analysis(self, _source_id):
            return {
                "status": "needs_review", "reason": "job_unresolved",
                "review_reason": review_reason, "source_count": 2,
            }

    summary = retry_job_analysis_batch(
        runtime(client),
        tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                "邮箱连接": "tbl_mailboxes"},
        limit=1,
        intake_factory=lambda owner: ReviewIntake(owner, []),
    )

    assert summary["review_reason_counts"] == {"other": 1}
    assert "rec_private" not in str(summary) and "ou_private" not in str(summary)


def test_batch_retries_errors_only_after_normal_scan_finishes():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    client = Client()
    client.mailboxes["rec_mail_b"]["飞书所有人"] = [{"id": "ou_owner_b"}]
    shared_redis = Redis()
    calls = []
    failures = 1

    class RetryIntake(Intake):
        def retry_job_analysis(self, source_id):
            nonlocal failures
            self.calls.append((self.owner, source_id))
            if self.owner == "ou_owner_a" and failures:
                failures -= 1
                raise RuntimeError("temporary rec_private ou_private")
            return {"status": "updated", "source_count": 1}

    summaries = []
    for _ in range(3):
        summaries.append(retry_job_analysis_batch(
            runtime(client, shared_redis),
            tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                    "邮箱连接": "tbl_mailboxes"},
            limit=1,
            intake_factory=lambda owner: RetryIntake(owner, calls),
        ))

    assert calls == [
        ("ou_owner_a", "rec_source_a"),
        ("ou_owner_b", "rec_source_c"),
        ("ou_owner_a", "rec_source_a"),
    ]
    assert summaries[0]["result_counts"] == {"retry_error": 1}
    assert summaries[1]["phase"] == "retry" and not summaries[1]["cycle_complete"]
    assert summaries[2]["cycle_complete"]
    assert summaries[2]["pending_retry_applications"] == 0
    assert "rec_private" not in str(summaries) and "ou_private" not in str(summaries)


def test_batch_removes_recovered_error_from_delayed_retry_queue():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    client = Client()
    client.sources = client.sources[:2]
    shared_redis = Redis()
    calls = []
    failures = 2

    class RecoveringIntake(Intake):
        def retry_job_analysis(self, source_id):
            nonlocal failures
            self.calls.append((self.owner, source_id))
            if failures:
                failures -= 1
                raise RuntimeError("temporary")
            return {"status": "updated", "source_count": 2}

    summaries = []
    for _ in range(3):
        summaries.append(retry_job_analysis_batch(
            runtime(client, shared_redis),
            tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                    "邮箱连接": "tbl_mailboxes"},
            limit=1,
            intake_factory=lambda owner: RecoveringIntake(owner, calls),
        ))

    assert len(calls) == 3
    assert not summaries[1]["cycle_complete"] and summaries[1]["pending_retry_applications"] == 1
    assert summaries[2]["phase"] == "scan" and summaries[2]["cycle_complete"]
    assert summaries[2]["pending_retry_applications"] == 0


def test_batch_reports_incomplete_when_delayed_retry_still_fails():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    client = Client()
    client.sources = client.sources[:2]
    shared_redis = Redis()
    calls = []

    class FailingIntake(Intake):
        def retry_job_analysis(self, source_id):
            self.calls.append((self.owner, source_id))
            raise RuntimeError("temporary")

    first = retry_job_analysis_batch(
        runtime(client, shared_redis),
        tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                "邮箱连接": "tbl_mailboxes"},
        limit=1,
        intake_factory=lambda owner: FailingIntake(owner, calls),
    )
    second = retry_job_analysis_batch(
        runtime(client, shared_redis),
        tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                "邮箱连接": "tbl_mailboxes"},
        limit=1,
        intake_factory=lambda owner: FailingIntake(owner, calls),
    )

    assert first["phase"] == "retry" and not first["cycle_complete"]
    assert second["phase"] == "scan" and not second["cycle_complete"]
    assert second["pending_retry_applications"] == 1
    assert len(calls) == 2


def test_batch_unknown_result_status_is_redacted():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    class InvalidIntake(Intake):
        def retry_job_analysis(self, source_id):
            self.calls.append((self.owner, source_id))
            return {"status": "rec_private_ou_private", "source_count": 99}

    calls = []
    summary = retry_job_analysis_batch(
        runtime(),
        tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                "邮箱连接": "tbl_mailboxes"},
        limit=1,
        intake_factory=lambda owner: InvalidIntake(owner, calls),
    )

    assert summary["result_counts"] == {"invalid_result": 1}
    assert summary["pending_retry_applications"] == 0
    assert "rec_private" not in str(summary) and "ou_private" not in str(summary)


def test_batch_refuses_corrupt_persistent_state_without_attempting_records():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    shared_redis = Redis()
    shared_redis.values["shiguang-hr:feishu:test:job-retry:corrupt:batch-state"] = json.dumps({"bad": True})
    calls = []

    with pytest.raises(RuntimeError, match="批处理状态格式异常"):
        retry_job_analysis_batch(
            runtime(redis=shared_redis),
            tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                    "邮箱连接": "tbl_mailboxes"},
            limit=1,
            intake_factory=lambda owner: Intake(owner, calls),
            state_key="shiguang-hr:feishu:test:job-retry:corrupt:batch-state",
        )

    assert calls == []


def test_batch_refuses_concurrent_runner_without_advancing_state():
    from app.workers.feishu_job_retry import retry_job_analysis_batch

    shared_redis = Redis()
    key = "shiguang-hr:feishu:test:job-retry:locked:batch-state"
    shared_redis.lock(f"{key}:lock").held = True
    calls = []

    with pytest.raises(RuntimeError, match="正在执行"):
        retry_job_analysis_batch(
            runtime(redis=shared_redis),
            tables={"投递来源": "tbl_sources", "应聘记录": "tbl_applications",
                    "邮箱连接": "tbl_mailboxes"},
            limit=1,
            intake_factory=lambda owner: Intake(owner, calls),
            state_key=key,
        )

    assert calls == [] and shared_redis.get(key) is None


def test_admin_open_ids_come_from_enabled_recruitment_members():
    from app.workers.feishu_job_retry import _admin_open_ids

    rows = [
        {"fields": {"企业标识": "tenant_a", "应用内用户标识": "ou_admin_b",
                    "招聘角色": "招聘管理员", "启用": True}},
        {"fields": {"企业标识": [{"type": "text", "text": "tenant_a"}],
                    "应用内用户标识": [{"type": "text", "text": "ou_admin_a"}],
                    "招聘角色": "招聘管理员", "启用": True}},
        {"fields": {"企业标识": "tenant_a", "应用内用户标识": "ou_disabled",
                    "招聘角色": "招聘管理员", "启用": False}},
        {"fields": {"企业标识": "tenant_a", "应用内用户标识": "ou_recruiter",
                    "招聘角色": "招聘专员", "启用": True}},
        {"fields": {"企业标识": "tenant_other", "应用内用户标识": "ou_other",
                    "招聘角色": "招聘管理员", "启用": True}},
    ]
    client = SimpleNamespace(search_records=lambda *args, **kwargs: rows)
    test_runtime = SimpleNamespace(client=client, members_table="tbl_members", tenant_key="tenant_a")

    assert _admin_open_ids(test_runtime) == ["ou_admin_a", "ou_admin_b"]


def test_admin_open_ids_require_at_least_one_enabled_admin():
    from app.workers.feishu_job_retry import _admin_open_ids

    client = SimpleNamespace(search_records=lambda *args, **kwargs: [])
    test_runtime = SimpleNamespace(client=client, members_table="tbl_members", tenant_key="tenant_a")

    with pytest.raises(RuntimeError, match="未找到已启用的招聘管理员"):
        _admin_open_ids(test_runtime)
