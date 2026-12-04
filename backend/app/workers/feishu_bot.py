"""飞书长连接独立进程：回调只持久入队，单消费者恢复并处理未确认消息。

直接执行本文件，避免导入 workers/__init__.py 时启动 Celery 配置依赖。
业务鉴权、消息回复及业务幂等由 feishu_recruitment 服务负责。
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from redis import Redis
from redis.exceptions import RedisError, ResponseError

from app.integrations.feishu import FeishuError

logger = logging.getLogger("feishu_bot")
_WORKER_LOG_FILTER = logging.Filter("feishu_bot")

# 同一条平台消息可能收到多个 event_id，两种标识与入队操作必须同时生效。
_ENQUEUE = """
if redis.call('EXISTS', KEYS[2]) == 1 or redis.call('EXISTS', KEYS[3]) == 1 then
    return 0
end
redis.call('XADD', KEYS[1], '*', 'payload', ARGV[1])
redis.call('SET', KEYS[2], 'queued', 'EX', ARGV[2])
redis.call('SET', KEYS[3], 'queued', 'EX', ARGV[2])
return 1
"""
_RENEW = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('EXPIRE', KEYS[1], ARGV[2])
"""
_RELEASE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('DEL', KEYS[1])
"""


def is_message_event(payload: Any) -> bool:
    """只把官方 schema 2.0 的用户消息交给业务服务，其他事件不占用队列。"""
    if not isinstance(payload, dict) or payload.get("schema") != "2.0":
        return False
    header = payload.get("header")
    event = payload.get("event")
    if not isinstance(header, dict) or not isinstance(event, dict):
        return False
    if header.get("event_type") != "im.message.receive_v1":
        return False
    sender = event.get("sender")
    message = event.get("message")
    if not isinstance(sender, dict) or not isinstance(message, dict):
        return False
    sender_id = sender.get("sender_id")
    if sender.get("sender_type") != "user" or not isinstance(sender_id, dict):
        return False
    required = (
        header.get("event_id"),
        sender_id.get("open_id"),
        message.get("message_id"),
        message.get("chat_id"),
        message.get("chat_type"),
        message.get("message_type"),
    )
    return all(isinstance(value, str) and value for value in required) and isinstance(
        message.get("content"), str
    )


class MessageQueue:
    """Redis Streams 保留 pending，固定 consumer 配合租约保证整应用串行消费。"""

    group = "recruitment"
    consumer = "serial"
    lease_seconds = 45
    dedup_seconds = 7 * 24 * 60 * 60
    max_attempts = 3

    def __init__(self, redis_client: Redis, app_id: str) -> None:
        self.redis = redis_client
        self.app_id = app_id
        self.prefix = f"feishu:bot:{app_id}"
        self.stream = f"{self.prefix}:messages"
        self.quarantine_stream = f"{self.prefix}:quarantine"
        self.lease_key = f"{self.prefix}:consumer-lease"
        self.lease_token = uuid.uuid4().hex

    def prepare(self) -> None:
        self.redis.ping()
        try:
            self.redis.xgroup_create(self.stream, self.group, id="0", mkstream=True)
        except ResponseError as exc:
            if not str(exc).startswith("BUSYGROUP"):
                raise
        if not self.redis.set(
            self.lease_key, self.lease_token, nx=True, ex=self.lease_seconds
        ):
            raise RuntimeError("feishu consumer already running")

    def enqueue(self, payload: dict) -> bool:
        header = payload["header"]
        message = payload["event"]["message"]
        return bool(
            self.redis.eval(
                _ENQUEUE,
                3,
                self.stream,
                f"{self.prefix}:event:{header['event_id']}",
                f"{self.prefix}:message:{message['message_id']}",
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                self.dedup_seconds,
            )
        )

    def next_message(self, *, block_ms: int = 1000) -> tuple[str, dict] | None:
        # 固定 consumer 的 pending 会跨进程保留；先恢复它，避免重启跳过已领取消息。
        batches = self.redis.xreadgroup(
            self.group, self.consumer, {self.stream: "0"}, count=1
        )
        if not batches or not batches[0][1]:
            batches = self.redis.xreadgroup(
                self.group,
                self.consumer,
                {self.stream: ">"},
                count=1,
                block=block_ms,
            )
        if not batches or not batches[0][1]:
            return None
        entry_id, fields = batches[0][1][0]
        payload = json.loads(fields["payload"])
        if not is_message_event(payload):
            raise ValueError("invalid queued feishu event")
        return entry_id, payload

    def acknowledge(self, entry_id: str) -> None:
        # 处理成功后一起确认并清理正文；异常时完整保留 pending 等待恢复。
        with self.redis.pipeline(transaction=True) as pipe:
            pipe.xack(self.stream, self.group, entry_id)
            pipe.xdel(self.stream, entry_id)
            pipe.delete(self._delivery_key(entry_id))
            pipe.execute()

    def _delivery_key(self, entry_id: str) -> str:
        return f"{self.prefix}:delivery:{entry_id}"

    def begin_delivery(self, entry_id: str) -> tuple[int, dict | None]:
        key = self._delivery_key(entry_id)
        prior = self.redis.hgetall(key)
        attempts = int(prior.get("attempts", "0"))
        if prior.get("state") == "quarantine":
            return attempts, prior
        if prior.get("state") == "processing" or attempts >= self.max_attempts:
            # 进程中断或故障后无法确认上次执行阶段，先隔离；绝不因重启重做未知业务写。
            return attempts, {"error_type": "InterruptedProcessing", "error_code": "",
                              "http_status": "", "outcome_unknown": "true"}
        attempts = self.redis.hincrby(key, "attempts", 1)
        self.redis.hset(key, mapping={"state": "processing"})
        return attempts, None

    def record_failure(self, entry_id: str, error: Exception, *, retry: bool) -> dict:
        # 只保留异常类别及数值错误码，原异常可能包含 URL、凭据和用户正文。
        unknown = error.outcome_unknown if isinstance(error, FeishuError) else not isinstance(error, RedisError)
        failure = {"state": "retry" if retry else "quarantine",
                   "error_type": type(error).__name__,
                   "error_code": str(error.code) if isinstance(error, FeishuError) and type(error.code) is int else "",
                   "http_status": str(error.http_status) if isinstance(error, FeishuError) and type(error.http_status) is int else "",
                   "outcome_unknown": str(unknown).lower()}
        self.redis.hset(self._delivery_key(entry_id), mapping=failure)
        return failure

    def quarantine(self, entry_id: str, payload: dict, attempts: int, failure: dict) -> None:
        """原子保留原事件与凭证引用并移出活动队列；隔离消息只供人工核对，不自动回灌。"""
        message_id = payload["event"]["message"]["message_id"]
        record = {"source_entry_id": entry_id,
                  "payload": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                  "attempts": str(attempts),
                  "receipt_key": f"shiguang-hr:feishu:{self.app_id}:write:{message_id}"}
        record.update({key: failure.get(key, "") for key in
                       ("error_type", "error_code", "http_status", "outcome_unknown")})
        with self.redis.pipeline(transaction=True) as pipe:
            pipe.xadd(self.quarantine_stream, record)
            pipe.xack(self.stream, self.group, entry_id)
            pipe.xdel(self.stream, entry_id)
            pipe.delete(self._delivery_key(entry_id))
            pipe.execute()
        logger.error("飞书消息已隔离，后续消息继续处理；需人工核对隔离队列及执行凭证")

    def renew(self) -> bool:
        return bool(
            self.redis.eval(
                _RENEW, 1, self.lease_key, self.lease_token, self.lease_seconds
            )
        )

    def release(self) -> None:
        self.redis.eval(_RELEASE, 1, self.lease_key, self.lease_token)


def make_event_handler(queue: MessageQueue, marshal: Callable[[Any], str]) -> Callable:
    def receive(event: Any) -> None:
        try:
            payload = json.loads(marshal(event))
            if is_message_event(payload):
                queue.enqueue(payload)
        except Exception:
            # SDK 收到异常才返回失败让平台重投；禁止把 Redis URL、正文或原异常写日志。
            logger.error("飞书消息持久入队失败，等待平台重投")
            raise RuntimeError("feishu event enqueue failed") from None

    return receive


def consume_once(queue: MessageQueue, runtime: Any) -> bool:
    item = queue.next_message()
    if item is None:
        return False
    entry_id, payload = item
    attempts, prior_failure = queue.begin_delivery(entry_id)
    if prior_failure is not None:
        queue.quarantine(entry_id, payload, attempts, prior_failure)
        return True
    try:
        runtime.handle_message(payload)
    except Exception as exc:
        # 仅已知可恢复且没有未知飞书写结果的失败允许有界重试；永久/未知失败立即隔离。
        transient = isinstance(exc, RedisError) or (
            isinstance(exc, FeishuError) and not exc.outcome_unknown and exc.http_status == 429
        )
        retry = transient and attempts < queue.max_attempts
        failure = queue.record_failure(entry_id, exc, retry=retry)
        if retry:
            raise
        queue.quarantine(entry_id, payload, attempts, failure)
        return True
    queue.acknowledge(entry_id)
    return True


def consume_messages(queue: MessageQueue, runtime: Any, stop: threading.Event) -> None:
    retry_delay = 1
    while not stop.is_set():
        try:
            consume_once(queue, runtime)
            retry_delay = 1
        except Exception:
            # Redis 不可用时保留 pending；单条业务失败由 consume_once 有界重试或隔离。
            logger.error("飞书消息处理失败，保留待处理消息并重试")
            stop.wait(retry_delay)
            retry_delay = min(retry_delay * 2, 30)


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ValueError(f"missing {name}")
    return value


def configure_logging() -> None:
    """在输出 handler 处仅放行本模块；父 logger 的 disabled 无法拦截子 logger 冒泡。"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    all_loggers = [logging.getLogger(), *[
        item for item in logging.Logger.manager.loggerDict.values()
        if isinstance(item, logging.Logger)
    ]]
    for current in all_loggers:
        for handler in current.handlers:
            handler.addFilter(_WORKER_LOG_FILTER)
    # SDK INFO 会输出带票据的连接 URL，DEBUG 会输出完整消息；禁用其自带输出。
    for name in ("Lark", "httpx", "httpcore", "websockets"):
        logging.getLogger(name).disabled = True


def main() -> int:
    configure_logging()
    stop = threading.Event()
    fatal = threading.Event()
    threads: list[threading.Thread] = []
    queue: MessageQueue | None = None
    redis_client: Redis | None = None

    def stop_process(_signum: int, _frame: Any) -> None:
        stop.set()
        raise KeyboardInterrupt

    def fail_process() -> None:
        fatal.set()
        stop.set()
        os.kill(os.getpid(), signal.SIGTERM)

    def heartbeat() -> None:
        while not stop.wait(10):
            try:
                if queue is not None and queue.renew():
                    continue
            except Exception:
                pass
            logger.error("飞书队列消费者租约失效，进程退出后恢复 pending")
            fail_process()
            return

    signal.signal(signal.SIGTERM, stop_process)
    signal.signal(signal.SIGINT, stop_process)
    try:
        app_id = _required(os.environ, "FEISHU_APP_ID")
        app_secret = _required(os.environ, "FEISHU_APP_SECRET")
        redis_url = _required(os.environ, "FEISHU_REDIS_URL")
        redis_client = Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1.5,
        )
        queue = MessageQueue(redis_client, app_id)
        queue.prepare()

        import lark_oapi as lark

        from app.services.feishu_recruitment import build_runtime

        runtime = build_runtime(os.environ, redis_client=queue.redis)
        if os.environ.get("FEISHU_SKILLS_ENABLED") == "true":
            # 按文件复用技能服务，避免导入 workers 包引导旧HR/Celery。
            import importlib.util
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("recruitment_bot_skills", Path(__file__).with_name("feishu_skills.py"))
            skills = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(skills)
            runtime.skill_command = skills.build_app(runtime, os.environ).state.bot_command
        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(make_event_handler(queue, lark.JSON.marshal))
            .build()
        )
        client = lark.ws.Client(
            app_id,
            app_secret,
            event_handler=handler,
            log_level=lark.LogLevel.ERROR,
        )
        # SDK 导入会新增自带 handler，构造器也会重设级别；再次过滤所有现有输出口。
        configure_logging()
        client.on_reconnecting = lambda: logger.warning("飞书长连接断开，SDK 正在重连")
        client.on_reconnected = lambda: logger.info("飞书长连接已恢复")

        def consumer() -> None:
            try:
                consume_messages(queue, runtime, stop)
            except BaseException:
                logger.error("飞书消费线程异常退出")
                fail_process()

        threads = [
            threading.Thread(target=consumer, name="feishu-consumer", daemon=True),
            threading.Thread(target=heartbeat, name="feishu-lease", daemon=True),
        ]
        for thread in threads:
            thread.start()
        logger.info("飞书 worker 已启动，队列与消费租约已就绪")
        client.start()
        # 长连接意外返回同样退出，由容器重启恢复，避免只剩消费线程的假健康状态。
        fatal.set()
    except KeyboardInterrupt:
        logger.info("飞书 worker 正在停止")
    except Exception as exc:
        # 只输出异常类名，SDK/HTTP 原异常可能含凭据或用户消息。
        logger.error("飞书 worker 启动或运行失败（%s）", type(exc).__name__)
        fatal.set()
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=15)
        if queue is not None and not any(thread.is_alive() for thread in threads):
            try:
                queue.release()
            except RedisError:
                logger.warning("飞书消费租约等待自动到期")
        if redis_client is not None:
            redis_client.close()
    return 1 if fatal.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
