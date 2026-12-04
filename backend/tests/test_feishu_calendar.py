"""离线验证 Base 日程的身份、确认与跨系统防重，不访问真实企微或 Base。"""
from __future__ import annotations

import copy
import json

import pytest
from redis.exceptions import ConnectionError

from app.integrations.feishu import FeishuError
from app.integrations.wecom import WeComAPIConfig, WeComError
from app.services.feishu_recruitment import RecruitmentError


class MemoryLock:
    def __init__(self):
        self.held = False

    def acquire(self, **kwargs):
        if self.held:
            return False
        self.held = True
        return True

    def reacquire(self):
        return self.held

    def release(self):
        self.held = False


class MemoryRedis:
    def __init__(self):
        self.data = {}
        self.locks = {}
        self.writes = []
        self.fail_created = False

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, **kwargs):
        if self.fail_created and json.loads(value).get("status") == "created":
            raise ConnectionError("offline")
        self.writes.append((key, json.loads(value), kwargs))
        if kwargs.get("nx") and key in self.data:
            return False
        self.data[key] = value
        return True

    def lock(self, key, **kwargs):
        return self.locks.setdefault(key, MemoryLock())


class BaseClient:
    def __init__(self):
        self.interview = {"record_id": "recInterview", "fields": {
            "面试编号": "INT-1", "关联应聘": ["recApplication"],
            "面试官": [{"id": "ou_interviewer"}], "开始时间": 1793494800000,
            "结束时间": 1793498400000, "时区": "Asia/Shanghai",
            "地点或会议链接": "会议室A", "状态": "已安排", "日程状态": "未创建",
            "外部日程引用": "",
        }}
        self.application = {"record_id": "recApplication", "fields": {
            "可访问人员": [{"id": "ou_hr"}], "招聘负责人": [{"id": "ou_owner"}],
            "协作人": [],
        }}
        self.updates = []
        self.update_error = False
        self.persist = True

    def list_fields(self, table):
        fields = ({"面试编号": 1, "关联应聘": 18, "面试官": 11, "开始时间": 5,
                   "结束时间": 5, "时区": 1, "地点或会议链接": 1, "状态": 3,
                   "日程状态": 3, "外部日程引用": 1} if table == "interviews" else {
                       "可访问人员": 11, "招聘负责人": 11, "协作人": 11,
                   })
        return [{"field_name": name, "type": kind, "property": {
            "table_id": "applications", "options": [{"name": s} for s in (
                ["未创建", "待创建", "已创建", "已取消", "创建失败"] if name == "日程状态"
                else ["待安排", "已安排", "已完成", "已取消", "候选人未到"]
            )],
        }} for name, kind in fields.items()]

    def get_record(self, table, record_id):
        row = self.interview if table == "interviews" else self.application
        assert row["record_id"] == record_id
        return copy.deepcopy(row)

    def update_record(self, table, record_id, fields):
        assert table == "interviews" and record_id == "recInterview"
        self.updates.append(copy.deepcopy(fields))
        if self.persist:
            self.interview["fields"].update(fields)
        if self.update_error:
            raise FeishuError("Base 更新响应不明", outcome_unknown=True)
        return copy.deepcopy(self.interview)


class Runtime:
    def __init__(self):
        self.client = BaseClient()
        self.redis = MemoryRedis()
        self.prefix = "test:hr:app"
        self.role = "招聘专员"
        self.disabled = False

    def _member(self, open_id):
        if self.disabled:
            raise RecruitmentError("招聘身份已停用")
        return {"招聘角色": self.role}

    def _schema(self, table, required):
        fields = {f["field_name"]: f for f in self.client.list_fields(table)}
        if any(name not in fields or fields[name]["type"] != kind for name, kind in required.items()):
            raise RecruitmentError("字段契约错误")
        return fields


@pytest.fixture
def service():
    from app.services.feishu_calendar import FeishuCalendar

    runtime = Runtime()
    calls = []

    def create(config, **payload):
        # 外部写入前必须已持久保存 pending，且不能自动过期。
        assert any(data.get("status") == "pending" and "ex" not in options
                   for _, data, options in runtime.redis.writes)
        calls.append(payload)
        return "wecom_schedule_1"

    result = FeishuCalendar(runtime, tables={"面试记录": "interviews", "应聘记录": "applications"},
                           config=WeComAPIConfig("corp_test", "agent_test", "fixture_secret"),
                           member_userids={"ou_hr": "wecom_hr", "ou_interviewer": "wecom_interviewer"},
                           create_schedule_fn=create)
    result.calls = calls
    return result


def preview(service):
    result = service.prepare("ou_hr", "recInterview")
    assert result["status"] == "preview" and result["expires_in"] == 600
    return result["confirmation_id"]


def test_preview_does_not_create_or_update_and_has_server_expiry(service):
    confirmation = preview(service)
    assert confirmation and not service.calls and not service.runtime.client.updates
    assert any(options.get("ex") == 600 for _, _, options in service.runtime.redis.writes)


def test_confirm_creates_application_owned_schedule_then_reads_base(service):
    result = service.confirm("ou_hr", preview(service))
    assert result["status"] == "success" and result["schedule_id"] == "wecom_schedule_1"
    assert service.calls == [{"start_time": 1793494800, "end_time": 1793498400,
                              "attendee_userids": ["wecom_hr", "wecom_interviewer"],
                              "summary": "面试：INT-1", "description": "面试编号：INT-1\n时区：Asia/Shanghai",
                              "location": "会议室A"}]
    actual = service.runtime.client.interview["fields"]
    assert actual["日程状态"] == "已创建"
    assert json.loads(actual["外部日程引用"]) == {"provider": "wecom_app", "schedule_id": "wecom_schedule_1"}


def test_confirmation_replay_and_separate_previews_never_duplicate(service):
    first, second = preview(service), preview(service)
    assert service.confirm("ou_hr", first)["status"] == "success"
    assert service.confirm("ou_hr", first)["status"] == "success"
    assert service.confirm("ou_hr", second)["status"] == "success"
    assert len(service.calls) == len(service.runtime.client.updates) == 1


@pytest.mark.parametrize("role", ["面试官", "管理层查看"])
def test_role_cannot_create(service, role):
    service.runtime.role = role
    with pytest.raises(RecruitmentError):
        service.prepare("ou_hr", "recInterview")
    assert not service.calls


def test_application_permission_required_even_for_admin(service):
    service.runtime.role = "招聘管理员"
    service.runtime.client.application["fields"]["可访问人员"] = []
    with pytest.raises(RecruitmentError):
        service.prepare("ou_hr", "recInterview")


@pytest.mark.parametrize("field,value", [("关联应聘", []), ("关联应聘", ["a", "b"]),
                                          ("面试官", []), ("结束时间", 1793494700000),
                                          ("时区", "invented/timezone"), ("状态", "已取消"),
                                          ("日程状态", "已取消")])
def test_invalid_source_is_rejected_without_writes(service, field, value):
    service.runtime.client.interview["fields"][field] = value
    with pytest.raises(RecruitmentError):
        service.prepare("ou_hr", "recInterview")
    assert not service.calls and not service.runtime.client.updates


def test_real_get_link_fragments_are_supported_without_guessing(service):
    service.runtime.client.interview["fields"]["关联应聘"] = [
        {"type": "text", "table_id": "applications", "record_ids": ["recApplication"], "text": "APP-1"},
    ]
    assert service.confirm("ou_hr", preview(service))["status"] == "success"


def test_unmapped_interviewer_never_guesses_email_identity(service):
    service.runtime.client.interview["fields"]["面试官"] = [{"id": "ou_unknown", "email": "hr@example.com"}]
    with pytest.raises(RecruitmentError, match="企微"):
        preview(service)


def test_changed_payload_or_permissions_invalidates_confirmation(service):
    confirmation = preview(service)
    service.runtime.client.interview["fields"]["开始时间"] += 60000
    with pytest.raises(RecruitmentError, match="变化"):
        service.confirm("ou_hr", confirmation)
    assert not service.calls
    confirmation = preview(service)
    service.runtime.disabled = True
    with pytest.raises(RecruitmentError, match="停用"):
        service.confirm("ou_hr", confirmation)
    assert not service.calls


def test_confirmation_is_bound_to_actor_and_expiration(service, monkeypatch):
    confirmation = preview(service)
    with pytest.raises(RecruitmentError):
        service.confirm("ou_other", confirmation)
    monkeypatch.setattr("app.services.feishu_calendar.time.time", lambda: 9999999999)
    with pytest.raises(RecruitmentError, match="过期"):
        service.confirm("ou_hr", confirmation)
    assert not service.calls


def test_controlled_mapping_changed_after_preview_requires_new_confirmation(service):
    confirmation = preview(service)
    service.member_userids["ou_interviewer"] = "wecom_changed"
    with pytest.raises(RecruitmentError, match="变化"):
        service.confirm("ou_hr", confirmation)
    assert not service.calls


def test_confirmation_expires_while_live_records_are_read(service, monkeypatch):
    confirmation = preview(service)
    get = service.runtime.client.get_record

    def slow_read(table, record_id):
        monkeypatch.setattr("app.services.feishu_calendar.time.time", lambda: 9999999999)
        return get(table, record_id)

    service.runtime.client.get_record = slow_read
    with pytest.raises(RecruitmentError, match="过期"):
        service.confirm("ou_hr", confirmation)
    assert not service.calls


def test_changed_relation_target_is_rejected_before_reading_application(service):
    list_fields = service.runtime.client.list_fields

    def wrong_schema(table):
        definitions = list_fields(table)
        if table == "interviews":
            next(row for row in definitions if row["field_name"] == "关联应聘")["property"]["table_id"] = "other"
        return definitions

    service.runtime.client.list_fields = wrong_schema
    with pytest.raises(RecruitmentError, match="关联"):
        preview(service)
    assert not service.calls


def test_unknown_receipt_is_not_lost_when_error_record_cannot_be_saved(service):
    calls = []

    def unknown(config, **payload):
        calls.append(payload)
        raise WeComError("网络异常")

    service.create_schedule_fn = unknown
    save = service.runtime.redis.set

    def unavailable_unknown(key, value, **options):
        if json.loads(value).get("status") == "unknown":
            raise ConnectionError("offline")
        return save(key, value, **options)

    service.runtime.redis.set = unavailable_unknown
    confirmation = preview(service)
    assert service.confirm("ou_hr", confirmation)["status"] == "unknown"
    assert service.confirm("ou_hr", confirmation)["status"] == "unknown"
    assert len(calls) == 1


def test_create_network_error_is_permanent_unknown_without_auto_retry(service):
    attempts = []

    def unknown(config, **payload):
        attempts.append(payload)
        raise WeComError("网络异常")

    service.create_schedule_fn = unknown
    confirmation = preview(service)
    assert service.confirm("ou_hr", confirmation)["status"] == "unknown"
    assert service.confirm("ou_hr", confirmation)["status"] == "unknown"
    assert service.prepare("ou_hr", "recInterview")["status"] == "unknown"
    assert len(attempts) == 1 and not service.runtime.client.updates


def test_unknown_base_response_is_read_back_then_replayed_without_create(service):
    service.runtime.client.update_error = True
    confirmation = preview(service)
    assert service.confirm("ou_hr", confirmation)["status"] == "success"
    assert service.confirm("ou_hr", confirmation)["status"] == "success"
    assert len(service.calls) == len(service.runtime.client.updates) == 1


def test_base_failure_retries_only_writeback_after_new_preview(service):
    service.runtime.client.update_error = True
    service.runtime.client.persist = False
    assert service.confirm("ou_hr", preview(service))["status"] == "writeback_pending"
    service.runtime.client.persist = True
    service.runtime.client.update_error = False
    assert service.confirm("ou_hr", preview(service))["status"] == "success"
    assert len(service.calls) == 1 and len(service.runtime.client.updates) == 2


def test_changed_payload_after_failed_writeback_never_overwrites_or_recreates(service):
    service.runtime.client.update_error = True
    service.runtime.client.persist = False
    confirmation = preview(service)
    assert service.confirm("ou_hr", confirmation)["status"] == "writeback_pending"
    service.runtime.client.interview["fields"]["地点或会议链接"] = "新会议室"
    assert service.confirm("ou_hr", confirmation)["status"] == "writeback_pending"
    assert len(service.calls) == len(service.runtime.client.updates) == 1


def test_redis_failure_after_creation_never_updates_base_or_creates_again(service):
    confirmation = preview(service)
    service.runtime.redis.fail_created = True
    assert service.confirm("ou_hr", confirmation)["status"] == "unknown"
    service.runtime.redis.fail_created = False
    assert service.confirm("ou_hr", confirmation)["status"] == "unknown"
    assert len(service.calls) == 1 and not service.runtime.client.updates


def test_cancellation_during_creation_preserves_id_without_base_overwrite(service):
    create = service.create_schedule_fn

    def cancelled(config, **payload):
        result = create(config, **payload)
        service.runtime.client.interview["fields"]["状态"] = "已取消"
        return result

    service.create_schedule_fn = cancelled
    result = service.confirm("ou_hr", preview(service))
    assert result["status"] == "writeback_pending" and result["schedule_id"] == "wecom_schedule_1"
    assert not service.runtime.client.updates


def test_existing_foreign_reference_cannot_be_overwritten(service):
    service.runtime.client.interview["fields"].update({
        "日程状态": "已创建", "外部日程引用": '{"provider":"workbuddy","schedule_id":"old"}',
    })
    with pytest.raises(RecruitmentError):
        preview(service)
    assert not service.calls and not service.runtime.client.updates


def test_unknown_redis_receipt_status_never_becomes_a_new_preview(service):
    confirmation = preview(service)
    key = next(k for k in service.runtime.redis.data if ":confirmation:" in k)
    corrupt = json.loads(service.runtime.redis.data[key])
    corrupt["status"] = "invalid"
    service.runtime.redis.data[f"{service.prefix}:receipt:recInterview"] = json.dumps(corrupt)
    with pytest.raises(RecruitmentError, match="凭证"):
        service.prepare("ou_hr", "recInterview")
    with pytest.raises(RecruitmentError, match="凭证"):
        service.confirm("ou_hr", confirmation)
    assert not service.calls
