"""不连接真实 Base，验证个人待办授权、结果读回及消息重复投递边界。"""
from __future__ import annotations

import copy
import json

import pytest
from redis.exceptions import ConnectionError, LockNotOwnedError

from app.integrations.feishu import FeishuError
from app.services.feishu_recruitment import (
    RecruitmentError,
    RecruitmentRuntime,
    _plain,
    recruitment_read_scope,
)


def test_read_request_reuses_member_and_schema_but_rechecks_next_request(runtime):
    from app.services.feishu_recruitment import recruitment_read_scope

    with recruitment_read_scope():
        assert runtime._member("ou_hr")["招聘角色"] == "招聘专员"
        runtime._schema("members", {"招聘角色": 3})
        runtime._member("ou_hr")
        assert len(runtime.client.searches) == 1

    runtime.client.member["启用"] = False
    with recruitment_read_scope(), pytest.raises(RecruitmentError, match="未启用"):
        runtime._member("ou_hr")
    assert len(runtime.client.searches) == 2


def test_member_reads_outside_read_request_remain_live(runtime):
    runtime._member("ou_hr")
    runtime.client.member["启用"] = False
    with pytest.raises(RecruitmentError, match="未启用"):
        runtime._member("ou_hr")
    assert len(runtime.client.searches) == 2


def test_schema_read_cache_lasts_60_seconds_without_extending_on_hits(runtime, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.services.feishu_recruitment.time.monotonic", lambda: clock[0])
    original, reads = runtime.client.list_fields, []

    def list_fields(table):
        reads.append(table)
        return original(table)

    monkeypatch.setattr(runtime.client, "list_fields", list_fields)
    with recruitment_read_scope():
        first = runtime._schema("members", {"招聘角色": 3})
        assert runtime._schema("members", {"启用": 7}) is first
    clock[0] = 159.9
    with recruitment_read_scope():
        assert runtime._schema("members", {"招聘角色": 3}) is first
    clock[0] = 160.0
    with recruitment_read_scope():
        assert runtime._schema("members", {"招聘角色": 3}) is not first
    assert reads == ["members", "members"]


def test_schema_cache_is_runtime_and_table_scoped_and_supports_new(runtime, monkeypatch):
    original, reads = runtime.client.list_fields, []

    def list_fields(table):
        reads.append(table)
        return original(table)

    monkeypatch.setattr(runtime.client, "list_fields", list_fields)
    second = RecruitmentRuntime.__new__(RecruitmentRuntime)
    second.client = runtime.client
    for _ in range(2):
        with recruitment_read_scope():
            runtime._schema("members", {"启用": 7})
            runtime._schema("tasks", {"状态": 3})
            second._schema("members", {"启用": 7})
    assert reads == ["members", "tasks", "members"]


def test_schema_definition_changes_are_seen_at_most_60_seconds_later(runtime, monkeypatch):
    clock, kind = [100.0], [7]
    monkeypatch.setattr("app.services.feishu_recruitment.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(runtime.client, "list_fields", lambda _table: [{"field_name": "启用", "type": kind[0]}])
    with recruitment_read_scope():
        runtime._schema("members", {"启用": 7})
    kind[0], clock[0] = 1, 159.9
    with recruitment_read_scope():
        assert runtime._schema("members", {"启用": 7})["启用"]["type"] == 7
    clock[0] = 160.0
    with recruitment_read_scope(), pytest.raises(RecruitmentError, match="字段或类型"):
        runtime._schema("members", {"启用": 7})
    with recruitment_read_scope():
        assert runtime._schema("members", {"启用": 1})["启用"]["type"] == 1


@pytest.mark.parametrize("same_request", [False, True])
def test_schema_revalidates_required_types_on_every_cache_hit(runtime, monkeypatch, same_request):
    original, reads = runtime.client.list_fields, []

    def list_fields(table):
        reads.append(table)
        return original(table)

    monkeypatch.setattr(runtime.client, "list_fields", list_fields)
    with recruitment_read_scope():
        runtime._schema("members", {"启用": 7})
        if same_request:
            with pytest.raises(RecruitmentError, match="字段或类型"):
                runtime._schema("members", {"启用": 1})
            runtime._schema("members", {"启用": 7})
    if not same_request:
        with recruitment_read_scope(), pytest.raises(RecruitmentError, match="字段或类型"):
            runtime._schema("members", {"启用": 1})
        with recruitment_read_scope():
            runtime._schema("members", {"启用": 7})
    assert reads == ["members", "members"]


@pytest.mark.parametrize("failure", ["network", "type"])
def test_schema_does_not_cache_failed_read_or_required_mismatch(runtime, monkeypatch, failure):
    reads = []

    def list_fields(table):
        reads.append(table)
        if len(reads) == 1:
            if failure == "network":
                raise FeishuError("list fields failed")
            return [{"field_name": "启用", "type": 1}]
        return [{"field_name": "启用", "type": 7}]

    monkeypatch.setattr(runtime.client, "list_fields", list_fields)
    with recruitment_read_scope():
        with pytest.raises((FeishuError, RecruitmentError)):
            runtime._schema("members", {"启用": 7})
        assert runtime._schema("members", {"启用": 7})["启用"]["type"] == 7
    assert reads == ["members", "members"]


def test_schema_writes_always_read_live_and_invalidate_read_cache(runtime, monkeypatch):
    kind, reads = [7], []

    def list_fields(table):
        reads.append(table)
        return [{"field_name": "启用", "type": kind[0]}]

    monkeypatch.setattr(runtime.client, "list_fields", list_fields)
    with recruitment_read_scope():
        runtime._schema("members", {"启用": 7})
    kind[0] = 1
    with recruitment_read_scope():
        assert runtime._schema("members", {"启用": 7})["启用"]["type"] == 7
    with pytest.raises(RecruitmentError, match="字段或类型"):
        runtime._schema("members", {"启用": 7})
    assert runtime._schema("members", {"启用": 1})["启用"]["type"] == 1
    with recruitment_read_scope():
        assert runtime._schema("members", {"启用": 1})["启用"]["type"] == 1
    assert len(reads) == 4


def test_schema_concurrent_read_scopes_share_one_cold_request(runtime, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    started, release, ready = Event(), Event(), Barrier(5)
    original, reads = runtime.client.list_fields, []

    def list_fields(table):
        reads.append(table)
        started.set()
        assert release.wait(2)
        return original(table)

    def read():
        ready.wait(timeout=2)
        with recruitment_read_scope():
            return runtime._schema("members", {"启用": 7})

    monkeypatch.setattr(runtime.client, "list_fields", list_fields)
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(read) for _ in range(4)]
        ready.wait(timeout=2)
        assert started.wait(2)
        release.set()
        results = [future.result(timeout=2) for future in futures]
    assert reads == ["members"] and all(fields is results[0] for fields in results)


def test_web_get_shares_verified_member_only_within_current_request(runtime):
    from fastapi.testclient import TestClient

    from app.services.feishu_login import FeishuLogin
    from app.services.feishu_skill_api import create_skill_app

    login = FeishuLogin(runtime, app_secret="offline-only", namespace="web",
                        redirect_uri="https://hr.example.com/api/feishu-recruitment/auth/callback")
    app = create_skill_app(runtime, login=None, web_login=login, mailbox_connections=[], tables={
        name: name for name in ["邮箱连接", "投递来源", "简历版本", "候选人", "应聘记录"]
    })

    @app.get("/api/feishu-recruitment/read-check")
    def read_check():
        return [runtime._member("ou_hr")["招聘角色"], runtime._member("ou_hr")["招聘角色"]]

    @app.post("/api/feishu-recruitment/write-check")
    def write_check():
        return [runtime._member("ou_hr")["招聘角色"], runtime._member("ou_hr")["招聘角色"]]

    with TestClient(app) as client:
        assert client.get("/api/feishu-recruitment/read-check").status_code == 200
        assert len(runtime.client.searches) == 1
        assert client.get("/api/feishu-recruitment/read-check").status_code == 200
        assert len(runtime.client.searches) == 2
        assert client.post("/api/feishu-recruitment/write-check").status_code == 200
        assert len(runtime.client.searches) == 4
    login.close()


class MemoryLock:
    def __init__(self):
        self.held = False
        self.release_error = None

    def acquire(self, **kwargs):
        if self.held:
            return False
        self.held = True
        return True

    def reacquire(self):
        if not self.held:
            raise LockNotOwnedError("lease expired")
        return True

    def release(self):
        self.held = False
        if self.release_error:
            raise self.release_error


class MemoryRedis:
    def __init__(self):
        self.data = {}
        self.locks = {}
        self.set_calls = []

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, **kwargs):
        self.set_calls.append((key, value, kwargs))
        if kwargs.get("nx") and key in self.data:
            return False
        self.data[key] = value
        return True

    def delete(self, key):
        self.data.pop(key, None)

    def lock(self, key, **kwargs):
        return self.locks.setdefault(key, MemoryLock())


class BaseClient:
    def __init__(self):
        self.member = {"企业标识": "tenant-a", "应用内用户标识": "ou_hr",
                       "招聘角色": "招聘专员", "启用": True}
        self.task = {"record_id": "recTask", "fields": {
            "任务编号": "TODO-1", "任务标题": "联系候选人", "任务类型": "约面联系", "状态": "待处理",
            "处理人": [{"id": "ou_hr"}], "任务版本": 1,
        }}
        self.updates = []
        self.replies = []
        self.searches = []
        self.unknown = False
        self.persist = True
        self.foreign = False

    def list_fields(self, table):
        types = ({"企业标识": 1, "应用内用户标识": 1, "招聘角色": 3, "启用": 7} if table == "members" else {
            "任务编号": 1, "任务标题": 1, "任务类型": 3, "状态": 3, "处理人": 11,
            "处理结果": 1, "结果说明": 1, "完成时间": 5, "任务版本": 2,
        })
        return [{"field_name": name, "type": kind, "property": {
            "options": [{"name": value} for value in ["待处理", "处理中", "已完成", "已取消"]],
        }} for name, kind in types.items()]

    def search_records(self, table, filter=None, **kwargs):
        self.searches.append((table, filter))
        if table == "members":
            return [{"record_id": "recMember", "fields": copy.deepcopy(self.member)}]
        rows = [copy.deepcopy(self.task)]
        if self.foreign:
            other = copy.deepcopy(self.task)
            other["fields"]["处理人"] = [{"id": "ou_other"}]
            other["fields"]["任务标题"] = "不应泄露的另一位HR任务"
            rows.append(other)
        return rows

    def get_record(self, table, record_id):
        return copy.deepcopy(self.task)

    def update_record(self, table, record_id, fields):
        self.updates.append(fields)
        if self.persist:
            self.task["fields"].update(fields)
        if self.unknown:
            raise FeishuError("更新飞书记录失败：网络异常", outcome_unknown=True)
        return self.task

    def reply_message(self, message_id, text, uuid=None):
        self.replies.append((message_id, text, uuid))


@pytest.fixture
def runtime():
    return RecruitmentRuntime(BaseClient(), MemoryRedis(), app_id="cli_test", tenant_key="tenant-a",
                              members_table="members", tasks_table="tasks",
                              base_url="https://example.feishu.cn/wiki/test")


def event(text="我的待办"):
    return {"header": {"app_id": "cli_test", "tenant_key": "tenant-a", "event_id": "ev1"},
            "event": {"sender": {"sender_type": "user", "tenant_key": "tenant-a",
                                 "sender_id": {"open_id": "ou_hr"}},
                      "message": {"message_id": "om1", "chat_type": "p2p", "message_type": "text",
                                  "content": json.dumps({"text": text})}}}


def test_member_disabled_cannot_read_tasks(runtime):
    runtime.client.member["启用"] = False
    runtime.handle_message(event())
    assert "未启用" in runtime.client.replies[-1][1]
    assert [name for name, _ in runtime.client.searches] == ["members"]


def test_old_role_or_same_name_never_grants_access(runtime):
    runtime.client.member["应用内用户标识"] = "ou_other"
    runtime.client.member["原系统角色"] = "admin"
    runtime.handle_message(event())
    assert "未授权" in runtime.client.replies[-1][1]
    assert not runtime.client.updates


def test_foreign_tenant_or_group_never_exposes_personal_tasks(runtime):
    payload = event()
    payload["header"]["tenant_key"] = "another-tenant"
    runtime.handle_message(payload)
    payload = event()
    payload["event"]["message"]["chat_type"] = "group"
    runtime.handle_message(payload)
    assert not runtime.client.searches
    assert not runtime.client.replies


def test_list_rechecks_assignment_after_server_filter(runtime):
    runtime.client.foreign = True
    runtime.handle_message(event())
    reply = runtime.client.replies[-1][1]
    assert "TODO-1" in reply
    assert "不应泄露" not in reply


def test_explicit_completion_updates_base_then_reads_result(runtime):
    runtime.handle_message(event("完成待办 TODO-1 已联系 微信沟通后等待候选人选时间"))
    assert runtime.client.task["fields"]["状态"] == "已完成"
    assert runtime.client.task["fields"]["任务版本"] == 2
    assert "已读回确认" in runtime.client.replies[-1][1]
    assert "后续任务与企微日程尚需接通" in runtime.client.replies[-1][1]


def test_unknown_update_reads_back_without_retry(runtime):
    runtime.client.unknown = True
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert len(runtime.client.updates) == 1
    assert "已读回确认" in runtime.client.replies[-1][1]


def test_unknown_unpersisted_update_never_claims_success_or_repeats(runtime):
    runtime.client.unknown = True
    runtime.client.persist = False
    payload = event("完成待办 TODO-1 已联系 已电话联系")
    runtime.handle_message(payload)
    runtime.handle_message(payload)
    assert len(runtime.client.updates) == 1
    assert "尚未核实" in runtime.client.replies[-1][1]
    assert runtime.client.replies[0][2] == runtime.client.replies[1][2]


def test_other_assignee_cannot_complete(runtime):
    runtime.client.task["fields"]["处理人"] = [{"id": "ou_other"}]
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert "不是这条待办" in runtime.client.replies[-1][1]
    assert not runtime.client.updates


def test_view_only_role_cannot_complete(runtime):
    runtime.client.member["招聘角色"] = "管理层查看"
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert "仅可查看" in runtime.client.replies[-1][1]
    assert not runtime.client.updates


def test_invalid_result_does_not_complete_screening(runtime):
    runtime.client.task["fields"]["任务类型"] = "简历初筛"
    runtime.handle_message(event("完成待办 TODO-1 已联系 完成"))
    assert "进入约面" in runtime.client.replies[-1][1]
    assert not runtime.client.updates


def test_duplicate_message_does_not_repeat_completion(runtime):
    payload = event("完成待办 TODO-1 已联系 已电话联系")
    runtime.handle_message(payload)
    runtime.handle_message(payload)
    assert len(runtime.client.updates) == 1
    assert runtime.client.replies[0] == runtime.client.replies[1]


def test_identity_command_shows_live_bound_admin_without_reading_tasks(runtime):
    runtime.client.member["招聘角色"] = "招聘管理员"
    runtime.handle_message(event("我的身份"))
    reply = runtime.client.replies[-1][1]
    assert "tenant-a" in reply and "cli_test" in reply and "ou_hr" in reply
    assert "招聘身份已绑定；角色：招聘管理员" in reply
    assert "请由招聘管理员核对成员绑定" not in reply
    assert [table for table, _ in runtime.client.searches] == ["members"]
    assert not runtime.client.updates


@pytest.mark.parametrize("identity_text", ["我的身份", "身份"])
def test_verified_identity_metadata_is_persisted_without_message_body(runtime, monkeypatch, identity_text):
    monkeypatch.setattr("app.services.feishu_recruitment.time.time", lambda: 1000.0)
    runtime.handle_message(event(identity_text))
    key = f"{runtime.prefix}:identity:ou_hr"
    assert json.loads(runtime.redis.data[key]) == {
        "app_id": "cli_test", "tenant_key": "tenant-a", "open_id": "ou_hr",
        "message_id": "om1", "verified_at": 1000000,
    }
    assert next(options for saved_key, _, options in runtime.redis.set_calls if saved_key == key) == {"ex": 7 * 86400}
    assert not runtime.client.updates


@pytest.mark.parametrize("failure", ["raise", "false"])
def test_identity_persistence_failure_keeps_verified_identity_reply(runtime, monkeypatch, failure):
    def save(*args, **kwargs):
        if failure == "raise":
            raise ConnectionError("sensitive redis credential must never echo")
        return False

    monkeypatch.setattr(runtime.redis, "set", save)
    runtime.handle_message(event("我的身份"))
    reply = runtime.client.replies[-1][1]
    assert "tenant-a" in reply and "cli_test" in reply and "ou_hr" in reply
    assert "管理员验证记录暂未保存" in reply
    assert "sensitive redis credential" not in reply


@pytest.mark.parametrize("change", ["group", "foreign_tenant", "foreign_app", "app_sender", "nontext", "other_request"])
def test_identity_metadata_is_not_recorded_for_other_messages(runtime, change):
    payload = event("我的身份")
    if change == "group":
        payload["event"]["message"]["chat_type"] = "group"
    elif change == "foreign_tenant":
        payload["header"]["tenant_key"] = "other-tenant"
    elif change == "foreign_app":
        payload["header"]["app_id"] = "other-app"
    elif change == "app_sender":
        payload["event"]["sender"]["sender_type"] = "app"
    elif change == "nontext":
        payload["event"]["message"]["message_type"] = "image"
    else:
        payload["event"]["message"]["content"] = '{"text":"帮助"}'
    runtime.handle_message(payload)
    assert not any(":identity:" in key for key in runtime.redis.data)


@pytest.mark.parametrize("field,value", [("启用", False), ("招聘角色", "原系统管理员")])
def test_identity_command_preserves_verified_identity_for_invalid_member(runtime, field, value):
    runtime.client.member[field] = value
    runtime.handle_message(event("身份"))
    reply = runtime.client.replies[-1][1]
    assert "tenant-a" in reply and "cli_test" in reply and "ou_hr" in reply
    assert "未启用或角色尚未授权" in reply
    assert "招聘身份已绑定" not in reply
    assert [table for table, _ in runtime.client.searches] == ["members"]


def test_identity_command_does_not_claim_binding_when_member_lookup_fails(runtime, monkeypatch):
    def search(table, *args, **kwargs):
        assert table == "members"
        raise FeishuError("查询飞书记录失败：HTTP 403", http_status=403)

    monkeypatch.setattr(runtime.client, "search_records", search)
    runtime.handle_message(event("我的身份"))
    reply = runtime.client.replies[-1][1]
    assert "tenant-a" in reply and "cli_test" in reply and "ou_hr" in reply
    assert "暂时无法核实招聘身份绑定" in reply and "HTTP 403" in reply
    assert "招聘身份已绑定" not in reply


def test_identity_command_shows_unbound_status_without_losing_identity(runtime, monkeypatch):
    def search(table, *args, **kwargs):
        assert table == "members"
        return []

    monkeypatch.setattr(runtime.client, "search_records", search)
    runtime.handle_message(event("我的身份"))
    reply = runtime.client.replies[-1][1]
    assert "tenant-a" in reply and "cli_test" in reply and "ou_hr" in reply
    assert "尚未唯一绑定" in reply
    assert "招聘身份已绑定" not in reply


def test_rich_text_has_only_the_actual_supported_source_format():
    assert _plain([{"type": "text", "text": "招聘"}]) == "招聘"
    with pytest.raises(RecruitmentError):
        _plain({"name": "猜测字段"})


def test_duplicate_task_list_rechecks_member_revocation(runtime):
    payload = event()
    runtime.handle_message(payload)
    runtime.client.member["启用"] = False
    runtime.handle_message(payload)
    assert "未启用" in runtime.client.replies[-1][1]
    assert "联系候选人" not in runtime.client.replies[-1][1]


def test_duplicate_task_list_refreshes_current_assignment(runtime):
    payload = event()
    runtime.handle_message(payload)
    runtime.client.task["fields"]["处理人"] = [{"id": "ou_other"}]
    runtime.handle_message(payload)
    assert "没有待处理" in runtime.client.replies[-1][1]
    assert "联系候选人" not in runtime.client.replies[-1][1]


@pytest.mark.parametrize("change", ["revoked", "reassigned"])
def test_completion_replay_rechecks_permission_without_repeating_write(runtime, change):
    payload = event("完成待办 TODO-1 已联系 已电话联系")
    runtime.handle_message(payload)
    if change == "revoked":
        runtime.client.member["启用"] = False
    else:
        runtime.client.task["fields"]["处理人"] = [{"id": "ou_other"}]
    runtime.handle_message(payload)
    assert len(runtime.client.updates) == 1
    assert "已读回确认" not in runtime.client.replies[-1][1]
    assert "recTask" not in runtime.client.replies[-1][1]


def test_latest_role_is_checked_again_before_update(runtime, monkeypatch):
    original = runtime.client.search_records
    member_reads = []

    def search(table, *args, **kwargs):
        if table == "members":
            member_reads.append(table)
            if len(member_reads) == 2:
                runtime.client.member["招聘角色"] = "管理层查看"
        return original(table, *args, **kwargs)

    monkeypatch.setattr(runtime.client, "search_records", search)
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert not runtime.client.updates
    assert "仅可查看" in runtime.client.replies[-1][1]


def test_unknown_task_write_blocks_different_message_until_readback_matches(runtime):
    runtime.client.unknown = True
    runtime.client.persist = False
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    next_message = event("完成待办 TODO-1 已联系 重新确认联系")
    next_message["event"]["message"]["message_id"] = "om2"
    runtime.handle_message(next_message)
    assert len(runtime.client.updates) == 1
    assert "尚未核实" in runtime.client.replies[-1][1]


def test_late_commit_is_read_back_by_new_message_without_another_write(runtime):
    runtime.client.unknown = True
    runtime.client.persist = False
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    # 模拟原请求在超时后才由飞书完成，后来的消息只能确认这次实际结果。
    runtime.client.task["fields"].update(runtime.client.updates[0])
    next_message = event("完成待办 TODO-1 已联系 另一条说明不能覆盖原结果")
    next_message["event"]["message"]["message_id"] = "om2"
    runtime.handle_message(next_message)
    assert len(runtime.client.updates) == 1
    assert "已读回确认" in runtime.client.replies[-1][1]
    assert runtime.client.task["fields"]["结果说明"] == "已电话联系"
    assert not any(":pending:" in key for key in runtime.redis.data)


@pytest.mark.parametrize("read_number", [1, 2])
@pytest.mark.parametrize("field,value", [
    ("任务编号", "TODO-2"), ("任务类型", "面试反馈"),
    ("处理人", [{"id": "ou_other"}]), ("状态", "处理中"), ("任务版本", 2),
])
def test_changed_decision_snapshot_never_updates(runtime, monkeypatch, read_number, field, value):
    original = runtime.client.get_record
    reads = []

    def read(table, record_id):
        reads.append(record_id)
        if len(reads) == read_number:
            runtime.client.task["fields"][field] = value
        return original(table, record_id)

    monkeypatch.setattr(runtime.client, "get_record", read)
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert not runtime.client.updates
    assert "已读回确认" not in runtime.client.replies[-1][1]


def test_lost_lock_lease_prevents_new_write(runtime, monkeypatch):
    original = runtime.client.get_record
    reads = []

    def read(table, record_id):
        reads.append(record_id)
        if len(reads) == 2:
            for lock in runtime.redis.locks.values():
                lock.held = False
        return original(table, record_id)

    monkeypatch.setattr(runtime.client, "get_record", read)
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert not runtime.client.updates
    assert "锁已失效" in runtime.client.replies[-1][1]


def test_task_lock_contention_never_writes_or_releases_other_holder(runtime):
    lock = runtime.redis.lock(f"{runtime.prefix}:task-lock:recTask")
    lock.acquire()
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert not runtime.client.updates
    assert "正在处理" in runtime.client.replies[-1][1]
    assert lock.held


def test_lock_release_failure_does_not_override_confirmed_business_result(runtime):
    lock = runtime.redis.lock(f"{runtime.prefix}:task-lock:recTask")
    lock.release_error = LockNotOwnedError("expired after confirmation")
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert len(runtime.client.updates) == 1
    assert "已读回确认" in runtime.client.replies[-1][1]


def test_completed_message_never_writes_again_after_task_reopens(runtime):
    payload = event("完成待办 TODO-1 已联系 已电话联系")
    runtime.handle_message(payload)
    runtime.client.task["fields"].update({"状态": "待处理", "任务版本": 3})
    runtime.handle_message(payload)
    assert len(runtime.client.updates) == 1
    assert runtime.client.task["fields"]["状态"] == "待处理"
    assert "已读回确认" not in runtime.client.replies[-1][1]


def test_unconfirmed_write_receipts_are_structured_and_do_not_expire(runtime):
    runtime.client.unknown = True
    runtime.client.persist = False
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    guards = [(key, json.loads(raw), options) for key, raw, options in runtime.redis.set_calls]
    assert {key.rsplit(":", 2)[-2] for key, _, _ in guards} == {"pending", "write"}
    assert all("ex" not in options and "px" not in options and options["nx"] for _, _, options in guards)
    for _, guard, _ in guards:
        assert guard["operation"] == "complete"
        assert guard["open_id"] == "ou_hr"
        assert guard["record_id"] == "recTask"
        assert guard["before"]["任务版本"] == 1
        assert guard["update"]["任务版本"] == 2
    assert not any(":result:" in key for key in runtime.redis.data)


def test_readback_failure_preserves_task_guard_for_next_message(runtime, monkeypatch):
    runtime.client.persist = False
    original = runtime.client.get_record
    reads = []

    def read(table, record_id):
        reads.append(record_id)
        if len(reads) == 3:
            raise FeishuError("读取飞书记录失败：网络异常")
        return original(table, record_id)

    monkeypatch.setattr(runtime.client, "get_record", read)
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    next_message = event("完成待办 TODO-1 已联系 不能再次提交")
    next_message["event"]["message"]["message_id"] = "om2"
    runtime.handle_message(next_message)
    assert len(runtime.client.updates) == 1
    assert "尚未核实" in runtime.client.replies[-1][1]
    assert any(":pending:" in key for key in runtime.redis.data)


def test_readback_must_match_original_completion_timestamp(runtime, monkeypatch):
    original = runtime.client.update_record

    def update(table, record_id, fields):
        response = original(table, record_id, fields)
        runtime.client.task["fields"]["完成时间"] += 1
        return response

    monkeypatch.setattr(runtime.client, "update_record", update)
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert len(runtime.client.updates) == 1
    assert "尚未核实" in runtime.client.replies[-1][1]
    assert any(":pending:" in key for key in runtime.redis.data)


@pytest.mark.parametrize("error", [False, True])
def test_guard_cleanup_failure_cannot_replace_confirmed_result(runtime, monkeypatch, error):
    from redis.exceptions import ConnectionError

    original_delete = runtime.redis.delete

    def delete(key):
        if ":pending:" in key:
            if error:
                raise ConnectionError("lost Redis connection after confirmation")
            return
        original_delete(key)

    monkeypatch.setattr(runtime.redis, "delete", delete)
    runtime.handle_message(event("完成待办 TODO-1 已联系 已电话联系"))
    assert len(runtime.client.updates) == 1
    assert "已读回确认" in runtime.client.replies[-1][1]
    assert any(":pending:" in key for key in runtime.redis.data)


def test_new_skill_commands_use_verified_message_identity_and_live_membership(runtime):
    calls = []
    runtime.skill_command = lambda open_id, text: calls.append((open_id, text)) or "真实技能结果"
    runtime.handle_message(event("招聘邮箱"))
    assert calls == [("ou_hr", "招聘邮箱")]
    assert runtime.client.replies[-1][1] == "真实技能结果"
    runtime.client.member["启用"] = False
    runtime.handle_message(event("拉取简历"))
    assert len(calls) == 1
