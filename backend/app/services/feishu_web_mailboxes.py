"""网站邮箱配置与授权码密文统一存入 Base，本地文件仅供现有采集器执行。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import date, datetime
from datetime import time as datetime_time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from redis import Redis
from redis.exceptions import LockError

from app.integrations.email.imap_collector import test_connection
from app.integrations.email.smtp_sender import SMTPConfig
from app.integrations.email.smtp_sender import test_connection as test_smtp_connection
from app.integrations.feishu import FeishuError
from app.services.feishu_recruitment import _plain, mailbox_scope, person_ids

logger = logging.getLogger(__name__)
_FIELDS = ["邮箱地址", "用途", "飞书所有人", "默认分配负责人", "允许代理人员", "旧连接编号",
           "迁入启用", "归属确认状态", "IMAP主机", "IMAP端口", "IMAP加密方式", "收件文件夹",
           "发件人筛选", "拉取起始日期", "自动拉取设置", "连接状态",
           "IMAP授权码密文", "拉取间隔秒数"]
_SMTP_FIELDS = ("SMTP主机", "SMTP端口", "SMTP加密方式", "SMTP登录账号", "发件名称", "SMTP授权码密文")
_SMTP_ENCRYPTION = {"隐式TLS": "ssl", "ssl": "ssl", "STARTTLS": "starttls", "starttls": "starttls"}
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_DAILY_REPORT_TIMES = ((18, 30), (19, 0), (20, 0))
_FINAL_REPORT_GRACE_SECONDS = 10 * 60


class MailboxSettings(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: str = Field(min_length=3, max_length=256, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    imap_host: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9.-]+$")
    imap_port: int = Field(default=993, ge=1, le=65535)
    sender_allowlist: str = Field(default="cv@service.bosszhipin.com", min_length=3, max_length=1024)
    sync_start_date: date
    owner_open_id: str | None = Field(default=None, pattern=r"^ou_[A-Za-z0-9]+$")
    password: SecretStr | None = Field(default=None, max_length=4096)
    is_enabled: bool = True
    automatic: bool = False
    interval_seconds: int = Field(default=300, ge=60, le=86400)


class SmtpSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    smtp_host: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9.-]+$")
    smtp_port: int = Field(default=465, ge=1, le=65535)
    encryption: Literal["ssl", "starttls"] = "ssl"
    username: str = Field(min_length=1, max_length=256, pattern=r"^[^\r\n]+$")
    from_email: str = Field(min_length=3, max_length=256, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    from_name: str = Field(default="", max_length=256, pattern=r"^[^\r\n]*$")
    password: SecretStr | None = Field(default=None, max_length=4096)


class MailboxService:
    def __init__(self, runtime, *, tables: dict, env, worker, connections: dict) -> None:
        self.runtime, self.tables, self.worker, self.connections = runtime, tables, worker, connections
        self.env = dict(env)
        backend = Path(__file__).resolve().parents[2]
        self.directory = Path(env.get("FEISHU_MAILBOX_CONFIG_DIR") or backend / ".feishu-mailboxes")
        self.schema_path = env.get("FEISHU_TABLE_SCHEMA_PATH") or str(
            backend.parent / "skills/shiguang-recruitment/references/table-schema.json")
        self.managers = frozenset(json.loads(env.get("FEISHU_LLM_MANAGER_OPEN_IDS", "[]")))
        # 日常入口使用已整理的视图 ID，仍由原表和飞书高级权限提供数据。
        self.daily_views = json.loads(Path(self.schema_path).read_text()).get("daily_views", [])
        self.embedded = not (env.get("FEISHU_MAILBOX_MANIFEST_FILE") or env.get("FEISHU_MAILBOX_CONFIG_FILE"))
        target = urlsplit(env["FEISHU_REDIS_URL"])
        # 本地副本已独立运行，复用本机 db0 的原账号锁；远程交接由部署配置显式指定。
        self.legacy_url = env.get("FEISHU_LEGACY_REDIS_URL") or urlunsplit(target._replace(path="/0"))
        self._stop = threading.Event()
        self._heartbeat_stop = threading.Event()
        self._thread = None
        self._scheduler = None
        self._fingerprint = {}
        self._heartbeat_thread = None
        self._next_cloud_refresh = 0.0
        self._next_daily_report_check = 0.0

    def _load(self, connection_id: str) -> dict:
        if re.fullmatch(r"rec[A-Za-z0-9_-]{1,100}", connection_id) is None:
            raise HTTPException(404, "邮箱连接不存在")
        try:
            row = self.runtime.client.get_record(self.tables["邮箱连接"], connection_id)
        except FeishuError as exc:
            if exc.code == 1254043 or exc.http_status == 404:
                raise HTTPException(404, "邮箱连接不存在") from None
            raise
        if row["fields"].get("用途") != "收件":
            raise HTTPException(404, "该记录不是收件邮箱")
        return row["fields"]

    def _authorize(self, open_id: str, fields: dict) -> None:
        self.runtime._member(open_id)
        # 邮箱设置只向唯一所有人开放，招聘角色不授予他人地址、授权码及测试状态的访问权。
        if person_ids(fields.get("飞书所有人")) != {open_id}:
            raise HTTPException(404, "该邮箱不在本人配置范围内")

    def _self_settings(self, open_id: str, body: MailboxSettings) -> MailboxSettings:
        self.runtime._member(open_id)
        if body.owner_open_id is not None and body.owner_open_id != open_id:
            raise HTTPException(403, "邮箱所有人必须为当前飞书登录本人")
        return body.model_copy(update={"owner_open_id": open_id})

    def _config_path(self, connection_id: str) -> Path:
        return self.directory / f"{connection_id}.json"

    def _config(self, connection_id: str, fields: dict | None = None) -> dict | None:
        fields = fields if fields is not None else self._load(connection_id)
        encrypted = _plain(fields.get("IMAP授权码密文"))
        if encrypted:
            try:
                payload = json.loads(self._cipher().decrypt(encrypted.encode()))
                config = payload["config"]
                if payload["connection_id"] != connection_id or payload["app_id"] != self.runtime.app_id:
                    raise ValueError
                # 密文同时绑定连接目标，直接修改 Base 主机或所有人后须在网页重新保存授权。
                expected = {"邮箱地址": config["email"], "IMAP主机": config["imap_host"],
                            "IMAP端口": str(config["imap_port"]), "收件文件夹": config["folder"],
                            "发件人筛选": ",".join(config["sender_allowlist"]),
                            "拉取起始日期": config["start_date"]}
                if (any(_plain(fields.get(name)) != value for name, value in expected.items())
                        or person_ids(fields.get("飞书所有人")) != ({config["owner_open_id"]} if config["owner_open_id"] else set())
                        or int(fields.get("拉取间隔秒数") or 300) != config["interval_seconds"]):
                    raise ValueError
                if not config["owner_open_id"]:
                    return None
                config["cloud_version"] = hashlib.sha256(encrypted.encode()).hexdigest()
                return config
            except (InvalidToken, ValueError, KeyError, TypeError):
                raise HTTPException(409, "邮箱授权配置与飞书连接信息不一致，请在网站重新保存") from None
        if self.embedded:
            return None
        path = self._config_path(connection_id)
        if not path.exists():
            return None
        try:
            return json.loads(self.worker._restricted_file(str(path)).read_text())
        except (OSError, ValueError, self.worker.MailboxError):
            raise HTTPException(503, "邮箱授权配置无法读取，请核对项目配置目录") from None

    @staticmethod
    def _atomic(path: Path, data: str) -> None:
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _cipher(self) -> Fernet:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = self.directory / "mailbox.key"
        encryption_key = self.env.get("FEISHU_LLM_ENCRYPTION_KEY")
        if key_file := self.env.get("FEISHU_LLM_ENCRYPTION_KEY_FILE"):
            encryption_key = self.worker._restricted_file(key_file).read_text().strip()
        if encryption_key:
            cipher = Fernet(encryption_key.encode())
            if not key.exists() or key.read_text() != encryption_key:
                self._atomic(key, encryption_key)
            return cipher
        if not key.exists():
            # 多个邮箱首次同时保存时共用一把主密钥，原子落盘后其他请求才可读取。
            with self.runtime.redis.lock(f"{self.runtime.prefix}:mailbox-key", timeout=30, blocking_timeout=3):
                if not key.exists():
                    self._atomic(key, Fernet.generate_key().decode())
        return Fernet(self.worker._restricted_file(str(key)).read_bytes())

    def _public(self, connection_id: str, fields: dict, open_id: str) -> dict:
        self._authorize(open_id, fields)
        configuration_error = ""
        try:
            config = self._config(connection_id, fields)
        except HTTPException as exc:
            config, configuration_error = None, exc.detail
        owners = fields.get("飞书所有人") or []
        scope = mailbox_scope(self.runtime.app_id, connection_id)
        ready = not configuration_error and bool(self.runtime.redis.get(f"{scope}:ready"))
        port = _plain(fields.get("IMAP端口")).strip()
        return {
            "id": connection_id, "email": _plain(fields.get("邮箱地址")),
            "imap_host": _plain(fields.get("IMAP主机")),
            "imap_port": int(port) if port.isdigit() and 1 <= int(port) <= 65535 else 993,
            "folder": _plain(fields.get("收件文件夹")) or "INBOX",
            "sender_allowlist": _plain(fields.get("发件人筛选")),
            "sync_start_date": _plain(fields.get("拉取起始日期")),
            "owners": [{"id": person["id"], "name": person.get("name", person["id"])} for person in owners],
            "is_enabled": fields.get("迁入启用") is True,
            "automatic": _plain(fields.get("自动拉取设置")) == "启用",
            "interval_seconds": config.get("interval_seconds", 300) if config else 300,
            "credentials_configured": bool(_plain(fields.get("IMAP授权码密文"))) or config is not None,
            "worker_ready": ready,
            "connection_status": configuration_error or _plain(fields.get("连接状态")),
            "can_edit": True,
            "configuration_writable": self.embedded,
            "can_pull": ready and fields.get("迁入启用") is True
                        and _plain(fields.get("归属确认状态")) == "已确认"
                        and person_ids(owners) == {open_id},
            "last_run": json.loads(self.runtime.redis.get(f"{scope}:last-run") or "null"),
            "feishu_url": f"{self.runtime.base_url}?table={self.tables['邮箱连接']}&record={connection_id}",
        }

    def list(self, open_id: str) -> dict:
        self.runtime._member(open_id)
        rows = self.runtime.client.search_records(self.tables["邮箱连接"], {
            "conjunction": "and", "conditions": [{"field_name": "飞书所有人", "operator": "contains", "value": [open_id]}],
        }, field_names=_FIELDS)
        items = [self._public(row["record_id"], row["fields"], open_id) for row in rows
                 if row["fields"].get("用途") == "收件"
                 and person_ids(row["fields"].get("飞书所有人")) == {open_id}]
        # 只定向读取本人显示名，返回后再次核对企业和身份，避免把其他员工列为可选所有人。
        members = self.runtime.client.search_records(self.runtime.members_table, {
            "conjunction": "and", "conditions": [
                {"field_name": "企业标识", "operator": "is", "value": [self.runtime.tenant_key]},
                {"field_name": "应用内用户标识", "operator": "is", "value": [open_id]},
            ],
        }, field_names=["企业标识", "应用内用户标识", "飞书人员"])
        name = open_id
        for row in members:
            fields = row["fields"]
            if (_plain(fields.get("企业标识")) == self.runtime.tenant_key
                    and _plain(fields.get("应用内用户标识")) == open_id):
                name = next((person.get("name", open_id) for person in fields.get("飞书人员", [])
                             if person.get("id") == open_id), open_id)
                break
        return {"items": items, "members": [{"id": open_id, "name": name}], "can_manage_all": False,
                "feishu_url": ""}

    def get(self, open_id: str, connection_id: str) -> dict:
        fields = self._load(connection_id)
        self._authorize(open_id, fields)
        return self._public(connection_id, fields, open_id)

    def _smtp_fields(self) -> None:
        definitions = self.runtime._schema(self.tables["邮箱连接"], {})
        invalid = [name for name in _SMTP_FIELDS if name not in definitions or definitions[name].get("type") != 1]
        if invalid:
            raise HTTPException(503, "飞书邮箱连接缺少文本字段或类型不符：" + "、".join(invalid))

    def _smtp_saved(self, open_id: str, connection_id: str, fields: dict) -> dict:
        encrypted = _plain(fields.get("SMTP授权码密文"))
        if not encrypted:
            raise HTTPException(409, "请先保存该邮箱的 SMTP 发件配置和授权码")
        try:
            payload = json.loads(self._cipher().decrypt(encrypted.encode()))
            config = payload["config"]
            if (payload["app_id"] != self.runtime.app_id or payload["connection_id"] != connection_id
                    or payload["owner_open_id"] != open_id):
                raise ValueError
            settings = SmtpSettings.model_validate(config)
            if not settings.password or not settings.password.get_secret_value():
                raise ValueError
            expected = {"SMTP主机": settings.smtp_host, "SMTP端口": str(settings.smtp_port),
                        "SMTP登录账号": settings.username,
                        "发件名称": settings.from_name, "邮箱地址": settings.from_email}
            if (any(_plain(fields.get(name)) != value for name, value in expected.items())
                    or _SMTP_ENCRYPTION.get(_plain(fields.get("SMTP加密方式"))) != settings.encryption):
                raise ValueError
            return config
        except (InvalidToken, ValueError, KeyError, TypeError):
            raise HTTPException(409, "SMTP 授权配置与飞书连接信息不一致，请重新保存发件配置") from None

    def get_smtp(self, open_id: str, connection_id: str) -> dict:
        fields = self._load(connection_id)
        self._authorize(open_id, fields)
        self._smtp_fields()
        error = ""
        configured = False
        if _plain(fields.get("SMTP授权码密文")):
            try:
                self._smtp_saved(open_id, connection_id, fields)
                configured = True
            except HTTPException as exc:
                error = exc.detail
        port = _plain(fields.get("SMTP端口"))
        encryption = _SMTP_ENCRYPTION.get(_plain(fields.get("SMTP加密方式")), "ssl")
        return {"id": connection_id, "email": _plain(fields.get("邮箱地址")),
                "smtp_host": _plain(fields.get("SMTP主机")),
                "smtp_port": int(port) if port.isdigit() and 1 <= int(port) <= 65535 else 465,
                "encryption": encryption,
                "username": _plain(fields.get("SMTP登录账号")), "from_email": _plain(fields.get("邮箱地址")),
                "from_name": _plain(fields.get("发件名称")), "credentials_configured": configured,
                "configuration_error": error}

    def save_smtp(self, open_id: str, connection_id: str, body: SmtpSettings) -> dict:
        with self.runtime.redis.lock(f"{self.runtime.prefix}:mailbox-config:{connection_id}", timeout=90, blocking_timeout=0):
            fields = self._load(connection_id)
            self._authorize(open_id, fields)
            self._smtp_fields()
            email = _plain(fields.get("邮箱地址"))
            if body.from_email.casefold() != email.casefold():
                raise HTTPException(400, "发件地址必须使用当前已核对的收件邮箱地址")
            body = body.model_copy(update={"from_email": email})
            secret = body.password.get_secret_value() if body.password else ""
            if not secret:
                previous = self._smtp_saved(open_id, connection_id, fields)
                if any(previous[name] != getattr(body, name) for name in
                       ("smtp_host", "smtp_port", "encryption", "username", "from_email")):
                    raise HTTPException(400, "变更 SMTP 服务器、加密方式或登录账号时，请重新填写授权码")
                secret = previous["password"]
            config = {**body.model_dump(exclude={"password"}), "password": secret}
            encrypted = self._cipher().encrypt(json.dumps({"app_id": self.runtime.app_id,
                "connection_id": connection_id, "owner_open_id": open_id, "config": config}, ensure_ascii=False).encode()).decode()
            changes = {"SMTP主机": body.smtp_host, "SMTP端口": str(body.smtp_port),
                       "SMTP加密方式": "隐式TLS" if body.encryption == "ssl" else "STARTTLS", "SMTP登录账号": body.username,
                       "发件名称": body.from_name, "SMTP授权码密文": encrypted}
            # SMTP 授权独立于收件凭证，写入后逐字段读回确认，结果未知时继续核对原记录。
            try:
                self.runtime.client.update_record(self.tables["邮箱连接"], connection_id, changes)
            except FeishuError as exc:
                if not exc.outcome_unknown:
                    raise
            observed = self._load(connection_id)
            if any(_plain(observed.get(name)) != value for name, value in changes.items()):
                raise HTTPException(409, "SMTP 发件配置尚未读回，请刷新后核对飞书记录")
            self._authorize(open_id, observed)
        return self.get_smtp(open_id, connection_id)

    def smtp_config(self, open_id: str, connection_id: str) -> SMTPConfig:
        """候选人发件仅复用本人邮箱当前已验证配置，明文密码只交给现有 SMTP 发送器。"""
        fields = self._load(connection_id)
        self._authorize(open_id, fields)
        self._smtp_fields()
        config = self._smtp_saved(open_id, connection_id, fields)
        return SMTPConfig(host=config["smtp_host"], port=config["smtp_port"],
                          use_tls=config["encryption"] == "starttls", username=config["username"],
                          password=config["password"], from_email=config["from_email"], from_name=config["from_name"])

    def test_smtp(self, open_id: str, connection_id: str) -> dict:
        with self.runtime.redis.lock(f"{self.runtime.prefix}:mailbox-config:{connection_id}", timeout=60, blocking_timeout=0):
            config = self.smtp_config(open_id, connection_id)
            ok, _ = test_smtp_connection(config)
            # 服务端认证错误可能含账号或响应原文，网站只返回固定测试结论。
            return {"ok": ok, "message": "SMTP 连接成功，已验证登录" if ok else "SMTP 连接失败，请核对服务器和授权码"}

    def save(self, open_id: str, connection_id: str, body: MailboxSettings) -> dict:
        body = self._self_settings(open_id, body)
        if not self.embedded:
            raise HTTPException(409, "当前邮箱使用外置采集配置，请在部署所绑定的受控清单中维护")
        senders = [value.strip() for value in body.sender_allowlist.split(",") if value.strip()]
        if not senders or any(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", sender) is None for sender in senders):
            raise HTTPException(400, "请填写明确的招聘来信地址，多个地址用英文逗号分隔")
        with self.runtime.redis.lock(f"{self.runtime.prefix}:mailbox-config:{connection_id}", timeout=90, blocking_timeout=0):
            fields = self._load(connection_id)
            self._authorize(open_id, fields)
            email = _plain(fields.get("邮箱地址"))
            if email.casefold() != body.email.casefold():
                raise HTTPException(400, "已有连接的邮箱地址用于增量去重，请通过新增连接配置其他邮箱")
            cipher = self._cipher()
            secret = body.password.get_secret_value() if body.password else ""
            previous = self._config(connection_id, fields) if not secret else None
            if (previous and not secret and (previous["imap_host"] != body.imap_host
                    or previous["imap_port"] != body.imap_port or previous["owner_open_id"] != body.owner_open_id)):
                raise HTTPException(400, "变更收件服务器或邮箱负责人时，请重新填写授权码")
            if not secret and previous:
                try:
                    secret = cipher.decrypt(previous["password_encrypted"].encode()).decode()
                except (InvalidToken, KeyError):
                    raise HTTPException(400, "邮箱授权码无法解密，请重新填写") from None
            if not secret:
                raise HTTPException(400, "请填写邮箱 IMAP 授权码或密码")
            legacy_id = _plain(fields.get("旧连接编号")) or connection_id
            config = {"email": email, "password_encrypted": cipher.encrypt(secret.encode()).decode(),
                      "legacy_account_id": legacy_id, "website_authorized": True,
                      "imap_host": body.imap_host, "imap_port": body.imap_port, "imap_ssl": True,
                      "folder": "INBOX", "sender_allowlist": senders, "owner_open_id": body.owner_open_id,
                      "start_date": body.sync_start_date.isoformat(), "interval_seconds": body.interval_seconds}
            config["cloud_managed"] = True
            encrypted = cipher.encrypt(json.dumps({"app_id": self.runtime.app_id,
                "connection_id": connection_id, "config": config}, ensure_ascii=False).encode()).decode()
            changes = {"飞书所有人": [{"id": body.owner_open_id}],
                       "默认分配负责人": [{"id": body.owner_open_id}], "归属确认状态": "已确认",
                       "旧连接编号": legacy_id, "迁入启用": body.is_enabled, "IMAP主机": body.imap_host,
                       "IMAP端口": str(body.imap_port), "IMAP加密方式": "隐式TLS", "收件文件夹": "INBOX",
                       "发件人筛选": ",".join(senders), "拉取起始日期": body.sync_start_date.isoformat(),
                       "自动拉取设置": "启用" if body.automatic else "停用",
                       "IMAP授权码密文": encrypted,
                       "拉取间隔秒数": body.interval_seconds,
                       "凭据保管位置": "飞书邮箱连接表（加密）", "凭据引用": connection_id,
                       "连接状态": "已配置，待测试"}
            # 先落元数据再启用凭据快照。中断时现有执行器会因快照不匹配停止本轮。
            try:
                self.runtime.client.update_record(self.tables["邮箱连接"], connection_id, changes)
            except FeishuError as exc:
                if not exc.outcome_unknown:
                    raise
            observed = self._load(connection_id)
            for name, expected in changes.items():
                actual = person_ids(observed.get(name)) if name in {"飞书所有人", "默认分配负责人"} else (
                    int(observed.get(name) or 0) if name == "拉取间隔秒数" else
                    observed.get(name) if name == "迁入启用" else _plain(observed.get(name)))
                if actual != ({body.owner_open_id} if isinstance(expected, list) else expected):
                    raise HTTPException(409, "邮箱设置尚未读回，请刷新后核对飞书记录")
            config["cloud_version"] = hashlib.sha256(encrypted.encode()).hexdigest()
            self._atomic(self._config_path(connection_id), json.dumps(config, ensure_ascii=False))
            self.runtime.redis.delete(f"{mailbox_scope(self.runtime.app_id, connection_id)}:ready")
        return self._public(connection_id, observed, open_id)

    def test(self, open_id: str, connection_id: str) -> dict:
        with self.runtime.redis.lock(f"{self.runtime.prefix}:mailbox-config:{connection_id}", timeout=60, blocking_timeout=0):
            fields = self._load(connection_id)
            self._authorize(open_id, fields)
            config = self._config(connection_id)
            if not config:
                raise HTTPException(400, "请先保存该邮箱的 IMAP 授权码")
            if (_plain(fields.get("IMAP主机")) != config["imap_host"]
                    or _plain(fields.get("IMAP端口")) != str(config["imap_port"])
                    or _plain(fields.get("邮箱地址")) != config["email"]):
                raise HTTPException(409, "飞书连接目标已变化，请重新保存并核对配置")
            try:
                secret = self._cipher().decrypt(config["password_encrypted"].encode()).decode()
            except (InvalidToken, KeyError):
                raise HTTPException(400, "邮箱授权码无法解密，请重新填写") from None
            ok, _ = test_connection(host=config["imap_host"], port=config["imap_port"], ssl=True,
                                   email=config["email"], password=secret, timeout=15)
            message = "连接成功，已验证收件箱访问" if ok else "连接失败，请核对 IMAP 服务与邮箱授权码"
            self.runtime.client.update_record(self.tables["邮箱连接"], connection_id, {"连接状态": message})
            return {"ok": ok, "message": message}

    def create(self, open_id: str, body: MailboxSettings) -> dict:
        body = self._self_settings(open_id, body)
        if not self.embedded:
            raise HTTPException(409, "当前邮箱使用外置采集配置，请在部署所绑定的受控清单中维护")
        if not body.password or not body.password.get_secret_value():
            raise HTTPException(400, "新增收件邮箱需要填写 IMAP 授权码")
        senders = [value.strip() for value in body.sender_allowlist.split(",") if value.strip()]
        if not senders or any(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", sender) is None for sender in senders):
            raise HTTPException(400, "请填写明确的招聘来信地址，多个地址用英文逗号分隔")
        digest = hashlib.sha256(body.email.casefold().encode()).hexdigest()
        key = f"{self.runtime.prefix}:mailbox-create:{digest}"
        with self.runtime.redis.lock(f"{key}:lock", timeout=90, blocking_timeout=0):
            # 邮箱地址作为收件连接唯一键，重试先读回，已有连接保留原来的增量游标。
            rows = self.runtime.client.search_records(self.tables["邮箱连接"], field_names=["邮箱地址", "用途"])
            matching = [row for row in rows if row["fields"].get("用途") == "收件"
                        and _plain(row["fields"].get("邮箱地址")).casefold() == body.email.casefold()]
            if len(matching) > 1:
                raise HTTPException(409, "飞书存在重复收件连接，请先核对")
            if matching:
                self.runtime.redis.delete(key)
                return self.save(open_id, matching[0]["record_id"], body)
            if self.runtime.redis.get(key):
                raise HTTPException(409, "上次新建连接结果尚未确认，请刷新飞书后核对")
            self.runtime.redis.set(key, "pending", nx=True)
            try:
                row = self.runtime.client.create_record(self.tables["邮箱连接"], {
                    "迁移键": f"web-mailbox:{digest}", "邮箱地址": body.email, "用途": "收件",
                    "飞书所有人": [{"id": body.owner_open_id}], "迁入启用": False,
                    "IMAP主机": body.imap_host, "IMAP端口": str(body.imap_port),
                })
            except FeishuError as exc:
                if not exc.outcome_unknown:
                    self.runtime.redis.delete(key)
                raise
            self.runtime.redis.delete(key)
            return self.save(open_id, row["record_id"], body)

    def _reload_scheduler(self, legacy_redis) -> None:
        if time.monotonic() >= self._next_cloud_refresh:
            # 飞书作为配置源，定期刷新执行快照，让直接在表里改的开关与设置也能生效。
            self._next_cloud_refresh = time.monotonic() + 30
            rows = self.runtime.client.search_records(self.tables["邮箱连接"], field_names=_FIELDS)
            valid = set()
            for row in rows:
                fields = row["fields"]
                if fields.get("用途") != "收件" or not _plain(fields.get("IMAP授权码密文")):
                    continue
                try:
                    with self.runtime.redis.lock(f"{self.runtime.prefix}:mailbox-config:{row['record_id']}", timeout=45, blocking_timeout=1):
                        config = self._config(row["record_id"], self._load(row["record_id"]))
                        if config is None:
                            continue
                        path = self._config_path(row["record_id"])
                        content = json.dumps(config, ensure_ascii=False)
                        if not path.exists() or path.read_text() != content:
                            self._atomic(path, content)
                        valid.add(row["record_id"])
                except LockError:
                    valid.add(row["record_id"])
                    continue
                except HTTPException:
                    logger.error("邮箱连接授权需要重新保存：%s", row["record_id"])
                    continue
            for path in self.directory.glob("rec*.json"):
                if path.stem not in valid and json.loads(path.read_text()).get("cloud_managed"):
                    with self.runtime.redis.lock(f"{self.runtime.prefix}:mailbox-config:{path.stem}", timeout=45, blocking_timeout=1):
                        try:
                            current = self._config(path.stem)
                        except HTTPException as exc:
                            if exc.status_code not in {404, 409}:
                                raise
                            current = None
                        if current is not None:
                            continue
                        path.unlink(missing_ok=True)
                        self.connections.pop(path.stem, None)
                        self.runtime.redis.delete(f"{mailbox_scope(self.runtime.app_id, path.stem)}:ready")
        paths = sorted(self.directory.glob("rec*.json")) if self.directory.exists() else []
        fingerprints = {path.stem: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
        if fingerprints == self._fingerprint:
            return
        if paths:
            manifest = []
            admin_ids = []
            for row in self.runtime.client.search_records(self.runtime.members_table,
                    field_names=["招聘角色", "启用", "应用内用户标识"]):
                if row["fields"].get("招聘角色") == "招聘管理员" and row["fields"].get("启用") is True:
                    value = _plain(row["fields"].get("应用内用户标识"))
                    if value.startswith("ou_"):
                        admin_ids.append(value)
            for path in paths:
                config = json.loads(self.worker._restricted_file(str(path)).read_text())
                manifest.append({"connection_id": path.stem, "owner_open_id": config["owner_open_id"],
                                 "start_date": config["start_date"], "config_file": str(path),
                                 "key_file": str(self.directory / "mailbox.key")})
                self.connections[path.stem] = {"connection_id": path.stem,
                                               "owner_open_id": config["owner_open_id"]}
            manifest_path = self.directory / "manifest.json"
            self._atomic(manifest_path, json.dumps({"connections": manifest}))
            env = {**self.env, "FEISHU_MAILBOX_MANIFEST_FILE": str(manifest_path),
                   "FEISHU_TABLE_SCHEMA_PATH": self.schema_path,
                   "FEISHU_ADMIN_OPEN_IDS": json.dumps(admin_ids),
                   "FEISHU_MAILBOX_NOTIFY_ENABLED": self.env.get("FEISHU_MAILBOX_NOTIFY_ENABLED", "0"),
                   "FEISHU_MAILBOX_INTERVAL_SECONDS": "300"}
            updated = self.worker.MailboxScheduler(env, redis_client=self.runtime.redis, legacy_redis=legacy_redis)
            updated.stop_event = self._stop
            old = {entry["env"]["FEISHU_MAILBOX_CONNECTION_ID"]: entry for entry in self._scheduler.entries} if self._scheduler else {}
            for index, entry in enumerate(updated.entries):
                connection_id = entry["env"]["FEISHU_MAILBOX_CONNECTION_ID"]
                if connection_id in old and fingerprints[connection_id] == self._fingerprint.get(connection_id):
                    updated.entries[index] = old.pop(connection_id)
                    continue
                entry["interval"] = entry["config"].get("interval_seconds", 300)
            if self._scheduler:
                self._scheduler.entries = list(old.values())
                self._scheduler.close()
            self._scheduler = updated
            self.connections.update({entry["env"]["FEISHU_MAILBOX_CONNECTION_ID"]: {
                "connection_id": entry["env"]["FEISHU_MAILBOX_CONNECTION_ID"],
                "owner_open_id": entry["env"]["FEISHU_MAILBOX_OWNER_OPEN_ID"],
            } for entry in updated.entries})
        elif self._scheduler:
            self._scheduler.close()
            self._scheduler = None
        self._fingerprint = fingerprints

    def _daily_report_key(self, report_day: date, cutoff: tuple[int, int]) -> str:
        slot = f"{cutoff[0]:02d}{cutoff[1]:02d}"
        return f"{self.runtime.prefix}:daily-resume-report:{slot}-original-title:{report_day.isoformat()}"

    def _daily_resume_snapshot(
        self, report_day: date, cutoff: tuple[int, int],
    ) -> tuple[list[tuple[str, int]], int, list[str]]:
        start = datetime.combine(report_day, datetime_time.min, tzinfo=_SHANGHAI)
        cutoff_at = datetime.combine(report_day, datetime_time(*cutoff), tzinfo=_SHANGHAI)
        start_millis, cutoff_millis = int(start.timestamp() * 1000), int(cutoff_at.timestamp() * 1000)
        source_rows = self.runtime.client.search_records(
            self.tables["投递来源"], field_names=["接收时间", "原始职位名"])
        counts = {}
        record_ids = []
        for row in source_rows:
            fields = row["fields"]
            received_at = fields.get("接收时间")
            if type(received_at) is not int or not start_millis <= received_at <= cutoff_millis:
                continue
            # 原始职位名由 BOSS 附件文件名【】内容解析而来，日报不再经过标准岗位归并。
            title = _plain(fields.get("原始职位名")).strip() or "岗位名称缺失"
            counts[title] = counts.get(title, 0) + 1
            record_ids.append(row["record_id"])
        return (sorted(counts.items(), key=lambda item: (-item[1], item[0])),
                sum(counts.values()), sorted(record_ids))

    def _daily_resume_report_card(
        self, report_day: date, cutoff: tuple[int, int], rows: list[tuple[str, int]], total: int,
    ) -> dict:
        inbox_view = next((view for view in self.daily_views
                           if view["table_name"] == "投递来源" and view["name"] == "简历收件箱"), None)
        inbox_url = f"{self.runtime.base_url}?table={self.tables['投递来源']}"
        if inbox_view:
            inbox_url += f"&view={inbox_view['view_id']}"
        cutoff_text = f"{cutoff[0]:02d}:{cutoff[1]:02d}"
        details = "\n".join(f"{title}　**{count} 份**" for title, count in rows) or "今日没有新简历"
        return {
            "schema": "2.0",
            "card_link": {"url": inbox_url},
            "config": {"width_mode": "compact", "summary": {"content": f"今日简历统计 · {total} 份"}},
            "header": {
                "title": {"tag": "plain_text", "content": (
                    f"今日简历统计｜{report_day.month}月{report_day.day}日 {cutoff_text}")},
                "template": "blue",
                "icon": {"tag": "standard_icon", "token": "hirelogo_colorful"},
            },
            "body": {
                "direction": "vertical", "padding": "12px 12px 20px 12px", "vertical_spacing": "8px",
                "elements": [
                    {"tag": "markdown", "content": (
                        f"<font color='grey'>统计时段</font> 00:00–{cutoff_text}\n"
                        f"<font color='grey'>共收到</font> **{total} 份**")},
                    {"tag": "hr"},
                    {"tag": "markdown", "content": details},
                ],
            },
        }

    def _daily_report_baseline_ids(self, report_day: date, cutoff_index: int) -> list[str] | None:
        """失败中的前序时点先重试，确定失败后回退到最近可能已送达的快照。"""
        for previous_cutoff in reversed(_DAILY_REPORT_TIMES[:cutoff_index]):
            raw = self.runtime.redis.get(self._daily_report_key(report_day, previous_cutoff))
            if raw is None:
                continue
            try:
                state = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(state, dict):
                continue
            if state.get("state") == "failed":
                if type(state.get("attempts")) is int and state["attempts"] < 3:
                    return None
                continue
            if state.get("state") not in {"sending", "sent", "unknown", "skipped"}:
                continue
            record_ids = state.get("record_ids")
            if (isinstance(record_ids, list)
                    and all(isinstance(value, str) for value in record_ids)):
                return record_ids
            return self._daily_resume_snapshot(report_day, previous_cutoff)[2]
        return []

    def _send_daily_resume_report_at(
        self, now: datetime, chat_id: str, cutoff: tuple[int, int],
    ) -> None:
        report_day = now.date()
        key = self._daily_report_key(report_day, cutoff)
        try:
            with self.runtime.redis.lock(f"{key}:lock", timeout=120, blocking_timeout=0):
                raw = self.runtime.redis.get(key)
                state = None
                if raw is not None:
                    try:
                        state = json.loads(raw)
                    except (TypeError, ValueError):
                        state = None
                    if not isinstance(state, dict) or state.get("state") not in {
                            "sending", "sent", "unknown", "failed", "skipped"}:
                        # 防重凭证损坏时无法证明消息未发送，按未知结果隔离。
                        self.runtime.redis.set(key, json.dumps({"state": "unknown"}))
                        return
                    if state["state"] == "sending":
                        self.runtime.redis.set(key, json.dumps({**state, "state": "unknown"}))
                        return
                    if state["state"] in {"sent", "unknown"}:
                        return
                    if state["state"] == "skipped":
                        cutoff_at = datetime.combine(report_day, datetime_time(*cutoff), tzinfo=_SHANGHAI)
                        if (cutoff != _DAILY_REPORT_TIMES[-1]
                                or now.timestamp() > cutoff_at.timestamp() + _FINAL_REPORT_GRACE_SECONDS):
                            return
                        # 最后一个时点在邮箱轮询宽限期内继续观察晚入表记录。
                        state = None
                    if state is not None:
                        attempts = state.get("attempts")
                        retry_at = state.get("retry_at", 0)
                        if (type(attempts) is not int or attempts < 1 or attempts >= 3
                                or type(retry_at) is not int or retry_at > int(now.timestamp())):
                            return
                attempts = (state["attempts"] if state else 0) + 1
                cutoff_index = _DAILY_REPORT_TIMES.index(cutoff)
                previous_cutoff = _DAILY_REPORT_TIMES[cutoff_index - 1] if cutoff_index else None
                rows, total, record_ids = self._daily_resume_snapshot(report_day, cutoff)
                if previous_cutoff:
                    previous_ids = self._daily_report_baseline_ids(report_day, cutoff_index)
                    if previous_ids is None:
                        return
                    if not set(record_ids).difference(previous_ids):
                        # 后续时点比较实际入表记录，晚到的邮箱数据仍会在下一时点触发播报。
                        self.runtime.redis.set(key, json.dumps({
                            "state": "skipped", "total": total, "record_ids": record_ids,
                        }))
                        return
                card = self._daily_resume_report_card(report_day, cutoff, rows, total)
                slot = f"{cutoff[0]:02d}{cutoff[1]:02d}"
                uuid = hashlib.sha256(
                    f"daily-resume-report:{slot}-original-title:{report_day.isoformat()}:{chat_id}".encode()
                ).hexdigest()[:32]
                sending = {"state": "sending", "attempts": attempts, "uuid": uuid,
                           "total": total, "record_ids": record_ids}
                if not self.runtime.redis.set(key, json.dumps(sending)):
                    return
                try:
                    result = self.runtime.client.send_group_card_message(chat_id, card, uuid)
                except FeishuError as exc:
                    failed = {**sending, "state": "unknown" if exc.outcome_unknown else "failed"}
                    if not exc.outcome_unknown and attempts < 3:
                        failed["retry_at"] = int(now.timestamp()) + 300
                    if type(exc.code) is int:
                        failed["code"] = exc.code
                    if type(exc.http_status) is int:
                        failed["http_status"] = exc.http_status
                    self.runtime.redis.set(key, json.dumps(failed))
                    return
                except Exception:
                    # 已进入外部发送调用后发生异常，结果不可证明，禁止自动重发。
                    self.runtime.redis.set(key, json.dumps({**sending, "state": "unknown"}))
                    logger.exception("每日简历统计发送结果未知，已停止自动重发")
                    return
                self.runtime.redis.set(key, json.dumps({**sending, "state": "sent",
                                                        "message_id": result["message_id"]}))
        except LockError:
            return

    def _send_daily_resume_report(self, now: datetime) -> None:
        if self.env.get("FEISHU_MAILBOX_NOTIFY_ENABLED", "0") != "1":
            return
        chat_id = self.env.get("FEISHU_MAILBOX_NOTIFY_CHAT_ID", "").strip()
        if not chat_id:
            return
        now = now.replace(tzinfo=_SHANGHAI) if now.tzinfo is None else now.astimezone(_SHANGHAI)
        # 18:30 固定播报，19:00 和 20:00 仅在上一快照后有新增简历时播报当天累计数据。
        for cutoff in _DAILY_REPORT_TIMES:
            if (now.hour, now.minute) >= cutoff:
                self._send_daily_resume_report_at(now, chat_id, cutoff)

    def start(self) -> None:
        def heartbeat():
            while not self._heartbeat_stop.wait(15):
                scheduler = self._scheduler
                if scheduler:
                    scheduler.renew_leases()

        def run():
            legacy = Redis.from_url(self.legacy_url, decode_responses=True, socket_timeout=3, socket_connect_timeout=3)
            try:
                while not self._stop.is_set():
                    try:
                        # 调度循环串行替换配置，上一批次结束后才释放旧账号锁与就绪标记。
                        self._reload_scheduler(legacy)
                    except Exception:
                        logger.error("飞书邮箱配置暂未刷新，将在下一轮重试")
                    try:
                        if self._scheduler and not self._stop.is_set():
                            self._scheduler.renew_leases()
                            self._scheduler.tick()
                    except Exception:
                        logger.error("邮箱采集本轮未确认完成，已保留增量游标与入库凭证")
                    if time.monotonic() >= self._next_daily_report_check:
                        self._next_daily_report_check = time.monotonic() + 30
                        try:
                            # 汇总在本轮邮箱采集后执行，晚间三个时点按各自快照规则独立防重。
                            self._send_daily_resume_report(datetime.now(_SHANGHAI))
                        except Exception:
                            logger.error("每日简历统计本轮未完成，将在下一轮重试")
                    self._stop.wait(5)
            finally:
                self._heartbeat_stop.set()
                if self._heartbeat_thread:
                    self._heartbeat_thread.join(timeout=5)
                if self._scheduler:
                    self._scheduler.close()
                legacy.close()
        self._thread = threading.Thread(target=run, name="feishu-web-mailboxes", daemon=True)
        self._heartbeat_thread = threading.Thread(target=heartbeat, name="feishu-web-mailbox-lease", daemon=True)
        self._heartbeat_thread.start()
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            # 已开始的附件写入先完成回执，实际退出后再结束续租，避免重载遗留执行线程。
            self._thread.join()
        if self._heartbeat_thread:
            self._heartbeat_thread.join(timeout=3)


def create_mailbox_router(service: MailboxService, principal, require_origin) -> APIRouter:
    router = APIRouter()

    @router.get("/mailboxes")
    def mailboxes(response: Response, open_id: str = Depends(principal)):
        response.headers["Cache-Control"] = "no-store"
        return service.list(open_id)

    @router.get("/mailboxes/{connection_id}")
    def mailbox(connection_id: str, response: Response, open_id: str = Depends(principal)):
        response.headers["Cache-Control"] = "no-store"
        return service.get(open_id, connection_id)

    async def settings_body(request: Request) -> MailboxSettings:
        try:
            return MailboxSettings.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "邮箱设置格式无效，请检查收件地址、IMAP、负责人和起始日期") from None

    body_input = Depends(settings_body)

    async def smtp_body(request: Request) -> SmtpSettings:
        try:
            return SmtpSettings.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "SMTP 设置格式无效，请检查服务器、端口、加密方式及发件账号") from None

    smtp_input = Depends(smtp_body)

    def change(action, *args):
        try:
            return action(*args)
        except LockError:
            raise HTTPException(409, "该邮箱正在配置或测试，请稍后刷新") from None

    @router.post("/mailboxes", status_code=201, dependencies=[Depends(require_origin)])
    def create(body: MailboxSettings = body_input, open_id: str = Depends(principal)):
        return change(service.create, open_id, body)

    @router.put("/mailboxes/{connection_id}", dependencies=[Depends(require_origin)])
    def save(connection_id: str, body: MailboxSettings = body_input, open_id: str = Depends(principal)):
        return change(service.save, open_id, connection_id, body)

    @router.post("/mailboxes/{connection_id}/test", dependencies=[Depends(require_origin)])
    def test(connection_id: str, open_id: str = Depends(principal)):
        return change(service.test, open_id, connection_id)

    @router.get("/mailboxes/{connection_id}/smtp")
    def get_smtp(connection_id: str, response: Response, open_id: str = Depends(principal)):
        response.headers["Cache-Control"] = "no-store"
        return service.get_smtp(open_id, connection_id)

    @router.put("/mailboxes/{connection_id}/smtp", dependencies=[Depends(require_origin)])
    def save_smtp(connection_id: str, response: Response, body: SmtpSettings = smtp_input,
                  open_id: str = Depends(principal)):
        response.headers["Cache-Control"] = "no-store"
        return change(service.save_smtp, open_id, connection_id, body)

    @router.post("/mailboxes/{connection_id}/smtp/test", dependencies=[Depends(require_origin)])
    def test_smtp(connection_id: str, open_id: str = Depends(principal)):
        return change(service.test_smtp, open_id, connection_id)

    @router.get("/settings/feishu")
    def feishu_settings(response: Response, open_id: str = Depends(principal)):
        service.runtime._member(open_id)
        response.headers["Cache-Control"] = "no-store"
        return {"app_id": service.runtime.app_id, "base_url": service.runtime.base_url,
                "views": [{"name": view["name"], "table_name": view["table_name"],
                           "url": f"{service.runtime.base_url}?table={service.tables[view['table_name']]}&view={view['view_id']}"}
                          for view in service.daily_views if view["table_name"] in service.tables
                          and view["table_name"] != "邮箱连接"
                          and (view["table_name"] != "LLM 配置" or open_id in service.managers)],
                "tables": [{"name": name, "url": f"{service.runtime.base_url}?table={table_id}"}
                           for name, table_id in service.tables.items()
                           if name != "邮箱连接" and (name != "LLM 配置" or open_id in service.managers)]}

    return router
