"""单邮箱轮询与通知持久化的离线测试，不加载旧配置或连接真实邮箱/Redis。"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from redis.exceptions import LockNotOwnedError

from app.integrations.feishu import FeishuError

_INTAKE_TABLES = {name: f"tbl_{index}" for index, name in enumerate((
    "邮箱连接", "投递来源", "简历版本", "候选人", "岗位库", "渠道岗位映射", "招聘需求", "应聘记录", "操作任务与发送记录",
))}
_INTAKE_TABLES.update({"邮箱连接": "tbl_mail", "投递来源": "tbl_sources"})

_spec = importlib.util.spec_from_file_location(
    "feishu_mailbox_worker_test", Path(__file__).parents[1] / "app/workers/feishu_mailbox.py"
)
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)


class MemoryLock:
    def __init__(self):
        self.held = False
        self.renewals = 0

    def acquire(self, **kwargs):
        if self.held:
            return False
        self.held = True
        return True

    def reacquire(self):
        if not self.held:
            raise LockNotOwnedError("lease lost")
        self.renewals += 1
        return True

    def release(self):
        self.held = False


class MemoryRedis:
    def __init__(self):
        self.values, self.sets, self.locks, self.ttls = {}, {}, {}, {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        self.ttls[key] = ex
        return True

    def delete(self, key):
        return int(self.values.pop(key, None) is not None)

    def smembers(self, key):
        return set(self.sets.get(key, set()))

    def srem(self, key, value):
        self.sets.setdefault(key, set()).discard(value)

    def eval(self, script, count, *args):
        if script == worker._ENQUEUE_NOTIFICATION:
            record_key, active_key, raw = args
            assert count == 2
            if not self.set(record_key, raw, nx=True):
                return 0
            self.sets.setdefault(active_key, set()).add(record_key)
            return 1
        if script == worker._DEFER_NOTIFICATION:
            record_key, active_key, expected, deferred = args
            assert count == 2
            if self.get(record_key) != expected:
                return 0
            self.set(record_key, deferred)
            self.sets.setdefault(active_key, set()).add(record_key)
            return 1
        if script == worker._CLAIM_MAILBOX_JOB:
            request_key, job_key, job_id, previous, running = args
            assert count == 2
            if self.get(request_key) != job_id or self.get(job_key) != previous:
                return 0
            self.set(job_key, running)
            return 1
        if script == worker._FINISH_MAILBOX_JOB:
            request_key, job_key, job_id, previous, terminal, ttl = args
            assert count == 2
            if self.get(job_key) != previous:
                return 0
            self.set(job_key, terminal, ex=ttl)
            if self.get(request_key) == job_id:
                self.delete(request_key)
            return 1
        assert script == worker._CLEAR_MAILBOX_REQUEST and count == 1
        request_key, job_id = args
        return self.delete(request_key) if self.get(request_key) == job_id else 0

    def lock(self, key, **kwargs):
        return self.locks.setdefault(key, MemoryLock())

    def pipeline(self, transaction=True):
        redis = self

        class Pipeline:
            def __init__(self):
                self.commands = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def set(self, key, raw):
                self.commands.append((key, raw))

            def execute(self):
                for key, raw in self.commands:
                    redis.set(key, raw)

        return Pipeline()


class Client:
    def __init__(self):
        self.sent = []
        self.failure = None
        self.connection = {
            "用途": "收件", "邮箱地址": "authorized@example.com", "旧连接编号": "legacy-1",
            "飞书所有人": [{"id": "ou_owner"}], "默认分配负责人": [{"id": "ou_owner"}],
            "归属确认状态": "已确认", "迁入启用": True, "IMAP主机": "imap.example.com",
            "IMAP端口": "993", "IMAP加密方式": "隐式TLS", "收件文件夹": "INBOX",
            "发件人筛选": "cv@example.com", "拉取起始日期": "2026-11-01", "自动拉取设置": "只展示",
        }

    def send_text_message(self, open_id, text, uuid):
        self.sent.append((open_id, text, uuid))
        if self.failure:
            raise self.failure
        return {"message_id": f"om_{len(self.sent)}"}

    def send_group_text_message(self, chat_id, text, mentions, uuid):
        self.sent.append((chat_id, text, uuid, mentions))
        if self.failure:
            raise self.failure
        return {"message_id": f"om_{len(self.sent)}"}

    def send_group_card_message(self, chat_id, card, uuid):
        self.sent.append((chat_id, card, uuid))
        if self.failure:
            raise self.failure
        return {"message_id": f"om_{len(self.sent)}"}

    def get_record(self, table, record_id):
        return {"record_id": record_id, "fields": copy.deepcopy(self.connection)}

    def search_records(self, *args, **kwargs):
        return []


def _no_op():
    pass


def notification_records(redis):
    return [json.loads(raw) for key, raw in redis.values.items() if ":notification:" in key]


def test_outbox_persists_once_per_event_recipient_and_stable_uuid():
    redis, client = MemoryRedis(), Client()
    outbox = worker.NotificationOutbox(redis, client, "scope", lambda _: None, _no_op)
    outbox.enqueue("new:7", ["ou_owner", "ou_admin", "ou_owner"], "邮箱与数量")
    restored = worker.NotificationOutbox(redis, client, "scope", lambda _: None, _no_op)
    restored.drain()
    restored.enqueue("new:7", ["ou_owner", "ou_admin"], "不同正文不能重发同事件")
    restored.drain()
    assert len(client.sent) == 2
    assert len({uuid for _, _, uuid in client.sent}) == 2
    assert all(record["state"] == "sent" for record in notification_records(redis))


@pytest.mark.parametrize("unknown", [False, True])
def test_notification_failures_are_isolated_without_automatic_retry(unknown):
    redis, client = MemoryRedis(), Client()
    client.failure = FeishuError("do-not-expose credential", outcome_unknown=unknown, code=123)
    outbox = worker.NotificationOutbox(redis, client, "scope", lambda _: None, _no_op)
    outbox.enqueue("event", ["ou_owner"], "安全数量")
    outbox.drain()
    outbox.enqueue("event", ["ou_owner"], "安全数量")
    outbox.drain()
    assert len(client.sent) == 1
    record = notification_records(redis)[0]
    assert record["state"] == ("unknown" if unknown else "failed")
    assert "do-not-expose" not in json.dumps(record)


def test_restart_after_sending_quarantines_without_another_send():
    redis, client = MemoryRedis(), Client()
    outbox = worker.NotificationOutbox(redis, client, "scope", lambda _: None, _no_op)
    outbox.enqueue("event", ["ou_owner"], "安全数量")
    key = next(iter(redis.smembers(outbox.active)))
    record = json.loads(redis.get(key))
    record["state"] = "sending"
    redis.set(key, json.dumps(record))
    outbox.drain()
    assert not client.sent
    assert notification_records(redis)[0]["state"] == "unknown"


def test_revoked_recipient_is_not_notified():
    redis, client = MemoryRedis(), Client()

    def deny(_):
        raise worker.MailboxError("授权已撤销")

    outbox = worker.NotificationOutbox(redis, client, "scope", deny, _no_op)
    outbox.enqueue("event", ["ou_owner"], "安全数量")
    outbox.drain()
    assert not client.sent
    assert notification_records(redis)[0]["state"] == "failed"


@pytest.mark.parametrize("status", [None, 429, 503])
def test_transient_auth_reads_retry_at_most_three_times_without_sending(status):
    redis, client = MemoryRedis(), Client()
    attempts = []

    def authorize(_):
        attempts.append(1)
        raise FeishuError("safe transient failure", http_status=status)

    outbox = worker.NotificationOutbox(redis, client, "scope", authorize, _no_op)
    outbox.enqueue("event", ["ou_owner"], "安全数量")
    outbox.drain()
    assert notification_records(redis)[0]["state"] == "queued"
    assert len(attempts) == 1
    outbox.drain()
    outbox.drain()
    outbox.drain()
    assert len(attempts) == 3
    assert not client.sent
    assert notification_records(redis)[0]["state"] == "failed"


def test_transient_auth_query_can_recover_before_message_is_sent():
    redis, client = MemoryRedis(), Client()
    attempts = []

    def authorize(_):
        attempts.append(1)
        if len(attempts) == 1:
            raise FeishuError("safe transient failure", http_status=503)

    outbox = worker.NotificationOutbox(redis, client, "scope", authorize, _no_op)
    outbox.enqueue("event", ["ou_owner"], "安全数量")
    outbox.drain()
    outbox.drain()
    assert len(client.sent) == 1
    assert notification_records(redis)[0]["state"] == "sent"


@pytest.mark.parametrize("raw", [None, "not-json", "{}", '{"state":"queued"}'])
def test_corrupt_outbox_record_is_isolated_without_blocking_other_notifications(raw):
    redis, client = MemoryRedis(), Client()
    outbox = worker.NotificationOutbox(redis, client, "scope", lambda _: None, _no_op)
    damaged = f"{outbox.prefix}:damaged"
    redis.sets[outbox.active] = {damaged}
    if raw is not None:
        redis.set(damaged, raw)
    outbox.enqueue("good-event", ["ou_owner"], "安全数量")
    outbox.drain()
    assert len(client.sent) == 1
    assert not redis.smembers(outbox.active)
    assert any(":quarantine:" in key for key in redis.values)
    if raw is not None:
        assert redis.get(damaged) == raw


def fetch_result(uids, *, last_uid, max_uid, validity="v1"):
    return SimpleNamespace(bundles=[SimpleNamespace(message_uid=str(uid)) for uid in uids],
                           last_uid=last_uid, current_max_uid=max_uid, uid_validity=validity)


class Intake:
    def __init__(self):
        self.calls = []
        self.status = "success"
        self.safe = None

    def run(self, result, **kwargs):
        self.calls.append((result, kwargs))
        return SimpleNamespace(messages=[SimpleNamespace(message_uid=b.message_uid, status=self.status,
                               new_resumes=1, new_sources=1,
                               source_record_ids=[f"rec_source_{b.message_uid}"]) for b in result.bundles],
                               safe_last_uid=result.last_uid if self.safe is None else self.safe,
                               uid_validity=result.uid_validity)


@pytest.fixture
def poller():
    redis, client, intake = MemoryRedis(), Client(), Intake()
    roles = {"ou_owner": "招聘专员", "ou_admin": "招聘管理员"}
    runtime = SimpleNamespace(client=client, redis=redis, app_id="cli_test",
                              base_url="https://example.feishu.cn/base/test",
                              _member=lambda open_id: {"招聘角色": roles[open_id]},
                              _schema=lambda *args: {},
                              _owns=lambda fields, open_id: fields["处理人"] == [{"id": open_id}])
    pending = []
    fetch_calls = []

    def fetcher(**kwargs):
        fetch_calls.append(kwargs)
        return pending.pop(0)

    schema = {"daily_views": [{"name": "简历收件箱", "table_name": "投递来源", "view_id": "vew_inbox"}],
              "tables": {"邮箱连接": [{"name": name, "api_type": kind}
                                    for name, kind in worker._MAIL_FIELDS.items()]}}
    result = worker.MailboxPoller(runtime, intake, table_ids=dict(_INTAKE_TABLES), base_scope="base_test",
                                  schema=schema, connection_id="rec_mail", email="authorized@example.com",
                                  legacy_account_id="legacy-1", owner_id="ou_owner", admin_ids=["ou_admin"],
                                  start_date=date(2026, 11, 1), password_reader=lambda: "test-only-memory-secret",
                                  ensure_lease=_no_op, authorized_connection={"imap_host": "imap.example.com",
                                      "imap_port": 993, "imap_ssl": True, "folder": "INBOX",
                                      "sender_allowlist": ["cv@example.com"]}, fetcher=fetcher)
    result.pending, result.fetch_calls, result.roles = pending, fetch_calls, roles
    return result


def test_first_max_uid_freezes_history_boundary_across_batches_and_restart(poller):
    poller.pending.extend([fetch_result([1, 2], last_uid=2, max_uid=4),
                           fetch_result([3, 4, 5], last_uid=5, max_uid=5),
                           fetch_result([6], last_uid=6, max_uid=6)])
    poller.poll_once()
    assert not poller.client.sent
    poller.poll_once()
    assert len(poller.client.sent) == 4  # 两人各收到历史汇总和 UID5，一封新信只通知一次。
    text = [text for _, text, _ in poller.client.sent]
    assert sum("首次历史补拉完成" in item for item in text) == 2
    assert sum("邮件 4 封" in item for item in text) == 2
    poller.poll_once()
    assert len(poller.client.sent) == 6
    assert poller.fetch_calls[-1]["last_uid"] == 5
    assert poller.fetch_calls[0]["since"].date() == date(2026, 11, 1)
    assert all("tbl_sources" in text for _, text, _ in poller.client.sent)


def test_history_batches_without_attachments_continue_until_persisted_highwater(poller):
    poller.pending.extend([fetch_result([], last_uid=10, max_uid=20),
                           fetch_result([], last_uid=20, max_uid=20)])
    assert poller.poll_once() and poller.history_pending
    assert poller.poll_once() and not poller.history_pending
    assert all(call["max_messages"] == 10 for call in poller.fetch_calls)
    assert poller.fetch_calls[-1]["last_uid"] == 10
    state = next(json.loads(value) for key, value in poller.redis.values.items() if ":folder:" in key)
    assert state["history_done"] and state["last_uid"] == state["highwater"] == 20


def test_live_backlog_continues_after_initial_history_is_complete(poller):
    poller.pending.extend([fetch_result([], last_uid=10, max_uid=10),
                           fetch_result([], last_uid=20, max_uid=25),
                           fetch_result([], last_uid=25, max_uid=25)])
    assert poller.poll_once() and not poller.history_pending
    assert poller.poll_once() and poller.history_pending
    assert poller.poll_once() and not poller.history_pending
    assert poller.fetch_calls[-1]["last_uid"] == 20


def test_failed_or_stalled_history_batch_does_not_request_immediate_retry(poller):
    poller.pending.extend([fetch_result([], last_uid=10, max_uid=20),
                           fetch_result([], last_uid=10, max_uid=20),
                           fetch_result([11], last_uid=11, max_uid=20)])
    assert poller.poll_once() and poller.history_pending
    assert poller.poll_once() and not poller.history_pending
    poller.intake.status = "failed"
    poller.intake.safe = 10
    assert not poller.poll_once() and not poller.history_pending


def test_rebuilt_target_restarts_cursor_and_operation_but_preserves_old_notification_outbox(poller):
    poller.pending.append(fetch_result([1], last_uid=1, max_uid=1))
    poller.poll_once()
    first_operation = poller.intake.calls[-1][1]["operation_id"]
    old_active = poller.outbox.active
    old_pending_key = f"{poller.outbox.prefix}:old-queued"
    poller.redis.set(old_pending_key, json.dumps({"state": "queued", "source_id": "rec_deleted"}))
    poller.redis.sets.setdefault(old_active, set()).add(old_pending_key)
    old_keys = dict(poller.redis.values)

    def restore(tables):
        return worker.MailboxPoller(
            poller.runtime, poller.intake, table_ids=tables, schema=poller.schema, base_scope="base_test",
            connection_id=poller.connection_id, email=poller.email, legacy_account_id=poller.legacy_account_id,
            owner_id=poller.owner_id, admin_ids=poller.admin_ids, start_date=poller.start_date,
            password_reader=poller.password_reader, ensure_lease=_no_op,
            authorized_connection=poller.authorized_connection, notify_enabled=False, fetcher=poller.fetcher,
        )

    extra_llm = restore({**poller.table_ids, "LLM 配置": "tbl_llm"})
    assert extra_llm.data_prefix == poller.data_prefix
    assert extra_llm.outbox.prefix == poller.outbox.prefix
    rebuilt = restore({**poller.table_ids, "投递来源": "tbl_rebuilt_sources"})
    assert rebuilt.prefix == poller.prefix
    assert rebuilt.data_prefix != poller.data_prefix and rebuilt.outbox.prefix != poller.outbox.prefix
    poller.pending.append(fetch_result([1], last_uid=1, max_uid=1))
    rebuilt.poll_once()
    assert poller.fetch_calls[-1]["last_uid"] is None
    assert poller.fetch_calls[-1]["cursor_uid_validity"] is None
    assert poller.intake.calls[-1][1]["operation_id"] != first_operation
    assert poller.redis.get(old_pending_key) == old_keys[old_pending_key]
    assert old_pending_key in poller.redis.smembers(old_active)
    assert all(poller.redis.get(key) == raw for key, raw in old_keys.items()
               if key != "shiguang-hr:feishu:cli_test:web-read-generation")


@pytest.mark.parametrize("role", ["招聘专员", "面试官", "管理层查看"])
def test_group_notifications_cover_new_uid_sources_and_recheck_current_owners(poller, role):
    poller.roles["ou_owner"] = role
    poller.notify_chat_id, poller.default_owner_id = "oc_recruitment", "ou_default"
    poller.roles["ou_default"] = "招聘专员"
    poller.roles["ou_other"] = "招聘专员"
    poller.notification_boundary = ("INBOX", "v1", 10)
    poller.website_base_url = "https://hr.example.com"
    poller.table_ids["简历版本"] = "tbl_resumes"
    poller.table_ids["应聘记录"] = "tbl_applications"
    records = {
        "rec_source_1": {"邮件标识": '["INBOX","v1","11"]', "接收时间": 1793491200000,
                         "邮箱连接": ["rec_mail"], "关联简历": ["rec_resume"],
                         "处理状态": "待确认归岗", "关联应聘": ["rec_application"]},
        "rec_source_2": {"邮件标识": '["INBOX","v1","9"]', "接收时间": 1793491200000,
                         "邮箱连接": ["rec_mail"], "关联简历": ["rec_resume"],
                         "处理状态": "已导入"},
        "rec_resume": {"原始文件名": "张三_产品经理.pdf", "解析状态": "已解析",
                       "简历附件": [{"file_token": "file_original"}]},
    }
    original_get = poller.client.get_record
    poller.client.get_record = lambda table, key: original_get(table, key) if table == "tbl_mail" else {
        "record_id": key, "fields": copy.deepcopy(records[key])}
    poller._queue_resume_notifications([SimpleNamespace(source_record_ids=["rec_source_1", "rec_source_2"])])
    poller.outbox.drain()
    assert len(poller.client.sent) == 1
    chat, card, uuid = poller.client.sent[0]
    assert chat == "oc_recruitment" and card["schema"] == "2.0"
    elements = card["body"]["elements"]
    assert elements[0]["text"]["content"] == "张三_产品经理.pdf"
    assert elements[1]["content"] == "<font color='grey'>来源人</font> <at id=ou_owner></at>"
    assert elements[2]["text"]["content"] == "查看简历"
    assert elements[2]["behaviors"][0]["default_url"] == (
        "https://hr.example.com/api/feishu-recruitment/resumes/rec_source_1/preview/0?scope=all")
    assert card["card_link"]["url"] == "https://example.feishu.cn/base/test?table=tbl_resumes&record=rec_resume"
    assert elements[3]["text"]["content"] == "飞书修改状态"
    assert elements[3]["behaviors"][0]["default_url"] == (
        "https://example.feishu.cn/base/test?table=tbl_applications&record=rec_application")
    assert elements[4]["text"]["content"] == "跟进候选人"
    assert elements[4]["behaviors"][0]["default_url"] == "https://hr.example.com/applications?application_id=rec_application"
    records["rec_source_1"]["关联应聘"] = []
    assert len(poller._resume_notification_card("rec_source_1", ["ou_owner"])["body"]["elements"]) == 3
    records["rec_source_1"]["关联应聘"] = ["rec_application"]
    poller._queue_resume_notifications([SimpleNamespace(source_record_ids=["rec_source_1"])])
    poller.outbox.drain()
    assert len(poller.client.sent) == 1

    records["rec_source_3"] = {**records["rec_source_1"], "邮件标识": '["INBOX","v1","12"]'}
    poller.client.connection["飞书所有人"] = [{"id": "ou_owner"}, {"id": "ou_other"}]
    poller._queue_resume_notifications([SimpleNamespace(source_record_ids=["rec_source_3"])])
    poller.outbox.drain()
    assert poller.client.sent[-1][1]["body"]["elements"][1]["content"] == (
        "<font color='grey'>来源人</font> <at id=ou_other></at> <at id=ou_owner></at>")
    records["rec_source_4"] = {**records["rec_source_1"], "邮件标识": '["INBOX","v1","13"]'}
    poller._queue_resume_notifications([SimpleNamespace(source_record_ids=["rec_source_4"])])
    poller.client.connection["飞书所有人"] = []
    poller.outbox.drain()
    assert "<at id=ou_default></at>" in poller.client.sent[-1][1]["body"]["elements"][1]["content"]
    assert len({message[2] for message in poller.client.sent}) == 3 and uuid


def test_group_pending_source_can_notify_after_completion_and_parse_failure_is_reviewable(poller, monkeypatch):
    poller.notify_chat_id, poller.default_owner_id = "oc_recruitment", "ou_owner"
    poller.notification_boundary = ("INBOX", "v1", 0)
    poller.table_ids["简历版本"] = "tbl_resumes"
    source = {"邮件标识": '["INBOX","v1","1"]', "接收时间": 1793491200000,
              "邮箱连接": ["rec_mail"], "关联简历": ["rec_resume"],
              "处理状态": "待处理"}
    resume = {"原始文件名": "张三_产品经理.pdf", "解析状态": "已解析",
              "简历附件": [{"file_token": "file_original"}]}
    original_get = poller.client.get_record
    poller.client.get_record = lambda table, key: original_get(table, key) if table == "tbl_mail" else {
        "record_id": key, "fields": copy.deepcopy(source if key == "rec_source_1" else resume)}
    now = [1_000]
    monkeypatch.setattr(worker.clock, "time", lambda: now[0])
    message = SimpleNamespace(source_record_ids=["rec_source_1"])
    poller._queue_resume_notifications([message])
    poller.outbox.drain()
    assert not poller.client.sent
    # 网络 pending 未消耗成功事件，恢复后同来源可通知一次。
    source["处理状态"] = "已导入"
    now[0] += 300
    poller.outbox.drain()
    poller._queue_resume_notifications([message])
    poller.outbox.drain()
    assert len(poller.client.sent) == 1
    assert poller.client.sent[0][1]["header"]["title"]["content"] == "新简历"
    resume["解析状态"] = "失败待重试"
    assert poller._source_ready_for_notification("rec_source_1")[1] == "原件已保存，解析失败待人工查看"


def notification_sources(poller):
    poller.notify_chat_id, poller.default_owner_id = "oc_recruitment", "ou_owner"
    records = {"rec_resume": {"原始文件名": "测试简历.pdf", "解析状态": "已解析",
                              "简历附件": [{"file_token": "file_original"}]}}
    searches = []
    original_get = poller.client.get_record

    def get(table, key):
        if table == poller.table_ids["邮箱连接"]:
            return original_get(table, key)
        return {"record_id": key, "fields": copy.deepcopy(records[key])}

    def search(table, filter, **kwargs):
        searches.append((table, filter, kwargs))
        return [{"record_id": key, "fields": copy.deepcopy(fields)} for key, fields in records.items()
                if key != "rec_resume"]

    poller.client.get_record = get
    poller.client.search_records = search

    def add(source_id, uid, *, validity="v1", received_at=1793491200000, ready=True):
        records[source_id] = {"邮件标识": json.dumps(["INBOX", validity, str(uid)]), "接收时间": received_at,
                              "邮箱连接": [poller.connection_id], "处理状态": "已导入" if ready else "待处理",
                              "关联简历": ["rec_resume"] if ready else []}

    return records, searches, add


def test_notification_enable_catches_up_new_uids_across_batches_and_restart_once(poller):
    records, searches, add = notification_sources(poller)
    poller.notify_enabled = False
    add("rec_source_1", 1)
    add("rec_source_2", 2)
    poller.pending.append(fetch_result([1, 2], last_uid=2, max_uid=2))
    poller.poll_once()
    add("rec_source_3", 3)
    add("rec_source_4", 4)
    poller.pending.extend([fetch_result([3], last_uid=3, max_uid=4),
                           fetch_result([4], last_uid=4, max_uid=4)])
    poller.poll_once()
    poller.poll_once()
    assert not poller.client.sent and not searches

    poller.notify_enabled = True
    poller.pending.append(fetch_result([], last_uid=4, max_uid=4))
    poller.poll_once()
    assert len(poller.client.sent) == 2
    assert {record["source_id"] for record in notification_records(poller.redis)} == {"rec_source_3", "rec_source_4"}
    assert len(searches) == 1
    assert searches[0][1]["conditions"][0]["value"] == [poller.connection_id]

    restored = worker.MailboxPoller(
        poller.runtime, poller.intake, table_ids=poller.table_ids, schema=poller.schema, base_scope="base_test",
        connection_id=poller.connection_id, email=poller.email, legacy_account_id=poller.legacy_account_id,
        owner_id=poller.owner_id, admin_ids=poller.admin_ids, start_date=poller.start_date,
        password_reader=poller.password_reader, ensure_lease=_no_op, authorized_connection=poller.authorized_connection,
        notify_chat_id=poller.notify_chat_id, default_owner_id="ou_owner", fetcher=poller.fetcher,
    )
    poller.pending.append(fetch_result([], last_uid=4, max_uid=4))
    restored.poll_once()
    assert len(poller.client.sent) == 2 and len(searches) == 1
    assert records["rec_source_1"]["处理状态"] == "已导入"


def test_second_notification_enable_sends_sources_collected_while_disabled_without_rescan(poller):
    _, searches, add = notification_sources(poller)
    poller.pending.append(fetch_result([], last_uid=10, max_uid=10))
    poller.poll_once()
    assert len(searches) == 1
    poller.notify_enabled = False
    add("rec_source_11", 11)
    poller.pending.append(fetch_result([11], last_uid=11, max_uid=11))
    poller.poll_once()
    assert not poller.client.sent
    assert notification_records(poller.redis)[0]["state"] == "queued"

    poller.notify_enabled = True
    poller.pending.append(fetch_result([], last_uid=11, max_uid=11))
    poller.poll_once()

    assert len(poller.client.sent) == 1 and len(searches) == 1
    assert notification_records(poller.redis)[0]["state"] == "sent"


def test_legacy_catchup_receipt_rescans_once_for_missing_disabled_period_sources(poller):
    _, searches, add = notification_sources(poller)
    poller.notify_enabled = False
    poller.pending.append(fetch_result([], last_uid=10, max_uid=10))
    poller.poll_once()
    state_key = next(key for key in poller.redis.values if ":folder:" in key)
    chat_scope = hashlib.sha256(poller.notify_chat_id.encode()).hexdigest()[:20]
    receipt_key = f"{state_key}:group-notification-catchup:{chat_scope}"
    poller.redis.set(receipt_key, json.dumps({"state": "scanned", "pending": []}))
    add("rec_source_11", 11)
    poller.notify_enabled = True
    poller.pending.extend([fetch_result([], last_uid=11, max_uid=11),
                           fetch_result([], last_uid=11, max_uid=11)])

    poller.poll_once()
    poller.poll_once()

    assert len(poller.client.sent) == 1 and len(searches) == 1
    assert json.loads(poller.redis.get(receipt_key))["version"] == 2


def test_notification_catchup_rechecks_unready_source_without_rescanning_or_resending_unknown(poller):
    records, searches, add = notification_sources(poller)
    poller.notify_enabled = False
    poller.pending.append(fetch_result([], last_uid=10, max_uid=10))
    poller.poll_once()
    add("rec_pending", 11, ready=False)
    add("rec_older_date", 12, received_at=int(datetime(2026, 10, 31, tzinfo=UTC).timestamp() * 1000))
    add("rec_other_validity", 13, validity="old")
    poller.notify_enabled = True
    poller.pending.append(fetch_result([], last_uid=13, max_uid=13))
    poller.poll_once()
    receipt_key = next(key for key in poller.redis.values if ":group-notification-catchup:" in key)
    assert json.loads(poller.redis.get(receipt_key))["pending"] == ["rec_pending"]
    assert not poller.client.sent
    records["rec_pending"].update({"关联简历": ["rec_resume"], "处理状态": "已导入"})
    poller.client.failure = FeishuError("结果未知", outcome_unknown=True)
    poller.pending.append(fetch_result([], last_uid=13, max_uid=13))
    poller.poll_once()
    assert len(poller.client.sent) == 1 and len(searches) == 1
    assert json.loads(poller.redis.get(receipt_key))["pending"] == []
    notification = notification_records(poller.redis)[0]
    assert notification["state"] == "unknown"
    # 模拟扫描凭证在入队后落盘失败，重查稳定来源事件仍不能重发结果未知的通知。
    poller.redis.set(receipt_key, json.dumps({"version": 2, "state": "scanned", "pending": ["rec_pending"]}))
    poller.pending.append(fetch_result([], last_uid=13, max_uid=13))
    poller.poll_once()
    assert len(poller.client.sent) == 1 and len(searches) == 1


def test_uidvalidity_change_freezes_new_history_boundary_before_notifications(poller):
    _, searches, add = notification_sources(poller)
    poller.notify_enabled = False
    poller.pending.append(fetch_result([], last_uid=10, max_uid=10))
    poller.poll_once()
    add("rec_renumbered_history", 100, validity="v2")
    poller.notify_enabled = True
    poller.pending.append(fetch_result([], last_uid=100, max_uid=100, validity="v2"))
    poller.poll_once()
    assert not poller.client.sent
    add("rec_v2_new", 101, validity="v2")
    poller.intake.run = lambda fetched, **kwargs: SimpleNamespace(
        messages=[SimpleNamespace(message_uid="101", status="success", new_resumes=1, new_sources=1,
                                  source_record_ids=["rec_v2_new"])],
        safe_last_uid=101, uid_validity="v2",
    )
    poller.pending.append(fetch_result([101], last_uid=101, max_uid=101, validity="v2"))
    poller.poll_once()
    assert len(poller.client.sent) == 1 and len(searches) == 1
    assert notification_records(poller.redis)[0]["source_id"] == "rec_v2_new"


def test_group_outbox_retains_unknown_result_without_resending():
    redis, client = MemoryRedis(), Client()
    client.failure = FeishuError("network detail", outcome_unknown=True)
    outbox = worker.NotificationOutbox(redis, client, "scope", lambda _: None, _no_op,
                                       lambda _: ["ou_owner"])
    outbox.enqueue_group("rec_source", "oc_recruitment", "简历原件已保存")
    outbox.drain()
    outbox.enqueue_group("rec_source", "oc_recruitment", "不能重发")
    outbox.drain()
    assert len(client.sent) == 1
    record = notification_records(redis)[0]
    assert record["state"] == "unknown" and record["mention_open_ids"] == ["ou_owner"]


@pytest.mark.parametrize("unknown", [False, True])
def test_resume_card_rate_limit_retries_only_confirmed_unsent_result(monkeypatch, unknown):
    redis, client = MemoryRedis(), Client()
    now = [1_000]
    monkeypatch.setattr(worker.clock, "time", lambda: now[0])
    client.failure = FeishuError("rate limited", http_status=429, outcome_unknown=unknown)
    outbox = worker.NotificationOutbox(
        redis, client, "scope", lambda _: None, _no_op,
        lambda _: ["ou_owner"], lambda *_: {"schema": "2.0"},
    )
    outbox.enqueue_group("rec_source", "oc_recruitment", "新简历", resume_card=True)
    key = next(iter(redis.smembers(outbox.active)))
    outbox.drain()
    first = json.loads(redis.get(key))
    assert first["state"] == ("unknown" if unknown else "queued")
    client.failure = None
    outbox.drain()
    assert len(client.sent) == 1
    now[0] += 300
    outbox.drain()
    assert len(client.sent) == (1 if unknown else 2)
    assert json.loads(redis.get(key))["state"] == ("unknown" if unknown else "sent")
    assert len({sent[2] for sent in client.sent}) == 1


def test_rate_limit_recovery_never_overwrites_newer_sent_receipt():
    redis, client = MemoryRedis(), Client()
    outbox = worker.NotificationOutbox(
        redis, client, "scope", lambda _: None, _no_op,
        lambda _: ["ou_owner"], lambda *_: {"schema": "2.0"},
    )
    outbox.enqueue_group("rec_source", "oc_recruitment", "新简历", resume_card=True)
    key = next(iter(redis.smembers(outbox.active)))

    def completed_elsewhere(*args):
        record = json.loads(redis.get(key))
        record.update(state="sent", message_id="om_verified")
        redis.set(key, json.dumps(record))
        redis.srem(outbox.active, key)
        raise FeishuError("rate limited", http_status=429)

    client.send_group_card_message = completed_elsewhere
    outbox.drain()

    assert json.loads(redis.get(key))["state"] == "sent"
    assert key not in redis.smembers(outbox.active)


def test_resume_card_outbox_freezes_sending_payload_and_keeps_legacy_group_receipts():
    redis, client = MemoryRedis(), Client()
    card = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "简历附件"}]}}
    outbox = worker.NotificationOutbox(redis, client, "scope", lambda _: None, _no_op,
                                       lambda _: ["ou_owner"], lambda source, owners: card)
    outbox.enqueue_group("rec_legacy", "oc_recruitment", "旧纯文本回执")
    outbox.enqueue_group("rec_card", "oc_recruitment", "新简历", resume_card=True)
    outbox.drain()
    assert len(client.sent) == 2
    records = notification_records(redis)
    saved = next(record for record in records if record["source_id"] == "rec_card")
    assert saved["card"] == card and saved["state"] == "sent"
    assert any(len(message) == 4 and message[1] == "旧纯文本回执" for message in client.sent)
    outbox.enqueue_group("rec_card", "oc_recruitment", "新文案", resume_card=True)
    outbox.drain()
    assert len(client.sent) == 2


@pytest.mark.parametrize(("owner_failure", "card_failure"), [
    (worker.MailboxError("负责人尚未配置"), None),
    (worker.RecruitmentError("负责人暂不可用"), None),
    (FeishuError("飞书读取暂不可用", http_status=403), None),
    (None, worker.MailboxError("卡片配置尚未完整")),
])
def test_resume_card_prepare_failure_retries_after_configuration_is_fixed(
    monkeypatch, owner_failure, card_failure,
):
    redis, client = MemoryRedis(), Client()
    now = [1_000]
    monkeypatch.setattr(worker.clock, "time", lambda: now[0])
    attempts = []

    def owners(_):
        attempts.append(1)
        if len(attempts) == 1 and owner_failure:
            raise owner_failure
        return ["ou_fixed_owner"]

    card_attempts = []

    def card(source, people):
        card_attempts.append(1)
        if len(card_attempts) == 1 and card_failure:
            raise card_failure
        return {"schema": "2.0", "source": source, "owners": people}

    outbox = worker.NotificationOutbox(
        redis, client, "scope", lambda _: None, _no_op, owners, card,
    )
    outbox.enqueue_group("rec_card", "oc_recruitment", "新简历", resume_card=True)
    key = next(iter(redis.smembers(outbox.active)))
    uuid = json.loads(redis.get(key))["uuid"]

    outbox.drain()
    deferred = json.loads(redis.get(key))
    assert deferred["state"] == "queued" and deferred["prepare_retry_at"] == 1_300
    assert key in redis.smembers(outbox.active) and not client.sent

    restored = worker.NotificationOutbox(
        redis, client, "scope", lambda _: None, _no_op, owners, card,
    )
    restored.drain()
    assert len(attempts) == 1 and not client.sent
    now[0] = 1_300
    restored.drain()
    assert client.sent == [("oc_recruitment", {
        "schema": "2.0", "source": "rec_card", "owners": ["ou_fixed_owner"],
    }, uuid)]
    saved = json.loads(redis.get(key))
    assert saved["state"] == "sent" and "prepare_retry_at" not in saved


@pytest.mark.parametrize("retry_at", [None, "1300", True])
def test_invalid_resume_card_retry_time_is_quarantined_without_blocking_other_notification(retry_at):
    redis, client = MemoryRedis(), Client()
    outbox = worker.NotificationOutbox(
        redis, client, "scope", lambda _: None, _no_op,
        lambda _: ["ou_owner"], lambda *_: {"schema": "2.0"},
    )
    outbox.enqueue_group("rec_bad", "oc_recruitment", "坏记录", resume_card=True)
    bad_key = next(iter(redis.smembers(outbox.active)))
    bad = json.loads(redis.get(bad_key))
    bad["prepare_retry_at"] = retry_at
    redis.set(bad_key, json.dumps(bad))
    outbox.enqueue_group("rec_good", "oc_recruitment", "新简历", resume_card=True)

    outbox.drain()

    assert len(client.sent) == 1
    assert json.loads(redis.get(bad_key))["prepare_retry_at"] == retry_at
    assert any(":quarantine:" in key for key in redis.values)


@pytest.mark.parametrize("lease_lost", [False, True])
def test_resume_card_prepare_failure_never_overwrites_concurrent_sending(lease_lost):
    redis, client = MemoryRedis(), Client()
    lease_checks = []
    outbox = None
    key = ""

    def ensure_lease():
        lease_checks.append(1)
        if lease_lost and len(lease_checks) == 2:
            raise worker.MailboxError("旧执行器租约已失效")

    def owners(_):
        current = json.loads(redis.get(key))
        current["state"] = "sending"
        redis.set(key, json.dumps(current))
        redis.srem(outbox.active, key)
        raise worker.MailboxError("旧执行器读取负责人失败")

    outbox = worker.NotificationOutbox(
        redis, client, "scope", lambda _: None, ensure_lease, owners,
        lambda *_: {"schema": "2.0"},
    )
    outbox.enqueue_group("rec_card", "oc_recruitment", "新简历", resume_card=True)
    key = next(iter(redis.smembers(outbox.active)))

    if lease_lost:
        with pytest.raises(worker.MailboxError, match="租约已失效"):
            outbox.drain()
    else:
        outbox.drain()

    assert json.loads(redis.get(key))["state"] == "sending"
    assert "prepare_retry_at" not in json.loads(redis.get(key))
    assert len(lease_checks) == 2 and not client.sent


def test_failed_new_uid_sends_pending_once_and_does_not_advance_cursor(poller):
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    poller.poll_once()
    poller.client.sent.clear()
    poller.intake.status, poller.intake.safe = "pending", 0
    poller.pending.extend([fetch_result([1], last_uid=1, max_uid=1), fetch_result([1], last_uid=1, max_uid=1)])
    poller.poll_once()
    poller.poll_once()
    assert len(poller.client.sent) == 2
    assert all("已检测到待入库" in text for _, text, _ in poller.client.sent)
    assert poller.fetch_calls[-1]["last_uid"] == 0


def test_needs_review_advances_persisted_cursor_and_next_fetch(poller):
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    poller.poll_once()
    poller.client.sent.clear()
    poller.intake.status = "needs_review"
    poller.pending.extend([
        fetch_result([1], last_uid=1, max_uid=1),
        fetch_result([], last_uid=1, max_uid=1),
    ])

    assert poller.poll_once() is True
    assert poller.poll_once() is True

    assert poller.fetch_calls[-1]["last_uid"] == 1
    assert any("已保存，待人工核对" in text for _, text, _ in poller.client.sent)


def test_pending_intake_returns_unconfirmed_outcome_for_manual_job_status(poller):
    poller.intake.status, poller.intake.safe = "pending", 0
    poller.pending.append(fetch_result([1], last_uid=1, max_uid=1))
    assert poller.poll_once() is False


@pytest.mark.parametrize("change", ["validity", "safe", "uid", "status"])
def test_untrusted_intake_result_cannot_emit_success_notification(poller, change):
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    poller.poll_once()
    poller.client.sent.clear()
    original = poller.intake.run

    def run(fetched, **kwargs):
        result = original(fetched, **kwargs)
        if change == "validity":
            result.uid_validity = "different-generation"
        elif change == "safe":
            result.safe_last_uid = 99
        elif change == "uid":
            result.messages[0].message_uid = "999"
        else:
            result.messages[0].status = "unrecognized"
        return result

    poller.intake.run = run
    poller.pending.append(fetch_result([1], last_uid=1, max_uid=1))
    with pytest.raises(worker.MailboxError):
        poller.poll_once()
    assert not poller.client.sent


def test_pending_then_success_for_same_uid_notifies_only_once(poller):
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    poller.poll_once()
    poller.client.sent.clear()
    poller.intake.status, poller.intake.safe = "pending", 0
    poller.pending.append(fetch_result([1], last_uid=1, max_uid=1))
    poller.poll_once()
    poller.intake.status, poller.intake.safe = "success", None
    poller.pending.append(fetch_result([1], last_uid=1, max_uid=1))
    poller.poll_once()
    assert len(poller.client.sent) == 2
    assert all("后续处理进度请查看表格" in text for _, text, _ in poller.client.sent)


def test_uid_validity_change_never_reuses_previous_history_watermark(poller):
    poller.pending.extend([fetch_result([8], last_uid=8, max_uid=8),
                           fetch_result([1], last_uid=1, max_uid=2, validity="v2"),
                           fetch_result([2, 3], last_uid=3, max_uid=3, validity="v2")])
    poller.poll_once()
    poller.poll_once()
    assert len(poller.client.sent) == 2
    poller.poll_once()
    assert len(poller.client.sent) == 6
    assert sum("首次历史补拉完成" in text for _, text, _ in poller.client.sent) == 4


@pytest.mark.parametrize("field,value", [("邮箱地址", "other@example.com"), ("迁入启用", False),
    ("用途", "发件"), ("归属确认状态", "待确认"), ("拉取起始日期", "2026-01-01"),
    ("默认分配负责人", []), ("飞书所有人", [{"id": "ou_other"}])])
def test_connection_mismatch_fails_before_imap(poller, field, value):
    poller.client.connection[field] = value
    with pytest.raises(worker.MailboxError):
        poller.poll_once()
    assert not poller.fetch_calls


@pytest.mark.parametrize("owner_role", ["招聘专员", "面试官", "管理层查看"])
def test_revoked_admin_is_isolated_without_blocking_owner_collection(poller, owner_role):
    poller.roles["ou_owner"] = owner_role
    poller.admin_ids = ["ou_owner", "ou_admin"]
    poller.roles["ou_admin"] = "招聘专员"
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    poller.poll_once()
    assert len(poller.fetch_calls) == 1
    assert [recipient for recipient, _, _ in poller.client.sent] == ["ou_owner"]
    assert any(record.get("state") == "failed" for record in notification_records(poller.redis))


def test_unreadable_admin_does_not_block_owner_or_imap(poller):
    original = poller.runtime._member

    def member(open_id):
        if open_id == "ou_admin":
            raise FeishuError("查询飞书记录失败：HTTP 403", http_status=403)
        return original(open_id)

    poller.runtime._member = member
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    poller.poll_once()
    assert len(poller.fetch_calls) == 1
    assert [recipient for recipient, _, _ in poller.client.sent] == ["ou_owner"]


def test_disabled_admin_member_does_not_block_owner_collection(poller):
    original = poller.runtime._member

    def member(open_id):
        if open_id == "ou_admin":
            raise worker.RecruitmentError("招聘成员未启用")
        return original(open_id)

    poller.runtime._member = member
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    poller.poll_once()
    assert len(poller.fetch_calls) == 1
    assert [recipient for recipient, _, _ in poller.client.sent] == ["ou_owner"]


@pytest.mark.parametrize("field,value", [("IMAP主机", "malicious.example.com"),
    ("IMAP端口", "1993"), ("IMAP加密方式", "明文"), ("收件文件夹", "other"),
    ("发件人筛选", ""), ("发件人筛选", "@example.com"),
    ("发件人筛选", "cv@example.com,other@example.com")])
def test_editable_base_cannot_redirect_credentials_or_expand_sender_scope(poller, field, value):
    poller.client.connection[field] = value
    with pytest.raises(worker.MailboxError):
        poller.poll_once()
    assert not poller.fetch_calls


def test_old_account_lock_is_held_between_polls_and_lease_loss_fails_closed():
    redis = MemoryRedis()
    lease = worker.LegacyAccountLease(redis, "old-123")
    lease.acquire()
    lock = redis.locks["shiguang-hr:lock:email-sync:account:old-123"]
    lease.renew()
    assert lock.held and lock.renewals == 1
    with pytest.raises(worker.MailboxError):
        worker.LegacyAccountLease(redis, "old-123").acquire()
    lock.held = False
    with pytest.raises(worker.MailboxError):
        lease.renew()
    assert lease.lost.is_set()


def test_safe_logging_filters_external_collector_credentials():
    stream = __import__("io").StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        worker.configure_logging()
        logging.getLogger("app.integrations.email.imap_collector").error("sensitive-email-secret")
        assert "sensitive-email-secret" not in stream.getvalue()
    finally:
        root.removeHandler(handler)


def test_encrypted_config_decrypts_only_when_fetch_needs_secret(tmp_path, monkeypatch):
    secret = "only-in-test-memory"
    key = Fernet.generate_key()
    config = {"email": "authorized@example.com", "password_encrypted": Fernet(key).encrypt(secret.encode()).decode(),
              "legacy_account_id": "legacy-1", "legacy_handoff_verified": True,
              "imap_host": "imap.example.com", "imap_port": 993, "imap_ssl": True,
              "folder": "INBOX", "sender_allowlist": ["cv@example.com"]}
    config_path, key_path, schema_path = (tmp_path / name for name in ("mail.json", "mail.key", "schema.json"))
    config_path.write_text(json.dumps(config))
    key_path.write_bytes(key)
    config_path.chmod(0o600)
    key_path.chmod(0o600)
    schema_path.write_text('{"schema_version":2}')
    runtime = SimpleNamespace(client=Client(), redis=MemoryRedis(), app_id="cli_test")
    runtime.prefix = "shiguang-hr:feishu:cli_test"
    monkeypatch.setattr(worker, "build_runtime", lambda *args, **kwargs: runtime)
    llm_calls = []

    class JobLLM:
        def __init__(self, observed_runtime, *, table_id, encryption_key):
            llm_calls.append(("init", observed_runtime, table_id, encryption_key))

        def analyze_job(self, open_id, payload):
            llm_calls.append(("analyze", open_id, payload))
            return {"job_id": "rec_job", "evidence": ["Python"], "reason": "方向明确"}

        def close(self):
            llm_calls.append(("close",))

    monkeypatch.setattr("app.services.feishu_llm.SharedLLM", JobLLM)
    llm_key = Fernet.generate_key().decode()
    env = {"FEISHU_MAILBOX_CONFIG_FILE": str(config_path), "FEISHU_MAILBOX_KEY_FILE": str(key_path),
           "FEISHU_INTAKE_TABLES_JSON": json.dumps({**_INTAKE_TABLES, "LLM 配置": "tbl_llm"}),
           "FEISHU_ADMIN_OPEN_IDS": '["ou_admin"]',
           "FEISHU_MAILBOX_OWNER_OPEN_ID": "ou_owner", "FEISHU_TABLE_SCHEMA_PATH": str(schema_path),
           "FEISHU_MAILBOX_START_DATE": "2026-11-01", "FEISHU_APP_TOKEN": "base_test",
           "FEISHU_MAILBOX_CONNECTION_ID": "rec_mail", "FEISHU_LLM_ENCRYPTION_KEY": llm_key}
    captured = {}

    def intake_factory(*args, **kwargs):
        captured.update(kwargs)
        return Intake()

    poller = worker.build_poller(env, redis_client=runtime.redis, lease=SimpleNamespace(renew=_no_op),
                                 intake_factory=intake_factory)
    assert poller.password_reader() == secret
    assert captured["application_lock_prefix"] == runtime.prefix
    assert captured["job_analyzer"]({"title": "模糊岗位"})["job_id"] == "rec_job"
    assert llm_calls == [
        ("init", runtime, "tbl_llm", llm_key),
        ("analyze", "ou_owner", {"title": "模糊岗位"}),
        ("close",),
    ]
    assert secret not in config_path.read_text()
    config["legacy_handoff_verified"] = False
    config_path.write_text(json.dumps(config))
    with pytest.raises(worker.MailboxError, match="交接尚未确认"):
        worker.build_poller(env, redis_client=runtime.redis, lease=SimpleNamespace(renew=_no_op),
                             intake_factory=lambda *args, **kwargs: Intake())


def test_invalid_llm_key_does_not_block_mailbox_poller_initialization(tmp_path, monkeypatch):
    key = Fernet.generate_key()
    config = {"email": "authorized@example.com",
              "password_encrypted": Fernet(key).encrypt(b"test-only-secret").decode(),
              "legacy_account_id": "legacy-1", "legacy_handoff_verified": True,
              "imap_host": "imap.example.com", "imap_port": 993, "imap_ssl": True,
              "folder": "INBOX", "sender_allowlist": ["cv@example.com"]}
    config_path, key_path, schema_path = (tmp_path / name for name in ("mail.json", "mail.key", "schema.json"))
    config_path.write_text(json.dumps(config))
    key_path.write_bytes(key)
    config_path.chmod(0o600)
    key_path.chmod(0o600)
    schema_path.write_text('{"schema_version":2}')
    runtime = SimpleNamespace(client=Client(), redis=MemoryRedis(), app_id="cli_test",
                              tenant_key="tenant_test")
    runtime.prefix = "shiguang-hr:feishu:cli_test"
    monkeypatch.setattr(worker, "build_runtime", lambda *args, **kwargs: runtime)
    captured = {}
    env = {"FEISHU_MAILBOX_CONFIG_FILE": str(config_path), "FEISHU_MAILBOX_KEY_FILE": str(key_path),
           "FEISHU_INTAKE_TABLES_JSON": json.dumps({**_INTAKE_TABLES, "LLM 配置": "tbl_llm"}),
           "FEISHU_ADMIN_OPEN_IDS": '["ou_admin"]', "FEISHU_MAILBOX_OWNER_OPEN_ID": "ou_owner",
           "FEISHU_TABLE_SCHEMA_PATH": str(schema_path), "FEISHU_MAILBOX_START_DATE": "2026-11-01",
           "FEISHU_APP_TOKEN": "base_test", "FEISHU_MAILBOX_CONNECTION_ID": "rec_mail",
           "FEISHU_LLM_ENCRYPTION_KEY": "invalid-key"}

    poller = worker.build_poller(
        env, redis_client=runtime.redis, lease=SimpleNamespace(renew=_no_op),
        intake_factory=lambda *args, **kwargs: captured.update(kwargs) or Intake(),
    )

    assert poller.password_reader() == "test-only-secret"
    with pytest.raises(Exception, match="FEISHU_LLM_ENCRYPTION_KEY"):
        captured["job_analyzer"]({"title": "模糊岗位"})


def test_credential_files_and_redis_database_scope_fail_closed(tmp_path):
    config = tmp_path / "unsafe.json"
    config.write_text("{}")
    config.chmod(0o644)
    with pytest.raises(worker.MailboxError):
        worker._restricted_file(str(config))
    config.chmod(0o600)
    link = tmp_path / "link.json"
    link.symlink_to(config)
    with pytest.raises(worker.MailboxError):
        worker._restricted_file(str(link))
    worker._redis_database("redis://localhost:6379/3", 3)
    worker._redis_database("redis://localhost:6379/0", 0)
    with pytest.raises(worker.MailboxError):
        worker._redis_database("redis://localhost:6379/3?db=0", 3)
    with pytest.raises(worker.MailboxError):
        worker._redis_database("redis://localhost:6379/0", 3)


@pytest.mark.parametrize("env,expected", [({}, 300), ({"EMAIL_SYNC_INTERVAL_SECONDS": "120"}, 120),
    ({"EMAIL_SYNC_INTERVAL_SECONDS": "120", "FEISHU_MAILBOX_INTERVAL_SECONDS": "45"}, 45),
    ({"FEISHU_MAILBOX_INTERVAL_SECONDS": "0"}, 0), ({"EMAIL_SYNC_INTERVAL_SECONDS": "-1"}, -1)])
def test_mailbox_interval_inherits_hr_setting_and_explicit_disable(env, expected):
    assert worker.mailbox_interval(env) == expected


def mailbox_environment(tmp_path, *, count=2):
    connections = []
    for i in range(count):
        config, key = tmp_path / f"mail-{i}.json", tmp_path / f"mail-{i}.key"
        config.write_text(json.dumps({"legacy_account_id": f"old-{i}", "email": f"hr{i}@example.com",
            "legacy_handoff_verified": True, "password_encrypted": "encrypted-test-only",
            "imap_host": "imap.example.com", "imap_port": 993, "imap_ssl": True,
            "folder": "INBOX", "sender_allowlist": ["cv@service.bosszhipin.com"]}))
        key.write_text("test-only-not-a-real-key")
        config.chmod(0o600)
        key.chmod(0o600)
        connections.append({"connection_id": f"rec_mail{i}", "owner_open_id": f"ou_owner{i}",
                            "start_date": "2026-11-01", "config_file": str(config), "key_file": str(key)})
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"connections": connections}))
    manifest.chmod(0o600)
    return {"FEISHU_MAILBOX_MANIFEST_FILE": str(manifest), "FEISHU_APP_ID": "cli_test"}, connections


def test_controlled_manifest_overrides_only_connection_fields_and_keeps_single_env(tmp_path):
    env, connections = mailbox_environment(tmp_path)
    env["FEISHU_ADMIN_OPEN_IDS"] = '["ou_admin"]'
    resolved = worker.mailbox_environments(env)
    assert [item["FEISHU_MAILBOX_CONNECTION_ID"] for item in resolved] == ["rec_mail0", "rec_mail1"]
    assert resolved[1]["FEISHU_MAILBOX_OWNER_OPEN_ID"] == "ou_owner1"
    assert resolved[1]["FEISHU_MAILBOX_CONFIG_FILE"] == connections[1]["config_file"]
    assert all(item["FEISHU_ADMIN_OPEN_IDS"] == '["ou_admin"]' for item in resolved)
    single = {key: value for key, value in resolved[0].items() if key != "FEISHU_MAILBOX_MANIFEST_FILE"}
    assert worker.mailbox_environments(single) == [single]


def test_http_manifest_discovery_never_reads_credential_files(tmp_path):
    env, connections = mailbox_environment(tmp_path)
    Path(connections[0]["config_file"]).unlink()
    Path(connections[0]["key_file"]).unlink()
    assert worker.mailbox_environments(env)[0]["FEISHU_MAILBOX_CONNECTION_ID"] == "rec_mail0"


@pytest.mark.parametrize("duplicate", ["connection_id", "legacy_account_id", "email"])
def test_manifest_rejects_duplicate_connections_or_old_accounts_before_any_lock(tmp_path, duplicate):
    env, connections = mailbox_environment(tmp_path)
    if duplicate == "connection_id":
        connections[1][duplicate] = connections[0][duplicate]
        Path(env["FEISHU_MAILBOX_MANIFEST_FILE"]).write_text(json.dumps({"connections": connections}))
    else:
        first, second = (Path(item["config_file"]) for item in connections)
        config, original = json.loads(second.read_text()), json.loads(first.read_text())
        config[duplicate] = original[duplicate].upper() if duplicate == "email" else original[duplicate]
        second.write_text(json.dumps(config))
    with pytest.raises(worker.MailboxError, match="重复"):
        worker.MailboxScheduler(env, redis_client=MemoryRedis(), legacy_redis=MemoryRedis())


@pytest.mark.parametrize("change", ["permissions", "empty", "extra", "bad_owner", "bad_date"])
def test_manifest_rejects_unsafe_or_ambiguous_authorization(tmp_path, change):
    env, connections = mailbox_environment(tmp_path)
    manifest = Path(env["FEISHU_MAILBOX_MANIFEST_FILE"])
    if change == "permissions":
        manifest.chmod(0o644)
    elif change == "empty":
        manifest.write_text('{"connections": []}')
    else:
        if change == "extra":
            connections[0]["sender_allowlist"] = []
        elif change == "bad_owner":
            connections[0]["owner_open_id"] = "someone"
        else:
            connections[0]["start_date"] = "2026-99-99"
        manifest.write_text(json.dumps({"connections": connections}))
    with pytest.raises(worker.MailboxError):
        worker.mailbox_environments(env)


@pytest.mark.parametrize("setting", ["停用", "", None])
def test_live_base_auto_disable_prevents_fetch_and_pending_notifications(poller, setting):
    poller.client.connection["自动拉取设置"] = setting
    poller.outbox.enqueue("pending", ["ou_owner"], "等待发送")
    with pytest.raises(worker.MailboxError):
        poller.poll_once()
    assert not poller.fetch_calls and not poller.client.sent


@pytest.mark.parametrize("setting", ["启用", "只展示", "每5分钟拉取"])
def test_authorized_legacy_display_setting_keeps_existing_polling(poller, setting):
    poller.client.connection["自动拉取设置"] = setting
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    poller.poll_once()
    assert len(poller.fetch_calls) == 1


@pytest.mark.parametrize("allowed,role", [(False, "招聘专员"), (True, "面试官"), (False, "招聘管理员")])
def test_manual_requester_revocation_is_rechecked_before_mailbox_fetch(poller, allowed, role):
    poller.roles["ou_delegate"] = role
    poller.client.connection["允许代理人员"] = [{"id": "ou_delegate"}] if allowed else []
    poller.pending.append(fetch_result([], last_uid=0, max_uid=0))
    with pytest.raises(worker.MailboxError):
        poller.poll_once(requester_id="ou_delegate")
    assert not poller.fetch_calls


@pytest.mark.parametrize("role", ["招聘专员", "面试官", "管理层查看"])
def test_manual_owner_and_current_authorized_delegate_can_fetch(poller, role):
    poller.roles["ou_owner"] = role
    poller.client.connection["自动拉取设置"] = "停用"
    poller.roles["ou_delegate"] = "招聘专员"
    poller.client.connection["允许代理人员"] = [{"id": "ou_delegate"}, {"id": "ou_other"}]
    poller.pending.extend([fetch_result([], last_uid=0, max_uid=0), fetch_result([], last_uid=0, max_uid=0)])
    poller.poll_once(requester_id="ou_owner")
    poller.poll_once(requester_id="ou_delegate")
    assert len(poller.fetch_calls) == 2


def test_released_old_lease_cannot_be_renewed_again():
    lease = worker.LegacyAccountLease(MemoryRedis(), "old-id")
    lease.acquire()
    lease.release()
    assert lease.lost.is_set()
    with pytest.raises(worker.MailboxError):
        lease.renew()


def scheduler_fixture(tmp_path, monkeypatch, *, interval="300"):
    env, connections = mailbox_environment(tmp_path)
    env["EMAIL_SYNC_INTERVAL_SECONDS"] = interval
    redis, old_redis, events = MemoryRedis(), MemoryRedis(), []
    pollers = {}

    def build(env, *, redis_client, lease):
        connection = env["FEISHU_MAILBOX_CONNECTION_ID"]

        def poll(*, requester_id=None):
            lease.renew()
            events.append(connection)
            poller.requester_ids.append(requester_id)
            poller.callback()

        poller = SimpleNamespace(connection_id=connection, redis=redis_client,
            table_ids={"邮箱连接": "tbl_mailboxes"},
            prefix="feishu:mailbox:" + hashlib.sha256(f"cli_test:{connection}".encode()).hexdigest()[:24],
            legacy_account_id=f"old-{connection[-1]}", callback=_no_op, requester_ids=[],
            poll_once=poll, client=SimpleNamespace(close=_no_op,
                get_record=lambda *_: {"fields": {"自动拉取设置": "启用"}}))
        pollers[connection] = poller
        return poller

    monkeypatch.setattr(worker, "build_poller", build)
    scheduler = worker.MailboxScheduler(env, redis_client=redis, legacy_redis=old_redis)
    return SimpleNamespace(scheduler=scheduler, redis=redis, old_redis=old_redis, events=events, pollers=pollers)


def enqueue_job(fixture, connection="rec_mail0", job="job1"):
    prefix = "feishu:mailbox:" + hashlib.sha256(f"cli_test:{connection}".encode()).hexdigest()[:24]
    key = f"{prefix}:poll-request"
    fixture.redis.set(key, job, nx=True)
    fixture.redis.set(f"feishu:mailbox:job:{job}", json.dumps({"state": "queued", "connection_id": connection,
                      "open_id": "ou_owner0", "created_at": "2026-11-29T00:00:00Z"}))
    return key


def test_multi_mailbox_schedule_is_serial_isolates_errors_and_keeps_all_old_locks(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch)
    f.scheduler.tick(now=0)
    assert f.events == ["rec_mail0", "rec_mail1"]

    def fail():
        raise RuntimeError("must-not-appear-in-status")

    f.pollers["rec_mail0"].callback = fail
    f.scheduler.tick(now=299)
    assert len(f.events) == 2
    f.scheduler.tick(now=300)
    assert f.events == ["rec_mail0", "rec_mail1", "rec_mail0", "rec_mail1"]
    f.scheduler.renew_leases()
    assert all(lock.held for lock in f.old_redis.locks.values())
    f.scheduler.close()
    assert not any(lock.held for lock in f.old_redis.locks.values())


def test_scheduler_continues_only_successful_history_then_restores_interval(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch)
    f.scheduler.tick(now=0)
    first = f.pollers["rec_mail0"]
    first.history_pending = True
    f.scheduler.tick(now=300)
    assert f.scheduler.entries[0]["next_due"] == 300
    assert f.scheduler.entries[1]["next_due"] == 600
    f.scheduler.tick(now=301)
    assert f.events[-1] == "rec_mail0"
    first.callback = lambda: setattr(first, "history_pending", False)
    f.scheduler.tick(now=302)
    assert f.scheduler.entries[0]["next_due"] == 602
    count = len(f.events)
    f.scheduler.tick(now=303)
    assert len(f.events) == count


def test_scheduler_history_failure_and_disabled_auto_keep_normal_schedule(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch)
    f.scheduler.tick(now=0)
    first = f.pollers["rec_mail0"]
    first.history_pending = True

    def fail():
        raise RuntimeError("batch failed")

    first.callback = fail
    f.scheduler.tick(now=300)
    assert f.scheduler.entries[0]["next_due"] == 600
    f.scheduler.tick(now=301)
    assert len(f.events) == 4
    first.client.get_record = lambda *_: {"fields": {"自动拉取设置": "停用"}}
    f.scheduler.tick(now=600)
    assert f.events.count("rec_mail0") == 2


def test_busy_old_account_retries_later_without_blocking_other_mailbox(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch)
    old_lock = f.old_redis.lock("shiguang-hr:lock:email-sync:account:old-0")
    old_lock.acquire()
    f.scheduler.tick(now=0)
    assert f.events == ["rec_mail1"]
    old_lock.release()
    f.scheduler.tick(now=300)
    assert f.events == ["rec_mail1", "rec_mail0", "rec_mail1"]


def test_lost_account_lease_stops_only_that_connection_without_reacquiring(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch)
    f.scheduler.tick(now=0)
    f.old_redis.locks["shiguang-hr:lock:email-sync:account:old-0"].held = False
    f.scheduler.renew_leases()
    f.scheduler.tick(now=300)
    assert f.events == ["rec_mail0", "rec_mail1", "rec_mail1"]


def test_manual_job_coalesces_with_due_poll_and_stays_busy_until_completion(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch)
    request_key = enqueue_job(f)
    f.scheduler.tick(now=0)
    assert f.events == ["rec_mail0", "rec_mail1"]
    result = json.loads(f.redis.get("feishu:mailbox:job:job1"))
    assert result["state"] == "success" and "updated_at" in result
    assert f.pollers["rec_mail0"].requester_ids == ["ou_owner0"]
    assert f.redis.get(request_key) is None

    def check_running():
        state = json.loads(f.redis.get("feishu:mailbox:job:job2"))
        assert state["state"] == "running"
        assert f.redis.ttls["feishu:mailbox:job:job2"] is None
        assert not f.redis.set(request_key, "other-job", nx=True)

    f.pollers["rec_mail0"].callback = check_running
    enqueue_job(f, job="job2")
    f.scheduler.tick(now=1)
    assert f.events == ["rec_mail0", "rec_mail1", "rec_mail0"]
    assert json.loads(f.redis.get("feishu:mailbox:job:job2"))["state"] == "success"
    assert f.redis.ttls["feishu:mailbox:job:job2"] == 604800


def test_zero_interval_disables_only_automatic_polls_and_manual_failure_is_safe(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch, interval="0")
    f.scheduler.tick(now=0)
    assert not f.events
    enqueue_job(f)

    def fail():
        raise RuntimeError("sensitive-mailbox-secret")

    f.pollers["rec_mail0"].callback = fail
    f.scheduler.tick(now=1)
    result = json.loads(f.redis.get("feishu:mailbox:job:job1"))
    assert f.events == ["rec_mail0"] and result["state"] == "failed"
    assert "sensitive-mailbox-secret" not in json.dumps(result) and result["error"]


def test_restart_does_not_repeat_running_manual_job_and_never_touches_other_connections(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch, interval="0")
    request = enqueue_job(f)
    raw = json.loads(f.redis.get("feishu:mailbox:job:job1"))
    raw["state"] = "running"
    f.redis.set("feishu:mailbox:job:job1", json.dumps(raw))
    foreign_request = enqueue_job(f, connection="rec_foreign", job="foreign")
    f.scheduler.tick(now=0)
    assert not f.events
    assert json.loads(f.redis.get("feishu:mailbox:job:job1"))["state"] == "failed"
    assert f.redis.get(request) is None
    assert f.redis.get(foreign_request) == "foreign"


def test_manual_job_does_not_report_success_for_unconfirmed_intake(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch, interval="0")
    f.scheduler.tick(now=0)
    f.pollers["rec_mail0"].poll_once = lambda **kwargs: False
    enqueue_job(f)
    f.scheduler.tick(now=1)
    assert json.loads(f.redis.get("feishu:mailbox:job:job1"))["state"] == "failed"


def test_manual_finish_does_not_delete_newer_request_marker(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch, interval="0")
    f.scheduler.tick(now=0)
    request = enqueue_job(f)
    f.pollers["rec_mail0"].callback = lambda: f.redis.set(request, "newer-job")
    f.scheduler.tick(now=1)
    assert json.loads(f.redis.get("feishu:mailbox:job:job1"))["state"] == "success"
    assert f.redis.get(request) == "newer-job"


def test_mismatched_manual_job_never_fetches_or_overwrites_foreign_job(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch, interval="0")
    enqueue_job(f)
    raw = json.loads(f.redis.get("feishu:mailbox:job:job1"))
    raw["connection_id"] = "rec_foreign"
    f.redis.set("feishu:mailbox:job:job1", json.dumps(raw))
    f.scheduler.tick(now=0)
    assert not f.events
    assert json.loads(f.redis.get("feishu:mailbox:job:job1")) == raw


@pytest.mark.parametrize("invalid", ["missing", "malformed", "foreign"])
def test_invalid_manual_request_does_not_block_due_automatic_poll(tmp_path, monkeypatch, invalid):
    f = scheduler_fixture(tmp_path, monkeypatch)
    request = enqueue_job(f)
    job_key = "feishu:mailbox:job:job1"
    if invalid == "missing":
        f.redis.delete(job_key)
    elif invalid == "malformed":
        f.redis.set(job_key, "not-json")
    else:
        record = json.loads(f.redis.get(job_key))
        record["connection_id"] = "rec_foreign"
        f.redis.set(job_key, json.dumps(record))
    original = f.redis.get(job_key)

    f.scheduler.tick(now=0)

    assert f.events == ["rec_mail0", "rec_mail1"]
    assert f.pollers["rec_mail0"].requester_ids == [None]
    assert f.redis.get(request) == "job1" and f.redis.get(job_key) == original


@pytest.mark.parametrize("after_apply", [False, True])
@pytest.mark.parametrize("restore_running", [False, True])
def test_terminal_finish_failure_leaves_both_states_before_or_after_atomic_commit(
        tmp_path, monkeypatch, after_apply, restore_running):
    f = scheduler_fixture(tmp_path, monkeypatch, interval="0")
    request = enqueue_job(f)
    if restore_running:
        record = json.loads(f.redis.get("feishu:mailbox:job:job1"))
        record["state"] = "running"
        f.redis.set("feishu:mailbox:job:job1", json.dumps(record))
    original = f.redis.eval

    def failing_eval(script, count, *args):
        if script == worker._FINISH_MAILBOX_JOB:
            if after_apply:
                original(script, count, *args)
            raise ConnectionError("offline simulated response loss")
        return original(script, count, *args)

    monkeypatch.setattr(f.redis, "eval", failing_eval)
    f.scheduler.tick(now=0)
    record = json.loads(f.redis.get("feishu:mailbox:job:job1"))
    if after_apply:
        assert record["state"] == ("failed" if restore_running else "success")
        assert f.redis.ttls["feishu:mailbox:job:job1"] == 604800
        assert f.redis.get(request) is None
    else:
        assert record["state"] == "running"
        assert f.redis.ttls["feishu:mailbox:job:job1"] is None
        assert f.redis.get(request) == "job1"


def test_finish_record_compare_does_not_overwrite_replaced_job(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch, interval="0")
    f.scheduler.tick(now=0)
    request = enqueue_job(f)
    replacement = {"state": "queued", "connection_id": "rec_mail1", "open_id": "ou_owner1",
                   "created_at": "2026-11-29T01:00:00Z"}
    f.pollers["rec_mail0"].callback = lambda: f.redis.set(
        "feishu:mailbox:job:job1", json.dumps(replacement))
    f.scheduler.tick(now=1)
    assert json.loads(f.redis.get("feishu:mailbox:job:job1")) == replacement
    assert f.redis.get(request) == "job1"


def test_finish_without_request_marker_can_still_persist_same_job_terminal_state(tmp_path, monkeypatch):
    f = scheduler_fixture(tmp_path, monkeypatch, interval="0")
    f.scheduler.tick(now=0)
    request = enqueue_job(f)
    f.pollers["rec_mail0"].callback = lambda: f.redis.delete(request)
    f.scheduler.tick(now=1)
    assert json.loads(f.redis.get("feishu:mailbox:job:job1"))["state"] == "success"
    assert f.redis.ttls["feishu:mailbox:job:job1"] == 604800
