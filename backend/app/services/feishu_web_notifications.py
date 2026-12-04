"""HR 群通知先预览后确认，永久回执防止刷新、重试及进程中断重复发信。"""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from redis.exceptions import LockError

from app.integrations.feishu import FeishuError

_CONFIRM_SECONDS = 600


class NotificationPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["interview", "onboarding"]
    expected_stage: str = Field(max_length=100)
    interview_id: str | None = Field(default=None, pattern=r"^rec[A-Za-z0-9_-]{1,100}$")
    start_at: StrictInt | None = Field(default=None, gt=0)
    location: str = Field(default="", max_length=1000)
    contact_name: str = Field(default="", max_length=100)
    contact_phone: str = Field(default="", max_length=100)


class NotificationSend(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_id: str = Field(pattern=r"^[a-f0-9]{40}$")


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class WebNotifications:
    def __init__(self, runtime, context: Callable, authorize: Callable) -> None:
        self.runtime = runtime
        self.context = context
        self.authorize = authorize
        self.prefix = f"{runtime.prefix}:web-hr-notification"

    def _read(self, key: str) -> dict | None:
        raw = self.runtime.redis.get(key)
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            raise HTTPException(409, "通知回执格式异常，请管理员核实飞书原消息") from None
        if not isinstance(value, dict):
            raise HTTPException(409, "通知回执格式异常，请管理员核实飞书原消息")
        return value

    def preview(self, open_id: str, application_id: str, body: NotificationPreview) -> dict:
        context = self.context(application_id, open_id, body)
        # 相同业务、接收人和正文复用发送事件，重复预览也不能绕过永久发送回执。
        event = {"application_id": application_id, "preview": context["preview"]}
        event_id = hashlib.sha256(_json(event).encode()).hexdigest()[:40]
        confirmation_id = hashlib.sha256(f"{open_id}:{event_id}".encode()).hexdigest()[:40]
        value = {"open_id": open_id, "application_id": application_id, "event_id": event_id,
                 "request": body.model_dump(), "context": context, "expires_at": time.time() + _CONFIRM_SECONDS}
        if not self.runtime.redis.set(f"{self.prefix}:preview:{confirmation_id}", _json(value), ex=86400):
            raise HTTPException(503, "通知预览保存失败，请重新预览")
        return {"confirmation_id": confirmation_id, "expires_in": _CONFIRM_SECONDS, **context["preview"]}

    @staticmethod
    def _result(receipt: dict) -> dict:
        if receipt.get("status") == "sent" and isinstance(receipt.get("message_id"), str) and receipt["message_id"]:
            return {"status": "sent", "message_id": receipt["message_id"]}
        if receipt.get("status") in {"sending", "unknown"}:
            return {"status": "unknown"}
        raise HTTPException(409, "通知回执格式异常，请管理员核实飞书原消息")

    def send(self, open_id: str, application_id: str, confirmation_id: str) -> dict:
        saved = self._read(f"{self.prefix}:preview:{confirmation_id}")
        if saved is None:
            raise HTTPException(409, "通知预览已过期，请重新预览")
        if saved.get("open_id") != open_id or saved.get("application_id") != application_id:
            raise HTTPException(403, "通知确认身份或应聘记录不一致")
        event_id = saved.get("event_id")
        if not isinstance(event_id, str) or len(event_id) != 40:
            raise HTTPException(409, "通知预览凭证异常，请重新预览")
        key = f"{self.prefix}:receipt:{event_id}"
        try:
            with self.runtime.redis.lock(f"{self.runtime.prefix}:web-stage:lock:{application_id}",
                                         timeout=90, blocking_timeout=0) as lock:
                self.authorize(application_id, open_id)
                receipt = self._read(key)
                if receipt is not None and receipt.get("status") != "failed":
                    return self._result(receipt)
                body = NotificationPreview.model_validate(saved["request"])
                # 确认前重新核对当前权限、阶段、排期和 @ 人员，旧预览不能发送给已变更的人员。
                context = self.context(application_id, open_id, body)
                if saved.get("expires_at", 0) <= time.time():
                    raise HTTPException(409, "通知预览已过期，请重新预览")
                if context != saved["context"]:
                    raise HTTPException(409, "通知涉及的阶段、人员或内容已变化，请重新预览")
                if not lock.reacquire():
                    raise HTTPException(409, "该通知正在处理，请稍后查看")
                # 飞书写入前永久保存 sending，进程在发出后中断时只能人工核实，不能盲目重发。
                if not self.runtime.redis.set(key, _json({"status": "sending", "event_id": event_id})):
                    raise HTTPException(503, "通知发送回执保存失败，请稍后重新确认")
                preview = context["preview"]
                try:
                    result = self.runtime.client.send_group_text_message(
                        preview["recipient"]["chat_id"], f"{preview['subject']}\n{preview['body']}",
                        [person["id"] for person in preview["recipient"]["mentions"]], event_id,
                    )
                except FeishuError as exc:
                    status = "unknown" if exc.outcome_unknown else "failed"
                    self.runtime.redis.set(key, _json({"status": status, "event_id": event_id}))
                    if status == "unknown":
                        return {"status": "unknown"}
                    raise
                message_id = result.get("message_id")
                if not isinstance(message_id, str) or not message_id:
                    self.runtime.redis.set(key, _json({"status": "unknown", "event_id": event_id}))
                    return {"status": "unknown"}
                receipt = {"status": "sent", "message_id": message_id, "event_id": event_id}
                if not self.runtime.redis.set(key, _json(receipt)):
                    return {"status": "unknown"}
                return self._result(receipt)
        except LockError:
            raise HTTPException(409, "该通知正在处理，请稍后查看") from None
