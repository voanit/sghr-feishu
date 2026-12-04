"""仅离线验证队列，不加载 Celery/app.config，不连接飞书或真实 Redis。"""
from __future__ import annotations

import copy
import importlib.util
import io
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from redis.exceptions import ConnectionError, ResponseError

from app.integrations.feishu import FeishuError

# 按文件加载，防止 app.workers.__init__ 引导现有邮箱/Celery 配置。
_spec = importlib.util.spec_from_file_location(
    "feishu_bot_worker_test", Path(__file__).parents[1] / "app/workers/feishu_bot.py"
)
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)


def event(event_id: str = "ev_1", message_id: str = "om_1") -> dict:
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id,
            "event_type": "im.message.receive_v1",
            "tenant_key": "tenant_test",
            "app_id": "cli_test",
        },
        "event": {
            "sender": {
                "tenant_key": "tenant_test",
                "sender_type": "user",
                "sender_id": {"open_id": "ou_test"},
            },
            "message": {
                "message_id": message_id,
                "chat_id": "oc_test",
                "chat_type": "p2p",
                "message_type": "text",
                "content": '{"text":"帮助"}',
                "mentions": [],
            },
        },
    }


class FakeRedis:
    """只模拟本队列用到的原子命令；不引入额外测试依赖。"""

    def __init__(self) -> None:
        self.values = {}
        self.streams = {}
        self.pending = {}
        self.delivered = set()
        self.group = False
        self.available = True
        self.sequence = 0

    def ping(self):
        if not self.available:
            raise ConnectionError("redis://private-password@invalid")
        return True

    def xgroup_create(self, stream, group, *, id, mkstream):
        if self.group:
            raise ResponseError("BUSYGROUP Consumer Group name already exists")
        self.group = True
        self.streams.setdefault(stream, {})

    def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    def eval(self, script, numkeys, *args):
        self.ping()
        if script == worker._ENQUEUE:
            stream, event_key, message_key, payload, ttl = args
            if event_key in self.values or message_key in self.values:
                return 0
            self.sequence += 1
            self.streams[stream][f"{self.sequence}-0"] = {"payload": payload}
            self.values[event_key] = self.values[message_key] = "queued"
            return 1
        key, token, *rest = args
        if self.values.get(key) != token:
            return 0
        if script == worker._RELEASE:
            del self.values[key]
        return 1

    def xreadgroup(self, group, consumer, streams, *, count, block=None):
        self.ping()
        stream, cursor = next(iter(streams.items()))
        entries = self.streams[stream]
        if cursor == "0":
            candidates = [key for key in entries if self.pending.get(key) == consumer]
        else:
            candidates = [key for key in entries if key not in self.delivered]
        if not candidates:
            return []
        entry_id = candidates[0]
        self.delivered.add(entry_id)
        self.pending[entry_id] = consumer
        return [(stream, [(entry_id, entries[entry_id])])]

    def pipeline(self, *, transaction):
        self.commands = []
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def xack(self, stream, group, entry_id):
        self.commands.append(("ack", entry_id))

    def hincrby(self, key, field, amount):
        self.ping()
        values = self.values.setdefault(key, {})
        values[field] = values.get(field, 0) + amount
        return values[field]

    def hgetall(self, key):
        self.ping()
        return dict(self.values.get(key, {}))

    def hset(self, key, *, mapping):
        self.ping()
        self.values.setdefault(key, {}).update(mapping)

    def xadd(self, stream, fields):
        self.commands.append(("add", stream, fields))

    def delete(self, key):
        self.commands.append(("delete-key", key))

    def xdel(self, stream, entry_id):
        self.commands.append(("delete", stream, entry_id))

    def execute(self):
        self.ping()
        for command in self.commands:
            if command[0] == "ack":
                self.pending.pop(command[1])
            elif command[0] == "delete":
                del self.streams[command[1]][command[2]]
            elif command[0] == "delete-key":
                self.values.pop(command[1], None)
            else:
                self.sequence += 1
                self.streams.setdefault(command[1], {})[f"{self.sequence}-0"] = command[2]


def prepared_queue():
    redis = FakeRedis()
    queue = worker.MessageQueue(redis, "cli_test")
    queue.prepare()
    return queue, redis


def test_callback_enqueues_without_business_and_deduplicates_both_ids():
    queue, redis = prepared_queue()
    handler = worker.make_event_handler(queue, json.dumps)
    handler(event())
    handler(event())
    handler(event(event_id="ev_replayed"))
    handler(event(message_id="om_duplicate_event"))
    assert len(redis.streams[queue.stream]) == 1
    assert redis.pending == {}
    handled = []
    assert worker.consume_once(queue, SimpleNamespace(handle_message=handled.append))
    assert handled == [event()]
    assert redis.pending == {}
    assert redis.streams[queue.stream] == {}
    assert not worker.consume_once(queue, SimpleNamespace(handle_message=handled.append))


@pytest.mark.parametrize("change", ["schema", "event_type", "sender", "message_id", "content"])
def test_callback_ignores_non_message_and_malformed_events(change):
    queue, redis = prepared_queue()
    payload = event()
    if change == "schema":
        payload["schema"] = "1.0"
    elif change == "event_type":
        payload["header"]["event_type"] = "im.message.message_read_v1"
    elif change == "sender":
        payload["event"]["sender"]["sender_type"] = "app"
    elif change == "message_id":
        del payload["event"]["message"]["message_id"]
    else:
        payload["event"]["message"]["content"] = None
    worker.make_event_handler(queue, json.dumps)(payload)
    assert redis.streams[queue.stream] == {}


def test_enqueue_failure_is_sanitized_and_does_not_ack_or_deduplicate(caplog):
    queue, redis = prepared_queue()
    payload = event()
    payload["event"]["message"]["content"] = '{"text":"private-user-text"}'
    redis.available = False
    with pytest.raises(RuntimeError, match="^feishu event enqueue failed$"):
        worker.make_event_handler(queue, json.dumps)(payload)
    assert "private-user-text" not in caplog.text
    assert "private-password" not in caplog.text
    redis.available = True
    assert queue.enqueue(payload)


def test_failed_business_remains_pending_and_recovers_before_new_message():
    queue, redis = prepared_queue()
    queue.enqueue(event())
    second = event("ev_2", "om_2")
    queue.enqueue(second)

    def fail(_payload):
        raise ConnectionError("fake transient business error")

    with pytest.raises(ConnectionError, match="transient"):
        worker.consume_once(queue, SimpleNamespace(handle_message=fail))
    assert list(redis.pending) == ["1-0"]
    # 模拟进程退出释放租约，Redis 的 pending 与消息正文仍保留。
    queue.release()
    restarted = worker.MessageQueue(redis, "cli_test")
    restarted.prepare()
    handled = []
    runtime = SimpleNamespace(handle_message=lambda payload: handled.append(copy.deepcopy(payload)))
    assert worker.consume_once(restarted, runtime)
    assert worker.consume_once(restarted, runtime)
    assert handled == [event(), second]
    assert redis.pending == {}


def test_only_one_process_can_consume_and_old_owner_cannot_release_new_lease():
    queue, redis = prepared_queue()
    another = worker.MessageQueue(redis, "cli_test")
    with pytest.raises(RuntimeError, match="already running"):
        another.prepare()
    assert queue.renew()
    redis.values[queue.lease_key] = "new-process-token"
    assert not queue.renew()
    queue.release()
    assert redis.values[queue.lease_key] == "new-process-token"


def test_permanent_reply_failure_is_quarantined_and_next_message_is_processed(caplog):
    queue, redis = prepared_queue()
    first = event()
    first["event"]["message"]["content"] = '{"text":"private-user-text"}'
    queue.enqueue(first)
    queue.enqueue(event("ev_2", "om_2"))
    calls = []

    def handle(payload):
        message_id = payload["event"]["message"]["message_id"]
        calls.append(message_id)
        if message_id == "om_1":
            raise FeishuError("private-response-text", code=230011, http_status=400)

    runtime = SimpleNamespace(handle_message=handle)
    assert worker.consume_once(queue, runtime)
    assert worker.consume_once(queue, runtime)
    assert calls == ["om_1", "om_2"]
    assert redis.pending == {}
    dead = list(redis.streams[queue.quarantine_stream].values())
    assert len(dead) == 1
    assert json.loads(dead[0]["payload"]) == first
    assert dead[0]["error_type"] == "FeishuError"
    assert dead[0]["error_code"] == "230011"
    assert dead[0]["http_status"] == "400"
    assert dead[0]["receipt_key"] == "shiguang-hr:feishu:cli_test:write:om_1"
    assert "private-response-text" not in json.dumps(dead)
    assert "private-user-text" not in caplog.text
    assert "private-response-text" not in caplog.text


@pytest.mark.parametrize("error", [
    FeishuError("unsafe-timeout-text", outcome_unknown=True),
    RuntimeError("unsafe-unclassified-text"),
])
def test_unknown_or_unclassified_failure_never_reexecutes_business(error):
    queue, redis = prepared_queue()
    queue.enqueue(event())
    receipt_key = "shiguang-hr:feishu:cli_test:write:om_1"
    pending_key = "shiguang-hr:feishu:cli_test:pending:recTask"
    redis.values[receipt_key] = redis.values[pending_key] = "retained-business-receipt"
    calls = []

    def handle(payload):
        calls.append(payload)
        raise error

    assert worker.consume_once(queue, SimpleNamespace(handle_message=handle))
    assert not worker.consume_once(queue, SimpleNamespace(handle_message=handle))
    assert len(calls) == 1
    dead = list(redis.streams[queue.quarantine_stream].values())
    assert dead[0]["attempts"] == "1"
    assert dead[0]["outcome_unknown"] == "true"
    assert "unsafe-" not in json.dumps(dead)
    assert redis.values[receipt_key] == redis.values[pending_key] == "retained-business-receipt"


@pytest.mark.parametrize("error", [
    ConnectionError("unsafe-redis-url"),
    FeishuError("unsafe-rate-limit-response", http_status=429),
])
def test_transient_failure_has_bounded_attempts_across_process_restart(error):
    queue, redis = prepared_queue()
    queue.enqueue(event())
    queue.enqueue(event("ev_2", "om_2"))
    calls = []

    def handle(payload):
        message_id = payload["event"]["message"]["message_id"]
        calls.append(message_id)
        if message_id == "om_1":
            raise error

    runtime = SimpleNamespace(handle_message=handle)
    for _ in range(2):
        with pytest.raises(type(error)):
            worker.consume_once(queue, runtime)
        queue.release()
        queue = worker.MessageQueue(redis, "cli_test")
        queue.prepare()
    assert worker.consume_once(queue, runtime)
    assert worker.consume_once(queue, runtime)
    assert calls == ["om_1", "om_1", "om_1", "om_2"]
    dead = list(redis.streams[queue.quarantine_stream].values())
    assert len(dead) == 1
    assert dead[0]["attempts"] == "3"


def test_redis_failure_after_unknown_outcome_never_reexecutes_after_restart():
    queue, redis = prepared_queue()
    queue.enqueue(event())
    calls = []

    def handle(payload):
        calls.append(payload)
        redis.available = False
        raise FeishuError("unsafe-request", outcome_unknown=True)

    runtime = SimpleNamespace(handle_message=handle)
    with pytest.raises(ConnectionError):
        worker.consume_once(queue, runtime)
    redis.available = True
    queue.release()
    queue = worker.MessageQueue(redis, "cli_test")
    queue.prepare()
    assert worker.consume_once(queue, runtime)
    assert len(calls) == 1
    dead = list(redis.streams[queue.quarantine_stream].values())
    assert dead[0]["error_type"] == "InterruptedProcessing"
    assert dead[0]["receipt_key"] == "shiguang-hr:feishu:cli_test:write:om_1"


def test_quarantine_transaction_failure_does_not_repeat_business(monkeypatch):
    queue, redis = prepared_queue()
    queue.enqueue(event())
    calls = []

    def handle(payload):
        calls.append(payload)
        raise FeishuError("unsafe-reply", code=230011, http_status=400)

    original = redis.execute

    def fail_quarantine():
        raise ConnectionError("unsafe-redis-url")

    monkeypatch.setattr(redis, "execute", fail_quarantine)
    runtime = SimpleNamespace(handle_message=handle)
    with pytest.raises(ConnectionError):
        worker.consume_once(queue, runtime)
    assert redis.pending
    assert queue.quarantine_stream not in redis.streams
    monkeypatch.setattr(redis, "execute", original)
    assert worker.consume_once(queue, runtime)
    assert len(calls) == 1
    assert redis.pending == {}
    dead = list(redis.streams[queue.quarantine_stream].values())
    assert dead[0]["error_code"] == "230011"


def test_logging_filters_dependency_children_and_preserves_worker_logs(monkeypatch):
    output = io.StringIO()
    root = logging.getLogger()
    root_handler = logging.StreamHandler(output)
    sdk_handler = logging.StreamHandler(output)
    sdk = logging.getLogger("Lark")
    monkeypatch.setattr(root, "handlers", [root_handler])
    monkeypatch.setattr(sdk, "handlers", [sdk_handler])
    monkeypatch.setattr(root, "level", logging.INFO)
    monkeypatch.setattr(sdk, "disabled", True)
    worker.configure_logging()
    logging.getLogger("Lark.websocket").warning("unsafe-sdk-ticket")
    logging.getLogger("httpx.connection").warning("unsafe-http-body")
    logging.getLogger("websockets.client").warning("unsafe-websocket-ticket")
    worker.logger.info("safe-worker-summary")
    assert "safe-worker-summary" in output.getvalue()
    assert "unsafe-" not in output.getvalue()
