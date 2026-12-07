"""受控多邮箱 IMAP→飞书轮询入口，直接执行文件以避开旧 workers/config。

旧 db0 账号锁在整个进程期间续租；新游标和通知 outbox 仅放专用 db3。
本模块不会修改旧 PostgreSQL 账号，交接凭证未确认时拒绝启动。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import stat
import threading
import time as clock
import traceback
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from redis import Redis
from redis.exceptions import RedisError

from app.integrations.email.imap_collector import fetch_resume_attachments
from app.integrations.feishu import FeishuError
from app.integrations.feishu.client import bitable_links
from app.services.feishu_recruitment import (
    HR_ROLES,
    RecruitmentError,
    RecruitmentRuntime,
    _plain,
    build_runtime,
    mailbox_scope,
    person_ids,
)
from app.services.feishu_resume_intake import intake_target_generation

logger = logging.getLogger("feishu_mailbox")
_ENQUEUE_NOTIFICATION = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('SADD', KEYS[2], KEYS[1])
return 1
"""
_DEFER_NOTIFICATION = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2])
redis.call('SADD', KEYS[2], KEYS[1])
return 1
"""
_CLAIM_MAILBOX_JOB = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] or redis.call('GET', KEYS[2]) ~= ARGV[2] then return 0 end
redis.call('SET', KEYS[2], ARGV[3])
return 1
"""
_CLEAR_MAILBOX_REQUEST = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('DEL', KEYS[1])
"""
_FINISH_MAILBOX_JOB = """
if redis.call('GET', KEYS[2]) ~= ARGV[2] then return 0 end
redis.call('SET', KEYS[2], ARGV[3], 'EX', ARGV[4])
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
return 1
"""
_JOB_TTL = 7 * 24 * 60 * 60
_MAIL_FIELDS = {"用途": 3, "邮箱地址": 1, "旧连接编号": 1, "飞书所有人": 11,
                "归属确认状态": 1, "迁入启用": 7, "IMAP主机": 1, "IMAP端口": 1,
                "IMAP加密方式": 1, "收件文件夹": 1, "发件人筛选": 1,
                "拉取起始日期": 1, "自动拉取设置": 1, "默认分配负责人": 11}


class MailboxError(RuntimeError):
    """仅含固定安全说明，不挂接原 IMAP、Redis 或凭据异常。"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _decode_json(raw: object) -> dict | None:
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        raise MailboxError("邮箱持久状态异常，需人工核对后恢复") from None
    if not isinstance(value, dict):
        raise MailboxError("邮箱持久状态异常，需人工核对后恢复")
    return value


def _read_json(redis_client, key: str) -> dict | None:
    return _decode_json(redis_client.get(key))


class NotificationOutbox:
    """每事件和收件人独立留痕；未知或确定失败隔离，不自动重发通知。"""

    def __init__(self, redis_client, client, scope: str, authorize: Callable[[str], None],
                 ensure_lease: Callable[[], None], authorize_group: Callable[[str], list[str]] | None = None,
                 prepare_group_card: Callable[[str, list[str]], dict] | None = None) -> None:
        self.redis, self.client = redis_client, client
        self.prefix = f"feishu:mailbox:{scope}:notification"
        self.active = f"{self.prefix}:active"
        self.authorize, self.ensure_lease = authorize, ensure_lease
        self.authorize_group = authorize_group
        self.prepare_group_card = prepare_group_card

    def enqueue(self, event_id: str, recipients: Sequence[str], text: str) -> None:
        for recipient in dict.fromkeys(recipients):
            digest = hashlib.sha256(f"{event_id}:{recipient}".encode()).hexdigest()
            record = {"event_id": event_id, "recipient": recipient, "text": text,
                      "uuid": digest[:32], "state": "queued"}
            self.redis.eval(_ENQUEUE_NOTIFICATION, 2, f"{self.prefix}:{digest}",
                            self.active, _json(record))

    def enqueue_group(self, source_id: str, chat_id: str, text: str, *, resume_card: bool = False) -> None:
        # 同一投递来源无论经历重试、补拉还是重启，最多产生一条群通知。
        event_id = f"source:{source_id}"
        digest = hashlib.sha256(f"{event_id}:{chat_id}".encode()).hexdigest()
        record = {"event_id": event_id, "recipient": chat_id, "source_id": source_id,
                  "chat_id": chat_id, "text": text, "uuid": digest[:32], "state": "queued"}
        if resume_card:
            record["resume_card"] = True
        self.redis.eval(_ENQUEUE_NOTIFICATION, 2, f"{self.prefix}:{digest}", self.active, _json(record))

    def drain(self) -> None:
        for raw_key in self.redis.smembers(self.active):
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            expected_raw = self.redis.get(key)
            try:
                record = _decode_json(expected_raw)
                valid = (isinstance(record, dict)
                         and record.get("state") in {"queued", "sending", "unknown", "sent", "failed"}
                         and all(field not in record or type(record[field]) is int
                                 for field in ("prepare_retry_at", "send_retry_at"))
                         and all(isinstance(record.get(field), str) and record[field]
                                 for field in ("event_id", "recipient", "text", "uuid")))
                if valid and "chat_id" in record:
                    valid = (self.authorize_group is not None
                             and record["chat_id"] == record["recipient"]
                             and re.fullmatch(r"oc_[A-Za-z0-9_-]+", record["chat_id"]) is not None
                             and isinstance(record.get("source_id"), str)
                             and re.fullmatch(r"rec[A-Za-z0-9_-]+", record["source_id"]) is not None)
            except MailboxError:
                valid = False
            if not valid:
                # 损坏/缺失凭证不能重建为 queued；隔离诊断只留哈希，不复制敏感原正文。
                digest = hashlib.sha256(key.encode()).hexdigest()
                self.redis.set(f"{self.prefix}:quarantine:{digest}",
                               _json({"state": "quarantine", "reason": "invalid_persistent_record"}))
                self.redis.srem(self.active, key)
                continue
            if record["state"] == "sending":
                # 上次已进入发送阶段，进程中断不能证明消息未发出。
                record["state"] = "unknown"
                self.redis.set(key, _json(record))
            if record["state"] != "queued":
                self.redis.srem(self.active, key)
                continue
            if max(record.get("prepare_retry_at", 0), record.get("send_retry_at", 0)) > int(clock.time()):
                continue
            self.ensure_lease()
            try:
                if "chat_id" in record:
                    record["mention_open_ids"] = self.authorize_group(record["source_id"])
                    if record.get("resume_card") is True:
                        if self.prepare_group_card is None:
                            raise MailboxError("简历通知卡片处理器尚未配置")
                        record["card"] = self.prepare_group_card(record["source_id"], record["mention_open_ids"])
                else:
                    self.authorize(record["recipient"])
            except (FeishuError, MailboxError, RecruitmentError) as exc:
                if record.get("resume_card") is True:
                    # 负责人和卡片均在外部发送前重读，配置修正后可安全继续原事件。
                    record["prepare_retry_at"] = int(clock.time()) + 300
                    self.ensure_lease()
                    self.redis.eval(_DEFER_NOTIFICATION, 2, key, self.active, expected_raw, _json(record))
                    continue
                if not isinstance(exc, FeishuError):
                    record["state"] = "failed"
                    self.redis.set(key, _json(record))
                    self.redis.srem(self.active, key)
                    continue
                attempts = record.get("auth_attempts", 0) + 1
                transient = exc.http_status is None and exc.code is None or (
                    exc.http_status is not None and (exc.http_status == 429 or exc.http_status >= 500))
                record["auth_attempts"] = attempts
                if transient and attempts < 3:
                    self.redis.set(key, _json(record))
                    continue  # 授权查询尚未发通知，可以下一轮有限重查；不阻塞邮箱采集。
                record["state"] = "failed"
                self.redis.set(key, _json(record))
                self.redis.srem(self.active, key)
                continue
            self.ensure_lease()
            record.pop("prepare_retry_at", None)
            record.pop("send_retry_at", None)
            record["state"] = "sending"
            sending_raw = _json(record)
            self.redis.set(key, sending_raw)
            try:
                if "chat_id" in record:
                    if record.get("resume_card") is True:
                        result = self.client.send_group_card_message(record["chat_id"], record["card"], record["uuid"])
                    else:
                        result = self.client.send_group_text_message(record["chat_id"], record["text"],
                                                                      record["mention_open_ids"], record["uuid"])
                else:
                    result = self.client.send_text_message(record["recipient"], record["text"], record["uuid"])
            except FeishuError as exc:
                if exc.http_status == 429 and not exc.outcome_unknown:
                    # 限流已明确拒绝发送，保留原事件和 uuid，稍后重试；未知结果仍隔离。
                    record.update(state="queued", send_retry_at=int(clock.time()) + 300)
                    self.ensure_lease()
                    self.redis.eval(_DEFER_NOTIFICATION, 2, key, self.active, sending_raw, _json(record))
                    continue
                record["state"] = "unknown" if exc.outcome_unknown else "failed"
                record["code"] = exc.code if type(exc.code) is int else None
                record["http_status"] = exc.http_status if type(exc.http_status) is int else None
            except Exception:
                record["state"] = "unknown"
            else:
                record["state"] = "sent"
                record["message_id"] = result["message_id"]
            # 此写入失败会保留 sending，重启只能隔离，不能重发。
            self.redis.set(key, _json(record))
            self.redis.srem(self.active, key)


class LegacyAccountLease:
    """直接使用旧执行器同一个 db0 key；持有整个 daemon，空闲期也不释放。"""

    def __init__(self, redis_client, legacy_account_id: str) -> None:
        self.lock = redis_client.lock(
            f"shiguang-hr:lock:email-sync:account:{legacy_account_id}",
            timeout=300, blocking_timeout=0, thread_local=False,
        )
        self.lost = threading.Event()
        self._guard = threading.Lock()

    def acquire(self) -> None:
        with self._guard:
            if self.lost.is_set() or not self.lock.acquire(blocking=False):
                raise MailboxError("旧邮箱账号正在被其他执行器使用，未启动飞书轮询")

    def renew(self) -> None:
        # heartbeat 与采集前检查共用同一租约，续租/释放必须串行，不能释放后再续租。
        with self._guard:
            if self.lost.is_set():
                raise MailboxError("旧邮箱账号独占锁已失效，轮询已停止")
            try:
                if self.lock.reacquire():
                    return
            except RedisError:
                pass
            self.lost.set()
            raise MailboxError("旧邮箱账号独占锁已失效，轮询已停止")

    def release(self) -> None:
        with self._guard:
            self.lost.set()
            try:
                self.lock.release()
            except RedisError:
                pass


class MailboxPoller:
    def __init__(self, runtime: RecruitmentRuntime, intake, *, table_ids: Mapping[str, str],
                 schema: dict, base_scope: str, connection_id: str, email: str, legacy_account_id: str,
                 owner_id: str, admin_ids: Sequence[str], start_date: date,
                 password_reader: Callable[[], str], ensure_lease: Callable[[], None],
                 authorized_connection: Mapping[str, Any],
                 notify_enabled: bool = True,
                 notify_chat_id: str = "", default_owner_id: str = "",
                 website_base_url: str = "",
                 fetcher=fetch_resume_attachments) -> None:
        self.runtime, self.client, self.redis = runtime, runtime.client, runtime.redis
        self.intake, self.table_ids, self.schema = intake, table_ids, schema
        self.connection_id, self.email, self.legacy_account_id = connection_id, email, legacy_account_id
        self.owner_id, self.admin_ids = owner_id, list(dict.fromkeys(admin_ids))
        self.start_date, self.password_reader = start_date, password_reader
        self.ensure_lease, self.fetcher = ensure_lease, fetcher
        self.authorized_connection = dict(authorized_connection)
        self.notify_enabled = notify_enabled
        self.notify_chat_id, self.default_owner_id = notify_chat_id, default_owner_id
        self.website_base_url = website_base_url
        self.prefix = mailbox_scope(runtime.app_id, connection_id)
        self.target_generation = intake_target_generation(base_scope, table_ids)
        # 网页控制队列沿用邮箱 scope，游标和通知按目标表隔离以支持原表删除后的重新入库。
        self.data_prefix = f"{self.prefix}:target:{self.target_generation}"
        self.notification_boundary = None
        notification_scope = f"{self.prefix.rsplit(':', 1)[1]}:target:{self.target_generation}"
        self.outbox = NotificationOutbox(self.redis, self.client, notification_scope,
                                          self._authorize_recipient, ensure_lease, self._authorize_group,
                                          self._resume_notification_card)

    def _authorize_recipient(self, open_id: str) -> None:
        member = self.runtime._member(open_id)
        if (open_id not in {self.owner_id, *self.admin_ids}
                or (open_id != self.owner_id and member["招聘角色"] != "招聘管理员")):
            raise MailboxError("邮箱通知收件人的招聘授权已撤销")

    def _new_notification_source(self, source: dict) -> bool:
        if self.notification_boundary is None:
            return False
        folder, validity, highwater = self.notification_boundary
        try:
            identity = json.loads(_plain(source.get("邮件标识")))
            mailboxes = bitable_links(source.get("邮箱连接"), target_table_id=self.table_ids["邮箱连接"])
            received_at = source.get("接收时间")
            received_day = datetime.fromtimestamp(received_at / 1000, ZoneInfo("Asia/Shanghai")).date()
        except (TypeError, ValueError, OverflowError, OSError):
            return False
        # 邮件 UID 边界早于通知开关，补拉期间新到达的邮件即使已入库也能在开启后补通知。
        return (mailboxes == [self.connection_id] and isinstance(identity, list) and len(identity) == 3
                and identity[:2] == [folder, validity] and isinstance(identity[2], str)
                and identity[2].isdigit() and int(identity[2]) > highwater
                and type(received_at) is int and received_day >= self.start_date)

    def _source_ready_for_notification(self, source_id: str, source: dict | None = None) -> tuple[dict, str] | None:
        source = source if source is not None else self.client.get_record(self.table_ids["投递来源"], source_id)["fields"]
        if not self._new_notification_source(source):
            return None
        try:
            mailboxes = bitable_links(source.get("邮箱连接"), target_table_id=self.table_ids["邮箱连接"])
            resumes = bitable_links(source.get("关联简历"), target_table_id=self.table_ids["简历版本"])
        except ValueError:
            raise MailboxError("简历通知的来源关联需要核对") from None
        if mailboxes != [self.connection_id] or len(resumes) != 1:
            return None
        resume = self.client.get_record(self.table_ids["简历版本"], resumes[0])["fields"]
        files = resume.get("简历附件")
        if not isinstance(files, list) or not any(isinstance(item, dict) and item.get("file_token") for item in files):
            return None
        parse_status = resume.get("解析状态")
        if parse_status == "失败待重试":
            return source, "原件已保存，解析失败待人工查看"
        if parse_status == "已解析":
            if source.get("处理状态") in {"已导入", "待确认归岗"}:
                return source, "已入库，待人工核对" if source.get("处理状态") != "已导入" else "已入库"
            if source.get("处理状态") == "待处理" and _plain(source.get("归岗依据")):
                return source, "原件已保存，待人工核对"
        return None

    def _authorize_group(self, source_id: str) -> list[str]:
        # 发布前重读邮箱归属与原件状态，人员调整后 @ 当前负责人，空归属交给已配置接管人。
        if not self.notify_enabled or not self.notify_chat_id or self._source_ready_for_notification(source_id) is None:
            raise MailboxError("该来源当前不满足新简历通知条件")
        fields = self.client.get_record(self.table_ids["邮箱连接"], self.connection_id)["fields"]
        owners = sorted(person_ids(fields.get("飞书所有人"))) or [self.default_owner_id]
        for owner in owners:
            if not owner:
                raise MailboxError("简历通知负责人的招聘授权需要核对")
            self.runtime._member(owner)
        return owners

    def _resume_notification_card(self, source_id: str, owners: list[str]) -> dict:
        # 卡片保留飞书档案入口，附件按钮直达网站预览，收件箱视图沿用已核对的配置。
        source = self.client.get_record(self.table_ids["投递来源"], source_id)["fields"]
        try:
            resume_ids = bitable_links(source.get("关联简历"), target_table_id=self.table_ids["简历版本"])
        except ValueError:
            raise MailboxError("简历通知的附件关联需要核对") from None
        if len(resume_ids) != 1:
            raise MailboxError("简历通知没有唯一关联的附件记录")
        resume_id = resume_ids[0]
        resume = self.client.get_record(self.table_ids["简历版本"], resume_id)["fields"]
        filename = _plain(resume.get("原始文件名")).strip()
        if not filename:
            raise MailboxError("简历原始文件名缺失，通知需人工核对")
        files = resume.get("简历附件")
        if (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict)
                or not isinstance(files[0].get("file_token"), str)):
            raise MailboxError("简历通知没有唯一可查看的原始附件")
        inbox_view = next((view for view in self.schema.get("daily_views", [])
                           if view["table_name"] == "投递来源" and view["name"] == "简历收件箱"), None)
        if inbox_view is None:
            raise MailboxError("简历收件箱视图配置缺失，通知需人工核对")
        mentions = " ".join(f"<at id={owner}></at>" for owner in owners)
        resume_url = f"{self.runtime.base_url}?table={self.table_ids['简历版本']}&record={resume_id}"
        inbox_url = (f"{self.runtime.base_url}?table={self.table_ids['投递来源']}"
                     f"&view={inbox_view['view_id']}&record={source_id}")
        # 查看按钮直达具体附件预览，卡片本身仍可回飞书档案；预览入口逐次核对登录权限。
        preview_url = (f"{self.website_base_url}/api/feishu-recruitment/resumes/{source_id}/preview/0?scope=all"
                       if self.website_base_url else inbox_url)
        applications = bitable_links(source.get("关联应聘"), target_table_id=self.table_ids["应聘记录"])
        followup = []
        if len(applications) == 1:
            application_id = applications[0]
            followup.append({"tag": "button", "text": {"tag": "plain_text", "content": "飞书修改状态"},
                             "type": "default", "width": "fill",
                             "behaviors": [{"type": "open_url", "default_url":
                                 f"{self.runtime.base_url}?table={self.table_ids['应聘记录']}&record={application_id}"}]})
            if self.website_base_url:
                followup.append({"tag": "button", "text": {"tag": "plain_text", "content": "跟进候选人"},
                                 "type": "default", "width": "fill",
                                 "behaviors": [{"type": "open_url", "default_url":
                                     f"{self.website_base_url}/applications?application_id={application_id}"}]})
        return {
            "schema": "2.0",
            "card_link": {"url": resume_url},
            "config": {"width_mode": "compact", "summary": {"content": f"新简历 · {filename}"}},
            "header": {"title": {"tag": "plain_text", "content": "新简历"}, "template": "blue",
                       "icon": {"tag": "standard_icon", "token": "hirelogo_colorful"}},
            "body": {"direction": "vertical", "padding": "12px 12px 20px 12px", "vertical_spacing": "8px",
                     "elements": [
                         {"tag": "div", "text": {"tag": "plain_text", "content": filename,
                                                   "text_size": "heading-3", "lines": 3}},
                         {"tag": "markdown", "content": f"<font color='grey'>来源人</font> {mentions}"},
                         {"tag": "button", "text": {"tag": "plain_text", "content": "查看简历"},
                          "type": "primary_filled", "width": "fill",
                          "behaviors": [{"type": "open_url", "default_url": preview_url}]},
                         *followup,
                     ]},
        }

    def _queue_resume_notifications(self, messages) -> None:
        if not self.notify_chat_id:
            return
        for source_id in dict.fromkeys(source for message in messages for source in message.source_record_ids):
            source = self.client.get_record(self.table_ids["投递来源"], source_id)["fields"]
            if not self._new_notification_source(source):
                continue
            # 先持久登记新来源；发送前再校验原件与负责人，关闭期和待处理来源都能继续原事件。
            self.outbox.enqueue_group(source_id, self.notify_chat_id, "新简历", resume_card=True)

    def _catchup_resume_notifications(self, state_key: str) -> None:
        if not self.notify_enabled or not self.notify_chat_id:
            return
        chat_scope = hashlib.sha256(self.notify_chat_id.encode()).hexdigest()[:20]
        key = f"{state_key}:group-notification-catchup:{chat_scope}"
        receipt = _read_json(self.redis, key)
        if receipt is not None and (
                receipt.get("state") != "scanned" or not isinstance(receipt.get("pending"), list)
                or any(not isinstance(source_id, str) or not source_id for source_id in receipt["pending"])
                or type(receipt.get("version", 1)) is not int or receipt.get("version", 1) not in {1, 2}):
            raise MailboxError("通知补齐检查点格式异常")
        if receipt is None or receipt.get("version", 1) == 1:
            self.ensure_lease()
            rows = self.client.search_records(self.table_ids["投递来源"], {
                "conjunction": "and", "conditions": [
                    {"field_name": "邮箱连接", "operator": "contains", "value": [self.connection_id]},
                ],
            }, field_names=["邮箱连接", "邮件标识", "接收时间"])
            # 旧凭证只扫描过一次，升级时补齐关闭期遗漏；新版关闭期已逐来源持久入队。
            previous = receipt["pending"] if receipt else []
            receipt = {"version": 2, "state": "scanned", "pending": list(dict.fromkeys([
                *previous, *(row["record_id"] for row in rows if self._new_notification_source(row["fields"])),
            ]))}
            if not self.redis.set(key, _json(receipt)):
                raise MailboxError("通知补齐检查点未保存")
        remaining = []
        for source_id in receipt["pending"]:
            self.ensure_lease()
            source = self.client.get_record(self.table_ids["投递来源"], source_id)["fields"]
            if not self._new_notification_source(source):
                continue
            if self._source_ready_for_notification(source_id, source) is None:
                remaining.append(source_id)
                continue
            # 稳定来源事件已发出或结果未知时 enqueue 保留原回执，重启补齐也不会重发。
            self.outbox.enqueue_group(source_id, self.notify_chat_id, "新简历", resume_card=True)
        if remaining != receipt["pending"] and not self.redis.set(key, _json({**receipt, "pending": remaining})):
            raise MailboxError("通知补齐检查点未保存")

    def _connection(self, requester_id: str | None = None) -> dict:
        definitions = {field["name"]: field["api_type"] for field in self.schema["tables"]["邮箱连接"]}
        if any(definitions.get(name) != kind for name, kind in _MAIL_FIELDS.items()):
            raise MailboxError("邮箱连接字段基线不匹配，未连接 IMAP")
        self.runtime._schema(self.table_ids["邮箱连接"], _MAIL_FIELDS)
        fields = self.client.get_record(self.table_ids["邮箱连接"], self.connection_id)["fields"]
        if self.authorized_connection.get("cloud_managed"):
            version = hashlib.sha256(_plain(fields.get("IMAP授权码密文")).encode()).hexdigest()
            if version != self.authorized_connection.get("cloud_version"):
                raise MailboxError("邮箱授权已更新或撤销，等待重新加载配置")
        if requester_id is not None:
            # 入队后的委托可以撤销；执行前用同次 Base 读回重新核对，不凭管理员角色越权。
            owners = fields.get("飞书所有人") or []
            delegates = fields.get("允许代理人员") or []
            if not isinstance(owners, list) or not isinstance(delegates, list):
                raise MailboxError("邮箱所有人或允许代理人员字段格式无效")
            allowed = owners + delegates
            member = self.runtime._member(requester_id)
            # 本人采集开放给现有已启用成员，代收仍按 HR 角色和当前委托核验。
            if (not any(isinstance(person, dict) and person.get("id") == requester_id for person in allowed)
                    or (requester_id != self.owner_id and member["招聘角色"] not in HR_ROLES)):
                raise MailboxError("邮箱手动任务发起人的招聘身份或邮箱委托已撤销")
        automatic = _plain(fields.get("自动拉取设置")).strip()
        # 新配置明确使用启用/停用；已由清单或原单邮箱环境授权的旧非空展示文本继续生效。
        if requester_id is None and (not automatic or automatic == "停用"):
            raise MailboxError("邮箱自动拉取已停用或未明确设置，未连接 IMAP")
        if (fields.get("用途") != "收件" or fields.get("迁入启用") is not True
                or _plain(fields.get("归属确认状态")) != "已确认"
                or _plain(fields.get("邮箱地址")) != self.email
                or _plain(fields.get("旧连接编号")) != self.legacy_account_id
                or not self.runtime._owns({"处理人": fields.get("飞书所有人")}, self.owner_id)
                or not self.runtime._owns({"处理人": fields.get("默认分配负责人")}, self.owner_id)):
            raise MailboxError("邮箱连接未启用、归属未确认或不匹配本次授权，未连接 IMAP")
        self.runtime._member(self.owner_id)
        if _plain(fields.get("拉取起始日期")) != self.start_date.isoformat():
            raise MailboxError("邮箱拉取起始日期与试跑授权不一致，未连接 IMAP")
        if _plain(fields.get("IMAP加密方式")) != "隐式TLS" or _plain(fields.get("收件文件夹")) != "INBOX":
            raise MailboxError("本轮只允许已核实的隐式 TLS 和 INBOX 配置")
        host, port = _plain(fields.get("IMAP主机")), _plain(fields.get("IMAP端口"))
        if not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise MailboxError("邮箱 IMAP 主机或端口配置无效")
        senders = [item.strip() for item in _plain(fields.get("发件人筛选")).split(",") if item.strip()]
        # Base 是可编辑配置，不能允许改主机外送凭据或清空筛选扩大到非授权来信。
        if (host != self.authorized_connection["imap_host"]
                or int(port) != self.authorized_connection["imap_port"]
                or self.authorized_connection["imap_ssl"] is not True
                or self.authorized_connection["folder"] != "INBOX"
                or not senders or senders != self.authorized_connection["sender_allowlist"]):
            raise MailboxError("邮箱连接目标或来信筛选偏离受控授权快照，未连接 IMAP")
        return {"host": host, "port": int(port), "ssl": True, "folder": "INBOX",
                "sender_allowlist": senders,
                "自动拉取设置": automatic}

    def poll_once(self, *, requester_id: str | None = None) -> bool:
        self.history_pending = False
        self.ensure_lease()
        settings = self._connection(requester_id)
        folder = settings["folder"]
        folder_scope = hashlib.sha256(folder.encode()).hexdigest()[:16]
        cursor_key = f"{self.data_prefix}:cursor:{folder_scope}"
        cursor = _read_json(self.redis, cursor_key)
        self.ensure_lease()
        fetched = self.fetcher(
            host=settings["host"], port=settings["port"], ssl=settings["ssl"],
            email=self.email, password=self.password_reader(), folder=folder,
            since=datetime.combine(self.start_date, time.min),
            sender_allowlist=settings["sender_allowlist"], timeout=30,
            last_uid=cursor["last_uid"] if cursor else None,
            cursor_uid_validity=cursor["uid_validity"] if cursor else None,
            max_messages=10,
        )
        self.ensure_lease()
        validity = fetched.uid_validity
        if not isinstance(validity, str) or not validity or type(fetched.current_max_uid) is not int:
            raise MailboxError("邮箱未返回有效 UIDVALIDITY 或高水位，未执行入库")
        generation = hashlib.sha256(validity.encode()).hexdigest()[:20]
        state_key = f"{self.data_prefix}:folder:{folder_scope}:validity:{generation}"
        state = _read_json(self.redis, state_key)
        if state is None:
            state = {"uid_validity": validity, "highwater": fetched.current_max_uid,
                     "last_uid": 0, "history_done": False, "history_messages": 0,
                     "history_sources": [], "history_review": 0}
            self.redis.set(state_key, _json(state), nx=True)
            state = _read_json(self.redis, state_key)
        # UIDVALIDITY 变化时重新冻结该代际高水位，不能将重新编号的历史信件当成新投递。
        self.notification_boundary = (folder, validity, state["highwater"])
        if self.notify_enabled:
            self.outbox.drain()
        snapshot = _json({"mailbox": self.email, "owner_ids": [self.owner_id],
                          "默认分配负责人": [self.owner_id]})
        operation_id = hashlib.sha256(
            f"{self.target_generation}:{self.connection_id}:{folder}:{validity}:{state['last_uid']}:{fetched.last_uid}".encode()
        ).hexdigest()[:32]
        self.ensure_lease()
        try:
            result = self.intake.run(
                fetched, connection_record_id=self.connection_id, folder=folder,
                mailbox_address=self.email, mailbox_owner_snapshot=snapshot, operation_id=operation_id,
            )
        except Exception as exc:
            logger.error("入库异常类型：%s，错误码：%s", type(exc).__name__,
                         exc.code if isinstance(exc, FeishuError) else None)
            if isinstance(exc, FeishuError):
                logger.error("飞书入库失败：%s", exc)
            logger.error("入库失败位置：%s", [(frame.f_code.co_name, line)
                         for frame, line in traceback.walk_tb(exc.__traceback__)])
            # 捕获入库阶段异常后也为新 UID 留一条待处理通知，正文绝不拼接原异常。
            for bundle in fetched.bundles:
                uid = int(bundle.message_uid)
                if uid > state["highwater"]:
                    self._notify(f"new:{generation}:{uid}", "已检测到待入库，执行结果待处理", 1, 0)
            if self.notify_enabled:
                self.outbox.drain()
            raise MailboxError("邮箱入库本轮未确认完成，游标保留并等待下轮核对") from None
        self.ensure_lease()
        safe_uid = result.safe_last_uid
        if (result.uid_validity != validity or type(safe_uid) is not int
                or not state["last_uid"] <= safe_uid <= fetched.last_uid):
            raise MailboxError("邮箱入库未给出可信安全游标，本轮未推进")
        try:
            expected_uids = {int(bundle.message_uid) for bundle in fetched.bundles}
            statuses = {int(message.message_uid): message for message in result.messages}
            if (len(statuses) != len(result.messages) or set(statuses) != expected_uids
                    or any(message.status not in {"success", "failed", "pending", "needs_review"}
                           or type(message.new_resumes) is not int or message.new_resumes < 0
                           or not isinstance(message.source_record_ids, list)
                           or any(not isinstance(value, str) or not value for value in message.source_record_ids)
                           for message in statuses.values())):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise MailboxError("邮箱入库结果不匹配真实来信，本轮未推进且未通知成功") from None
        if any(message.status in {"failed", "pending"} and uid <= safe_uid
               for uid, message in statuses.items()):
            raise MailboxError("邮箱入库安全游标越过待处理来信，本轮未推进且未通知成功")
        self._queue_resume_notifications(statuses.values())
        self._catchup_resume_notifications(state_key)
        for uid, message in sorted(statuses.items()):
            if uid > state["highwater"]:
                status = "已入库" if message.status == "success" else (
                    "已保存，待人工核对" if message.status == "needs_review" else "已检测到待入库，执行结果待处理")
                self._notify(f"new:{generation}:{uid}", status, 1, message.new_resumes)
        for uid, message in statuses.items():
            if state["last_uid"] < uid <= min(safe_uid, state["highwater"]):
                state["history_messages"] += 1
                state["history_sources"] = sorted(set(state["history_sources"]) | set(message.source_record_ids))
                state["history_review"] += int(message.status == "needs_review")
        progressed = safe_uid > state["last_uid"]
        state["last_uid"] = max(state["last_uid"], safe_uid)
        if not state["history_done"] and safe_uid >= state["highwater"]:
            # 固定事件键先持久排通知，再推进完成标记；重启重算也不会再次发送。
            self._notify(f"history:{generation}", f"首次历史补拉完成；待核对 {state['history_review']} 项",
                         state["history_messages"], len(state["history_sources"]), history=True)
            state["history_done"] = True
        with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(state_key, _json(state))
            pipe.set(cursor_key, _json({"last_uid": state["last_uid"], "uid_validity": validity}))
            pipe.execute()
        if self.notify_enabled:
            self.outbox.drain()
        # pending/failed 已留来源与安全游标，但手动任务不能把部分未完成表述成成功。
        self.last_result = {"fetched_messages": len(result.messages),
                            "new_resumes": sum(message.new_resumes for message in result.messages),
                            "new_sources": sum(message.new_sources for message in result.messages)}
        if self.last_result["new_resumes"] or self.last_result["new_sources"]:
            # 自动采集也会新增列表，换版本让网站下一次读取立即看见新简历。
            self.redis.set(f"shiguang-hr:feishu:{self.runtime.app_id}:web-read-generation", operation_id)
        succeeded = all(message.status in {"success", "needs_review"} for message in statuses.values())
        # 历史和新增积压均在成功推进后续批，避免十封批量上限拖慢新增邮件；失败或停滞正常等待。
        self.history_pending = succeeded and progressed and safe_uid < fetched.current_max_uid
        return succeeded

    def _notify(self, event_id: str, status_text: str, messages: int, resumes: int, *, history=False) -> None:
        if not self.notify_enabled or self.notify_chat_id:
            return
        # 通知只含邮箱、数量、状态与来源表入口，不放姓名、主题、正文、附件名。
        link = f"{self.runtime.base_url}?table={self.table_ids['投递来源']}"
        count = f"已处理来源 {resumes} 条" if history else f"本轮新增简历 {resumes} 份"
        text = (f"招聘邮箱：{self.email}\n邮件 {messages} 封；{count}\n状态：{status_text}"
                f"\n后续处理进度请查看表格\n{link}")
        self.outbox.enqueue(event_id, [self.owner_id, *self.admin_ids], text)


def _restricted_file(path: str) -> Path:
    target = Path(path)
    info = target.stat()
    if target.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise MailboxError("邮箱凭据文件须为当前执行环境的受限普通文件")
    return target


def _redis_database(url: str, expected: int) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme not in {"redis", "rediss"} or parsed.path != f"/{expected}"
            or "db" in parse_qs(parsed.query)):
        raise MailboxError("邮箱 Redis 数据库配置不符合专用库隔离约定")


def mailbox_interval(env: Mapping[str, str]) -> int:
    """优先使用飞书专用频率，否则沿用 HR；非正值仅停定时，仍接受显式手动任务。"""
    try:
        return int(env.get("FEISHU_MAILBOX_INTERVAL_SECONDS", env.get("EMAIL_SYNC_INTERVAL_SECONDS", "300")))
    except (TypeError, ValueError):
        raise MailboxError("邮箱轮询间隔必须为整数秒") from None


def mailbox_environments(env: Mapping[str, str]) -> list[dict]:
    """解析受限清单或兼容原单连接环境；供 HTTP 鉴权复用，不读取邮箱凭据文件。"""
    names = {"connection_id": "FEISHU_MAILBOX_CONNECTION_ID", "owner_open_id": "FEISHU_MAILBOX_OWNER_OPEN_ID",
             "start_date": "FEISHU_MAILBOX_START_DATE", "config_file": "FEISHU_MAILBOX_CONFIG_FILE",
             "key_file": "FEISHU_MAILBOX_KEY_FILE"}
    try:
        if env.get("FEISHU_MAILBOX_MANIFEST_FILE"):
            manifest = json.loads(_restricted_file(env["FEISHU_MAILBOX_MANIFEST_FILE"]).read_text())
            if not isinstance(manifest, dict) or set(manifest) != {"connections"}:
                raise MailboxError("邮箱受控清单只允许 connections 字段")
            entries = manifest["connections"]
            if not isinstance(entries, list) or not entries:
                raise MailboxError("邮箱受控清单必须包含连接")
            environments = []
            for entry in entries:
                if (not isinstance(entry, dict) or set(entry) != set(names)
                        or any(not isinstance(value, str) or not value.strip() for value in entry.values())):
                    raise MailboxError("邮箱受控清单连接字段不完整或包含额外设置")
                environments.append({**env, **{target: entry[source] for source, target in names.items()}})
        else:
            environments = [dict(env)]
        seen = set()
        for item in environments:
            if any(not isinstance(item.get(key), str) or not item[key].strip() for key in names.values()):
                raise MailboxError("邮箱受控连接配置不完整")
            connection = item["FEISHU_MAILBOX_CONNECTION_ID"]
            if re.fullmatch(r"[A-Za-z0-9_-]+", connection) is None or not item["FEISHU_MAILBOX_OWNER_OPEN_ID"].startswith("ou_"):
                raise MailboxError("邮箱受控连接或负责人标识无效")
            if connection in seen:
                raise MailboxError("邮箱受控清单存在重复连接")
            seen.add(connection)
            date.fromisoformat(item["FEISHU_MAILBOX_START_DATE"])
        return environments
    except MailboxError:
        raise
    except Exception:
        raise MailboxError("邮箱受控清单无法安全读取") from None


def _mailbox_config(env: Mapping[str, str]) -> dict:
    """受控文件确定唯一旧账户与 BOSS 来信范围；仅采集进程读取密文，绝不输出。"""
    try:
        _restricted_file(env["FEISHU_MAILBOX_KEY_FILE"])
        config = json.loads(_restricted_file(env["FEISHU_MAILBOX_CONFIG_FILE"]).read_text())
        if (not isinstance(config, dict)
                or not (config.get("legacy_handoff_verified") is True or config.get("website_authorized") is True)
                or not all(isinstance(config.get(name), str) and config[name].strip() for name in
                           ("email", "password_encrypted", "legacy_account_id"))):
            raise MailboxError("旧邮箱交接尚未确认或加密凭据配置不完整")
        if (not isinstance(config.get("imap_host"), str) or not config["imap_host"]
                or type(config.get("imap_port")) is not int or not 1 <= config["imap_port"] <= 65535
                or config.get("imap_ssl") is not True or config.get("folder") != "INBOX"
                or not isinstance(config.get("sender_allowlist"), list) or not config["sender_allowlist"]
                or any(not isinstance(sender, str) or not sender.strip() for sender in config["sender_allowlist"])):
            raise MailboxError("邮箱受控授权快照缺少明确的连接目标或发件人范围")
        return config
    except MailboxError:
        raise
    except Exception:
        raise MailboxError("邮箱执行器配置无法安全读取，未启动轮询") from None


def build_poller(env: Mapping[str, str], *, redis_client, lease: LegacyAccountLease,
                 intake_factory=None) -> MailboxPoller:
    runtime = None
    try:
        config = _mailbox_config(env)
        key_path = _restricted_file(env["FEISHU_MAILBOX_KEY_FILE"])
        tables = json.loads(env["FEISHU_INTAKE_TABLES_JSON"])
        admin_ids = json.loads(env["FEISHU_ADMIN_OPEN_IDS"])
        owner_id = env["FEISHU_MAILBOX_OWNER_OPEN_ID"]
        if (not isinstance(admin_ids, list) or not admin_ids
                or any(not isinstance(value, str) or not value.startswith("ou_") for value in [owner_id, *admin_ids])):
            raise MailboxError("邮箱负责人及管理员须使用已核实的应用内用户标识")
        schema_path = env["FEISHU_TABLE_SCHEMA_PATH"]
        schema = json.loads(Path(schema_path).read_text())
        if schema.get("schema_version") != 2:
            raise MailboxError("邮箱字段基线版本不匹配")
        start = date.fromisoformat(env["FEISHU_MAILBOX_START_DATE"])
        chat_id = env.get("FEISHU_MAILBOX_NOTIFY_CHAT_ID", "")
        default_owner = env.get("FEISHU_MAILBOX_DEFAULT_OWNER_OPEN_ID", "")
        if chat_id and (re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat_id) is None
                        or re.fullmatch(r"ou_[A-Za-z0-9_-]+", default_owner) is None):
            raise MailboxError("群通知须配置已核实的群聊及默认负责人")
        if intake_factory is None:
            from app.services.feishu_resume_intake import FeishuResumeIntake
            intake_factory = FeishuResumeIntake
        runtime = build_runtime(env, redis_client=redis_client)
        from app.services.feishu_llm import create_job_analyzer

        def read_llm_encryption_key() -> str | None:
            key = env.get("FEISHU_LLM_ENCRYPTION_KEY")
            if key_file := env.get("FEISHU_LLM_ENCRYPTION_KEY_FILE"):
                if key:
                    raise ValueError("模型加密密钥只配置文件或环境变量其中一项")
                key = _restricted_file(key_file).read_text().strip()
            return key

        # 标题唯一匹配时不会调用；模型配置或额度异常由入库服务降级为待确认。
        job_analyzer = create_job_analyzer(
            runtime, table_id=tables.get("LLM 配置"), owner_id=owner_id,
            encryption_key_reader=read_llm_encryption_key,
        )
        intake = intake_factory(runtime.client, redis_client, table_ids=tables,
                                schema_path=schema_path, base_scope=env["FEISHU_APP_TOKEN"],
                                actor_id=None, owner_ids=[owner_id], admin_ids=admin_ids,
                                job_analyzer=job_analyzer,
                                application_lock_prefix=runtime.prefix)

        def read_password() -> str:
            try:
                return Fernet(key_path.read_bytes()).decrypt(config["password_encrypted"].encode()).decode()
            except Exception:
                raise MailboxError("邮箱专用凭据无法解密，本轮未连接 IMAP") from None

        web_callback = urlsplit(env.get("FEISHU_WEB_LOGIN_REDIRECT_URI", ""))
        website_base_url = (f"{web_callback.scheme}://{web_callback.netloc}"
                            if web_callback.scheme in {"http", "https"} and web_callback.netloc else "")
        poller = MailboxPoller(runtime, intake, table_ids=tables, schema=schema, base_scope=env["FEISHU_APP_TOKEN"],
                             connection_id=env["FEISHU_MAILBOX_CONNECTION_ID"], email=config["email"],
                             legacy_account_id=config["legacy_account_id"], owner_id=owner_id,
                             admin_ids=admin_ids, start_date=start, password_reader=read_password,
                             ensure_lease=lease.renew, authorized_connection=config,
                             notify_enabled=env.get("FEISHU_MAILBOX_NOTIFY_ENABLED", "1") == "1",
                             notify_chat_id=chat_id, default_owner_id=default_owner,
                             website_base_url=website_base_url)
        return poller
    except MailboxError:
        if runtime is not None:
            runtime.client.close()
        raise
    except Exception:
        if runtime is not None:
            runtime.client.close()
        raise MailboxError("邮箱执行器配置无法安全读取，未启动轮询") from None


class MailboxScheduler:
    """一个循环顺序运行全部连接，手动任务复用同一 poller，不创建并发入库通道。"""

    def __init__(self, env: Mapping[str, str], *, redis_client, legacy_redis) -> None:
        self.redis, self.legacy_redis = redis_client, legacy_redis
        self.interval = mailbox_interval(env)
        self.stop_event = threading.Event()
        self.entries = []
        accounts, emails = set(), set()
        # 所有重复校验在首次抢锁前完成，避免同一邮箱因多个连接产生重复采集与通知。
        for item in mailbox_environments(env):
            config = _mailbox_config(item)
            if config["legacy_account_id"] in accounts or config["email"].casefold() in emails:
                raise MailboxError("邮箱受控清单存在重复旧账户或邮箱")
            accounts.add(config["legacy_account_id"])
            emails.add(config["email"].casefold())
            scope = mailbox_scope(item["FEISHU_APP_ID"], item["FEISHU_MAILBOX_CONNECTION_ID"])
            self.entries.append({"env": item, "config": config, "lease": None, "poller": None,
                                 "next_due": 0.0, "next_init": 0.0,
                                 "request_key": f"{scope}:poll-request", "ready_key": f"{scope}:ready"})

    def _ready(self, entry: dict, now: float) -> bool:
        if entry["lease"] is not None and entry["lease"].lost.is_set():
            return False  # 丢锁后只停当前连接；不重抢后继续，以免与旧执行器交错。
        if entry["poller"] is not None:
            return True
        if now < entry["next_init"]:
            return False
        entry["next_init"] = now + max(self.interval, 30)
        lease, poller = None, None
        try:
            current = _mailbox_config(entry["env"])
            if (current["legacy_account_id"] != entry["config"]["legacy_account_id"]
                    or current["email"].casefold() != entry["config"]["email"].casefold()):
                raise MailboxError("邮箱受控账户已变化，需重启核对全部连接")
            lease = LegacyAccountLease(self.legacy_redis, current["legacy_account_id"])
            lease.acquire()
            entry["lease"] = lease
            poller = build_poller(entry["env"], redis_client=self.redis, lease=lease)
            if hasattr(poller, "intake"):
                poller.intake.stop_event = self.stop_event
            if poller.legacy_account_id != current["legacy_account_id"]:
                raise MailboxError("邮箱旧账户与已持有锁不一致")
            # 网页只给已初始化并且持有旧采集独占锁的执行器入队，进程退出后标记会自动过期。
            lease.renew()
            self.redis.set(entry["ready_key"], "1", ex=45)
            entry["poller"] = poller
            return True
        except Exception as exc:
            detail = str(exc) if isinstance(exc, (MailboxError, RecruitmentError, FeishuError)) else type(exc).__name__
            logger.error("邮箱连接初始化未通过：%s", detail)
            if poller is not None:
                poller.client.close()
            if entry["lease"] is lease and lease is not None:
                lease.release()
                entry["lease"] = None
            return False

    def renew_leases(self) -> None:
        for entry in self.entries:
            lease = entry["lease"]
            if lease is not None and not lease.lost.is_set():
                try:
                    lease.renew()
                except Exception:
                    lease.lost.set()
                    logger.error("邮箱独占锁失效，该连接不再进行新业务")
                if entry["poller"] is not None and not lease.lost.is_set():
                    try:
                        self.redis.set(entry["ready_key"], "1", ex=45)
                    except RedisError:
                        logger.error("邮箱可用状态未续期，网页可能暂缓手动拉取")

    def _finish(self, entry: dict, job_id: str, record: dict, previous: str,
                state: str, error: str | None = None) -> None:
        record = {**record, "state": state, "updated_at": datetime.now(UTC).isoformat()}
        if error:
            record["error"] = error
        else:
            record.pop("error", None)
        # 终态与清标记一次提交；状态已被替换则完全不动，请求换号则只完成原任务。
        if not self.redis.eval(_FINISH_MAILBOX_JOB, 2, entry["request_key"],
                               f"feishu:mailbox:job:{job_id}", job_id, previous, _json(record), _JOB_TTL):
            raise MailboxError("邮箱手动任务凭证已变化，保留结果等待核对")

    def _claim(self, entry: dict) -> tuple[str, dict, str] | None:
        request_key = entry["request_key"]
        job_id = self.redis.get(request_key)
        if job_id is None:
            return None
        if isinstance(job_id, bytes):
            job_id = job_id.decode()
        if not isinstance(job_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id) is None:
            raise MailboxError("邮箱手动任务标识无效")
        job_key = f"feishu:mailbox:job:{job_id}"
        raw = self.redis.get(job_key)
        try:
            record = json.loads(raw)
        except (TypeError, ValueError):
            raise MailboxError("邮箱手动任务凭证无效，需人工核对") from None
        if (not isinstance(record, dict)
                or record.get("connection_id") != entry["env"]["FEISHU_MAILBOX_CONNECTION_ID"]
                or not isinstance(record.get("open_id"), str) or not record["open_id"].startswith("ou_")
                or not record.get("created_at")):
            raise MailboxError("邮箱手动任务与受控连接不匹配")
        if record.get("state") in {"running", "success", "failed"}:
            # 重启遗留 running 不能证明上次未执行；结束为待核对，禁止当成新任务重放。
            if record["state"] == "running":
                self._finish(entry, job_id, record, raw, "failed", "上次采集结果未确认，请先核对记录")
            else:
                self.redis.eval(_CLEAR_MAILBOX_REQUEST, 1, request_key, job_id)
            return None
        if record.get("state") != "queued":
            raise MailboxError("邮箱手动任务状态无效，需人工核对")
        running = {**record, "state": "running", "updated_at": datetime.now(UTC).isoformat()}
        running_raw = _json(running)
        if not self.redis.eval(_CLAIM_MAILBOX_JOB, 2, request_key, job_key,
                               job_id, raw, running_raw):
            return None
        return job_id, running, running_raw

    def tick(self, *, now: float | None = None) -> None:
        use_clock = now is None
        now = clock.monotonic() if use_clock else now
        for entry in self.entries:
            if self.stop_event.is_set():
                return
            if not self._ready(entry, now):
                continue
            if self.stop_event.is_set():
                return
            try:
                entry["lease"].renew()
            except Exception:
                logger.error("邮箱租约未通过核对，该连接本轮跳过")
                continue
            try:
                job = self._claim(entry)
            except Exception:
                # 手动凭证异常保留原记录核对，自动轮询继续按本人邮箱授权执行。
                logger.error("邮箱手动请求未通过核对，本轮仅执行到期自动采集")
                job = None
            interval = entry.get("interval", self.interval)
            due = interval > 0 and now >= entry["next_due"]
            if due and job is None:
                try:
                    fields = entry["poller"].client.get_record(
                        entry["poller"].table_ids["邮箱连接"], entry["poller"].connection_id)["fields"]
                    if _plain(fields.get("自动拉取设置")) in {"", "停用"}:
                        entry["next_due"] = now + max(interval, 30)
                        continue
                except Exception:
                    entry["next_due"] = now + max(interval, 30)
                    continue
            if not due and job is None:
                continue
            succeeded = False
            try:
                succeeded = entry["poller"].poll_once(requester_id=job[1]["open_id"] if job else None) is not False
            except Exception as exc:
                # 仅记录固定业务错误和错误类型，保留诊断能力并避免 IMAP 原始响应泄露凭据。
                detail = str(exc) if isinstance(exc, (MailboxError, RecruitmentError, FeishuError)) else type(exc).__name__
                logger.error("邮箱轮询未确认完成，保留检查点：%s", detail)
            finally:
                continue_history = succeeded and interval > 0 and getattr(entry["poller"], "history_pending", False)
                delay = 0 if continue_history else max(interval, 0)
                entry["next_due"] = (clock.monotonic() if use_clock else now) + delay
            if job is not None:
                job_id, record, previous = job
                try:
                    # 请求标记保留到完成，HTTP 的 SET NX 在整个采集期间阻止重复请求。
                    self._finish(entry, job_id, record, previous, "success" if succeeded else "failed",
                                 None if succeeded else "采集未确认完成，请核对邮箱状态与记录")
                except Exception:
                    logger.error("邮箱手动任务结果未能持久化，保留请求等待核对")
            try:
                scope = mailbox_scope(entry["env"]["FEISHU_APP_ID"], entry["env"]["FEISHU_MAILBOX_CONNECTION_ID"])
                self.redis.set(f"{scope}:last-run", _json({
                    "state": "success" if succeeded else "failed", "updated_at": datetime.now(UTC).isoformat(),
                    **(getattr(entry["poller"], "last_result", {}) if succeeded else {}),
                }))
            except RedisError:
                logger.error("邮箱执行统计暂未保存，任务终态按持久化回执查询")

    def close(self) -> None:
        for entry in self.entries:
            if entry["poller"] is not None:
                entry["poller"].client.close()
                try:
                    self.redis.delete(entry["ready_key"])
                except RedisError:
                    pass  # 无法删除时等待短时标记过期。
            if entry["lease"] is not None:
                entry["lease"].release()


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    allowed = logging.Filter("feishu_mailbox")
    for item in [logging.getLogger(), *logging.Logger.manager.loggerDict.values()]:
        if isinstance(item, logging.Logger):
            for handler in item.handlers:
                handler.addFilter(allowed)


def main() -> int:
    configure_logging()
    stop = threading.Event()
    scheduler = None
    redis_client = legacy_redis = None
    heartbeat_thread = None

    def shutdown(_signal, _frame):
        stop.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        _redis_database(os.environ["FEISHU_REDIS_URL"], 3)
        _redis_database(os.environ["FEISHU_LEGACY_REDIS_URL"], 0)
        legacy_redis = Redis.from_url(os.environ["FEISHU_LEGACY_REDIS_URL"], decode_responses=True,
                                      socket_timeout=3, socket_connect_timeout=3)
        redis_client = Redis.from_url(os.environ["FEISHU_REDIS_URL"], decode_responses=True,
                                      socket_timeout=3, socket_connect_timeout=3)
        scheduler = MailboxScheduler(os.environ, redis_client=redis_client, legacy_redis=legacy_redis)

        def heartbeat() -> None:
            while not stop.wait(15):
                scheduler.renew_leases()

        heartbeat_thread = threading.Thread(target=heartbeat, name="mailbox-account-lease", daemon=True)
        heartbeat_thread.start()
        while not stop.is_set():
            try:
                scheduler.tick()
            except Exception:
                logger.error("邮箱调度本轮未确认完成，保留任务与检查点")
            # 业务仍顺序执行；等待期每秒检查手动标记，不另建业务线程。
            stop.wait(1)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        logger.error("邮箱执行器配置或交接检查未通过，未启动轮询")
        return 1
    finally:
        stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=2)
        if scheduler is not None:
            scheduler.close()
        for connection in (redis_client, legacy_redis):
            if connection is not None:
                connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
