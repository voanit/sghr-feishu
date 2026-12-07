"""飞书模板驱动的候选人邮件，预览冻结内容，永久回执隔离未知发送结果。"""
from __future__ import annotations

import hashlib
import html
import json
import re
import time
from collections.abc import Callable
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import LockError

from app.integrations.email.smtp_sender import send_email
from app.integrations.feishu import FeishuError
from app.integrations.feishu.client import bitable_links

_RECORD = r"^rec[A-Za-z0-9_-]{1,100}$"
_VARIABLE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z_0-9]*)\s*\}\}")
_TEMPLATE_FIELDS = ["模板名称", "用途编码", "版本", "实际发送主题", "正文纯文本", "正文HTML",
                    "允许变量", "必填变量", "发布状态", "可发送", "通用附件", "公司名称"]
_KINDS = {**dict.fromkeys(("interview_schedule", "interview_schedule_initial", "interview_schedule_second",
                          "interview_schedule_final", "interview_schedule_offline"), "interview"),
          **dict.fromkeys(("offer", "offer_social", "offer_fresh_graduate", "offer_intern"), "offer"),
          "onboarding": "onboarding"}
_AUTOMATIC = {"candidate_name", "job_title", "sender_name", "issue_date", "company_name",
              "interview_stage", "start_time", "end_time", "duration", "interview_method", "location", "meeting_url"}
_INTERVIEW_STAGES = {"待联系", "已联系", "待面试", "面试中", "待决策"}
_MAX_ATTACHMENTS = 20 * 1024 * 1024
_CONFIRM_SECONDS = 600


class CandidateEmailPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["interview", "offer", "onboarding"]
    expected_stage: str = Field(max_length=100)
    mailbox_id: str = Field(pattern=_RECORD)
    template_id: str = Field(pattern=_RECORD)
    interview_id: str | None = Field(default=None, pattern=_RECORD)
    variables: dict[str, str] = Field(default_factory=dict, max_length=50)


class CandidateEmailSend(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_id: str = Field(pattern=r"^[a-f0-9]{40}$")


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _text(value) -> str:
    # 飞书正文真实返回 text 与 url 两类片段，只读取明确的显示文本。
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(part, dict) and part.get("type") in {"text", "url"}
                                       and isinstance(part.get("text"), str) for part in value):
        return "".join(part["text"] for part in value)
    raise HTTPException(422, "飞书邮件模板文本格式不符，请核对原字段")


def _variables(value) -> set[str]:
    text = _text(value)
    if not text:
        return set()
    try:
        values = json.loads(text)
    except (TypeError, ValueError):
        raise HTTPException(422, "飞书邮件模板变量清单须为 JSON 字符串数组") from None
    if (not isinstance(values, list) or any(not isinstance(name, str)
            or re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name) is None for name in values)):
        raise HTTPException(422, "飞书邮件模板变量清单须为 JSON 字符串数组")
    return set(values)


def _address(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", value) is None:
        raise HTTPException(422, "候选人邮箱未配置或格式无效，请先在飞书候选人记录中核对")
    return value


def _time(value: int) -> str:
    try:
        return datetime.fromtimestamp(value / 1000, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        raise HTTPException(422, "飞书面试时间无效，请核对排期") from None


def validate_candidate_email_template(fields: dict, *, require_sendable: bool = True) -> dict:
    """校验网页保存和实际发送共用的模板契约，避免已发布模板保存后才在发件环节失败。"""
    purpose = _text(fields.get("用途编码"))
    if purpose not in _KINDS:
        raise HTTPException(422, "邮件模板用途编码不支持当前面试、Offer 或入职发送流程")
    if require_sendable and (fields.get("发布状态") != "已发布" or fields.get("可发送") is not True):
        raise HTTPException(409, "请选择飞书中已发布且可发送的真人面试、Offer 或入职邮件模板")
    source = {name: _text(fields.get(name)) for name in
              ("模板名称", "用途编码", "版本", "实际发送主题", "正文纯文本", "正文HTML", "公司名称")}
    if not source["版本"] or not source["实际发送主题"].strip() or not source["正文纯文本"].strip():
        raise HTTPException(422, "飞书邮件模板须有版本、主题和纯文本正文")
    allowed, required = _variables(fields.get("允许变量")), _variables(fields.get("必填变量"))
    contents = source["实际发送主题"] + source["正文纯文本"] + source["正文HTML"]
    used = set(_VARIABLE.findall(contents))
    remaining = _VARIABLE.sub("", contents)
    if "{{" in remaining or "}}" in remaining:
        raise HTTPException(422, "飞书邮件模板变量格式无效，请核对双花括号中的变量名")
    if not used <= allowed or not required <= allowed:
        raise HTTPException(422, "飞书邮件模板存在未声明的变量，请核对允许变量")
    source.update(kind=_KINDS[purpose], used=sorted(used), required=sorted(required))
    return source


class CandidateEmails:
    def __init__(self, runtime, *, tables: dict, mailboxes, context: Callable, authorize: Callable,
                 sender: Callable = send_email) -> None:
        self.runtime, self.client, self.tables = runtime, runtime.client, tables
        self.mailboxes, self.context, self.authorize, self.sender = mailboxes, context, authorize, sender
        self.prefix = f"{runtime.prefix}:candidate-email"

    def _read(self, key: str) -> dict | None:
        raw = self.runtime.redis.get(key)
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            raise HTTPException(409, "候选人邮件执行凭证异常，请管理员核对发送记录") from None
        if not isinstance(value, dict):
            raise HTTPException(409, "候选人邮件执行凭证异常，请管理员核对发送记录")
        return value

    def _save(self, key: str, value: dict, **kwargs) -> None:
        if not self.runtime.redis.set(key, _json(value), **kwargs):
            raise HTTPException(503, "候选人邮件执行凭证保存失败，请稍后核对原请求")

    def _table(self, name: str) -> str:
        if not self.tables.get(name):
            raise HTTPException(503, f"飞书尚未配置「{name}」表")
        return self.tables[name]

    def _template(self, fields: dict) -> dict:
        source = validate_candidate_email_template(fields)
        source["attachments"] = self._attachment_metadata(fields.get("通用附件"))
        return source

    @staticmethod
    def _attachment_metadata(value) -> list[dict]:
        if value is None:
            return []
        if (not isinstance(value, list) or len(value) > 20
                or any(not isinstance(item, dict) or not isinstance(item.get("file_token"), str)
                       or not item["file_token"] or not isinstance(item.get("name"), str)
                       or not item["name"] for item in value)):
            raise HTTPException(422, "飞书邮件模板附件格式无效，请核对原附件")
        return [{"file_token": item["file_token"], "name": item["name"],
                 "type": item.get("type") or "application/octet-stream"} for item in value]

    def options(self, open_id: str, application_id: str) -> dict:
        context = self.context(application_id, open_id)
        templates = []
        for row in self.client.search_records(self._table("邮件模板"), field_names=_TEMPLATE_FIELDS):
            fields = row["fields"]
            if fields.get("发布状态") != "已发布" or fields.get("可发送") is not True:
                continue
            if _text(fields.get("用途编码")) not in _KINDS:
                continue
            template = self._template(fields)
            templates.append({"id": row["record_id"], "name": template["模板名称"], "purpose": template["用途编码"],
                              "version": template["版本"], "kind": template["kind"],
                              "required_variables": sorted((set(template["used"]) | set(template["required"])) - _AUTOMATIC)})
        boxes = []
        if self.mailboxes is not None:
            for row in self.mailboxes.list(open_id)["items"]:
                smtp = self.mailboxes.get_smtp(open_id, row["id"])
                boxes.append({"id": row["id"], "email": row["email"],
                              "credentials_configured": smtp["credentials_configured"]})
        candidate = context["candidate"]
        available = bool(candidate.get("email") and templates and any(box["credentials_configured"] for box in boxes))
        reason = ("请先在飞书候选人记录中补齐邮箱" if not candidate.get("email") else
                  "请先在飞书发布可发送的邮件模板" if not templates else
                  "请在系统配置中保存本人邮箱的 SMTP 发件配置" if not any(box["credentials_configured"] for box in boxes) else "")
        return {"candidate": {"name": candidate.get("name", ""), "email": candidate.get("email", "")},
                "mailboxes": boxes, "templates": templates, "available": available, "reason": reason,
                "offer_attachments": [{"name": item["name"]} for item in self._attachment_metadata(
                    context.get("offer_attachments"))]}

    def _attachments(self, record_id: str, metadata: list[dict], *, table_name: str = "邮件模板",
                     field_name: str = "通用附件") -> tuple[list[dict], list[tuple]]:
        if not metadata:
            return [], []
        definitions = self.runtime._schema(self._table(table_name), {field_name: 17})
        field_id = definitions[field_name]["field_id"]
        frozen, attachments, size = [], [], 0
        for item in metadata:
            data = self.client.download_bitable_file(item["file_token"], table_id=self._table(table_name),
                                                    field_id=field_id, record_id=record_id)
            size += len(data)
            if size > _MAX_ATTACHMENTS:
                raise HTTPException(422, "邮件附件合计超过 20 MiB，请在飞书模板中精简附件")
            frozen.append({**item, "table": table_name, "field": field_name, "record_id": record_id,
                           "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
            attachments.append((item["name"], data, item["type"]))
        return frozen, attachments

    def _prepare(self, open_id: str, application_id: str, body: CandidateEmailPreview) -> tuple[dict, object, list]:
        if body.kind != "interview" and body.interview_id is not None:
            raise HTTPException(422, "Offer 与入职邮件无需关联面试轮次")
        context = self.context(application_id, open_id)
        if context["stage"] != body.expected_stage:
            raise HTTPException(409, "应聘阶段已变化，请刷新后重新预览邮件")
        if context.get("phase") == "已结束":
            raise HTTPException(409, "应聘流程已结束，请核对候选人进度后再发送邮件")
        if self.mailboxes is None:
            raise HTTPException(503, "候选人邮件发件配置尚未接通")
        config = self.mailboxes.smtp_config(open_id, body.mailbox_id)
        recipient = _address(context["candidate"].get("email", ""))
        fields = self.client.get_record(self._table("邮件模板"), body.template_id)["fields"]
        template = self._template(fields)
        if template["kind"] != body.kind:
            raise HTTPException(422, "邮件类型与所选飞书模板用途不一致")
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        values = {"candidate_name": context["candidate"].get("name", ""), "job_title": context.get("position_title", ""),
                  "sender_name": config.from_name or config.from_email, "issue_date": now.strftime("%Y年%m月%d日"),
                  "company_name": template["公司名称"]}
        snapshot = {name: context.get(name) for name in ("id", "stage", "phase", "candidate", "position_title", "owners", "access")}
        if body.kind == "interview":
            if context["stage"] not in _INTERVIEW_STAGES:
                raise HTTPException(409, "当前应聘阶段不支持发送面试邀请")
            interview = next((item for item in context["interviews"] if item["id"] == body.interview_id), None)
            if (interview is None or interview.get("status") != "已安排"
                    or interview.get("confirmation") == "不参加"):
                raise HTTPException(409, "请选择有效且已安排的面试，候选人不参加时须重新核对")
            start, end = interview.get("start_at"), interview.get("end_at")
            if type(start) is not int or type(end) is not int or end <= start or not interview.get("location"):
                raise HTTPException(422, "面试时间或地点未配置完整")
            location = interview["location"]
            url = urlsplit(location)
            offline = template["用途编码"] == "interview_schedule_offline"
            if offline != (interview.get("method") == "线下"):
                raise HTTPException(422, "面试方式与线上或线下模板不一致，请选择对应模板")
            if not offline and "meeting_url" in template["used"] and not (url.scheme in {"http", "https"} and url.netloc):
                raise HTTPException(422, "线上面试模板需要真实会议链接，请先核对面试地点或会议链接")
            values.update(interview_stage=interview.get("round_name", ""), start_time=_time(start), end_time=_time(end),
                          duration=f"{(end - start) // 60000}分钟", interview_method=interview.get("method", ""),
                          location=location, meeting_url=location if url.scheme in {"http", "https"} and url.netloc else "")
            snapshot["interview"] = interview
        requested = set(body.variables)
        used = set(template["used"]) | set(template["required"])
        if requested & _AUTOMATIC or not requested <= used or any(len(value) > 10000 for value in body.variables.values()):
            raise HTTPException(422, "邮件补充信息包含受控或未声明变量")
        values.update(body.variables)
        missing = sorted(name for name in used if name not in _AUTOMATIC and not values.get(name, "").strip())
        if missing:
            raise HTTPException(422, "请补齐模板信息：" + "、".join(missing))
        # 预览只允许已取得真实姓名和岗位的收件业务，不用占位符补造候选人事实。
        if not values["candidate_name"] or not values["job_title"]:
            raise HTTPException(422, "候选人姓名或标准岗位尚未配置，请先在飞书核对")
        for name in used & _AUTOMATIC:
            if name not in values:
                raise HTTPException(422, f"所选模板变量「{name}」不适用于当前邮件类型")
        if any(not str(values.get(name, "")).strip() for name in template["required"]):
            raise HTTPException(422, "飞书模板的必填变量尚未取得真实内容，请核对面试安排和补充信息")
        text_values = {name: str(values.get(name, "")) for name in used}
        def rendered(source, replacements):
            return _VARIABLE.sub(lambda match: replacements[match[1]], source)
        subject = rendered(template["实际发送主题"], text_values)
        if "\r" in subject or "\n" in subject or len(subject) > 1000:
            raise HTTPException(422, "邮件主题格式无效")
        frozen_files, attachments = self._attachments(body.template_id, template["attachments"])
        if body.kind == "offer":
            offer_files = self._attachment_metadata(context.get("offer_attachments"))
            if not offer_files:
                raise HTTPException(422, "请先为当前候选人上传专属 Offer 附件，再预览录用通知")
            frozen_offer, offer_attachments = self._attachments(application_id, offer_files,
                table_name="应聘记录", field_name="Offer附件")
            frozen_files.extend(frozen_offer)
            attachments.extend(offer_attachments)
        if sum(item["size"] for item in frozen_files) > _MAX_ATTACHMENTS:
            raise HTTPException(422, "邮件附件合计超过 20 MiB，请精简附件")
        preview = {"kind": body.kind, "channel": "email", "recipient": {"email": recipient, "name": values["candidate_name"]},
                   "sender": {"email": config.from_email, "name": config.from_name}, "subject": subject,
                   "body": rendered(template["正文纯文本"], text_values),
                   "html": rendered(template["正文HTML"], {name: html.escape(value, quote=True) for name, value in text_values.items()}),
                   "attachments": [{"name": item["name"]} for item in frozen_files]}
        smtp_target = {name: getattr(config, name) for name in ("host", "port", "use_tls", "username", "from_email", "from_name")}
        return {"snapshot": snapshot, "template": template, "template_id": body.template_id,
                "smtp_target": smtp_target, "mailbox_id": body.mailbox_id, "files": frozen_files,
                "preview": preview}, config, attachments

    def preview(self, open_id: str, application_id: str, body: CandidateEmailPreview) -> dict:
        context, _, _ = self._prepare(open_id, application_id, body)
        # 事件不含操作人，多个 HR 对同一收件人、内容和业务反复预览仍复用同一发送回执。
        event = {"application_id": application_id, "interview_id": body.interview_id, "template_id": body.template_id,
                 "version": context["template"]["版本"], "preview": context["preview"], "files": context["files"]}
        event_id = hashlib.sha256(_json(event).encode()).hexdigest()[:40]
        confirmation_id = hashlib.sha256(f"{open_id}:{event_id}".encode()).hexdigest()[:40]
        self._save(f"{self.prefix}:preview:{confirmation_id}", {"open_id": open_id, "application_id": application_id,
            "event_id": event_id, "request": body.model_dump(), "context": context,
            "expires_at": time.time() + _CONFIRM_SECONDS}, ex=86400)
        return {"confirmation_id": confirmation_id, "expires_in": _CONFIRM_SECONDS, **context["preview"]}

    @staticmethod
    def _result(receipt: dict) -> dict:
        status = receipt.get("status")
        if status == "sent":
            return {"status": "sent"}
        if status in {"sending", "unknown"}:
            return {"status": "unknown"}
        raise HTTPException(409, "候选人邮件回执尚未完成，请稍后核对原请求")

    def _log_row(self, event_id: str, fields: dict, key: str, receipt: dict) -> str:
        table = self._table("操作任务与发送记录")
        number = f"candidate-email:{event_id}"
        rows = self.client.search_records(table, {"conjunction": "and", "conditions": [
            {"field_name": "操作编号", "operator": "is", "value": [number]},
        ]}, field_names=list(fields))
        rows = [row for row in rows if _text(row["fields"].get("操作编号")) == number]
        if len(rows) > 1:
            raise HTTPException(409, "候选人邮件发送记录重复，请管理员核对")
        # 只有持久化的创建检查点能证明尚未进入 SMTP，丢失回执后尊重飞书已有结果。
        existing_unlinked = bool(rows) and not (
            receipt.get("log_create") == "creating"
            or receipt.get("log_create") == "done" and receipt.get("log_id") == rows[0]["record_id"])
        if not rows:
            if receipt.get("log_create") == "creating":
                raise HTTPException(409, "候选人邮件记录创建结果尚未核实，请稍后核对原请求")
            receipt["log_create"] = "creating"
            self._save(key, receipt)
            try:
                created = self.client.create_record(table, fields)
            except FeishuError as exc:
                if not exc.outcome_unknown:
                    receipt["log_create"] = "not_started"
                    self._save(key, receipt)
                raise
            receipt["log_id"] = created["record_id"]
            self._save(key, receipt)
            rows = [self.client.get_record(table, created["record_id"])]
        row = rows[0]
        observed = row["fields"]
        for name in ("操作编号", "收件人", "冻结主题", "冻结正文", "幂等键"):
            if _text(observed.get(name)) != fields[name]:
                raise HTTPException(409, "候选人邮件记录内容已变化，请核对飞书原记录")
        for name, table_name in (("关联应聘", "应聘记录"), ("发件连接", "邮箱连接"), ("模板版本", "邮件模板")):
            try:
                ids = bitable_links(observed.get(name), target_table_id=self._table(table_name))
            except ValueError:
                raise HTTPException(409, "候选人邮件发送记录关联格式无效") from None
            if ids != fields[name]:
                raise HTTPException(409, "候选人邮件记录关联已变化，请核对飞书原记录")
        files = observed.get("冻结附件") or []
        if (not isinstance(files, list) or any(not isinstance(item, dict) or not isinstance(item.get("file_token"), str)
                                              for item in files)
                or [item["file_token"] for item in files] != [item["file_token"] for item in fields["冻结附件"]]):
            raise HTTPException(409, "候选人邮件记录附件已变化，请核对飞书原记录")
        receipt.update(log_id=row["record_id"], log_create="done")
        if existing_unlinked:
            receipt["status"] = "sent" if observed.get("状态") == "成功" else "unknown"
        self._save(key, receipt)
        return row["record_id"]

    def _finish_log(self, receipt: dict) -> None:
        if not receipt.get("log_id"):
            return
        success = receipt["status"] == "sent"
        changes = {"状态": "成功" if success else "结果待核对", "结束时间": receipt["completed_at"],
                   "成功数量": int(success), "失败数量": 0,
                   "外部结果标识": "SMTP服务器已接受" if success else "SMTP发送结果未知，禁止自动重发"}
        try:
            self.client.update_record(self._table("操作任务与发送记录"), receipt["log_id"], changes)
            observed = self.client.get_record(self._table("操作任务与发送记录"), receipt["log_id"])["fields"]
            if observed.get("状态") != changes["状态"]:
                return
        except FeishuError:
            # 邮件结果已永久保存，飞书展示状态失败仅待修复，不再次调用 SMTP。
            return

    def send(self, open_id: str, application_id: str, confirmation_id: str) -> dict:
        saved = self._read(f"{self.prefix}:preview:{confirmation_id}")
        if saved is None:
            raise HTTPException(409, "邮件预览已过期，请重新预览")
        if saved.get("open_id") != open_id or saved.get("application_id") != application_id:
            raise HTTPException(403, "邮件确认身份或应聘记录不一致")
        event_id = saved.get("event_id")
        if not isinstance(event_id, str) or re.fullmatch(r"[a-f0-9]{40}", event_id) is None:
            raise HTTPException(409, "候选人邮件预览凭证异常")
        key = f"{self.prefix}:receipt:{event_id}"
        body = CandidateEmailPreview.model_validate(saved["request"])
        interview_id = body.interview_id if body.kind == "interview" else None
        pending_key = f"{self.prefix}:pending:{application_id}:{body.kind}:{interview_id or 'none'}"
        try:
            with self.runtime.redis.lock(f"{self.runtime.prefix}:web-stage:lock:{application_id}",
                                         timeout=180, blocking_timeout=0) as lock:
                self.authorize(application_id, open_id)
                receipt = self._read(key)
                if receipt and receipt.get("status") in {"sent", "sending", "unknown"}:
                    if "completed_at" not in receipt:
                        receipt["completed_at"] = int(time.time() * 1000)
                        self._save(key, receipt)
                    if receipt.get("status") != "sent" and not self.runtime.redis.get(pending_key):
                        if not self.runtime.redis.set(pending_key, event_id):
                            raise HTTPException(503, "候选人邮件待核对标记保存失败")
                    if receipt.get("status") == "sent" and self.runtime.redis.get(pending_key) == event_id:
                        self.runtime.redis.delete(pending_key)
                    self._finish_log(receipt)
                    return self._result(receipt)
                pending = self.runtime.redis.get(pending_key)
                if pending and pending != event_id:
                    raise HTTPException(409, "该候选人已有结果待核对的同类邮件，请先核对原发送记录")
                if saved.get("expires_at", 0) <= time.time():
                    raise HTTPException(409, "邮件预览已过期，请重新预览")
                context, config, attachments = self._prepare(open_id, application_id, body)
                if context != saved["context"]:
                    raise HTTPException(409, "邮件收件人、模板、排期或发件配置已变化，请重新预览")
                receipt = receipt or {"status": "preparing", "event_id": event_id, "open_id": open_id}
                if receipt.get("open_id") != open_id:
                    raise HTTPException(409, "原邮件发送准备尚未完成，请由原操作人核对发送记录")
                preview = context["preview"]
                definitions = self.runtime._schema(self._table("操作任务与发送记录"), {"状态": 3})
                options = {item["name"] for item in definitions["状态"]["property"]["options"]}
                if not {"执行中", "成功", "结果待核对"} <= options:
                    raise HTTPException(503, "飞书发送记录缺少执行中、成功或结果待核对状态")
                fields = {"操作编号": f"candidate-email:{event_id}", "操作类型": "候选人邮件发送",
                          "触发人": [{"id": open_id}], "实际执行身份": "本人SMTP邮箱", "邮箱所有人": [{"id": open_id}],
                          "关联应聘": [application_id], "发件连接": [body.mailbox_id], "收件人": preview["recipient"]["email"],
                          "模板版本": [body.template_id], "冻结主题": preview["subject"], "冻结正文": preview["body"],
                          "冻结附件": [{"file_token": item["file_token"]} for item in context["files"]], "状态": "执行中",
                          "开始时间": int(time.time() * 1000), "成功数量": 0, "失败数量": 0, "幂等键": event_id}
                self._log_row(event_id, fields, key, receipt)
                if receipt.get("status") in {"sent", "unknown"}:
                    receipt["completed_at"] = int(time.time() * 1000)
                    self._save(key, receipt)
                    if receipt["status"] == "unknown":
                        if not self.runtime.redis.set(pending_key, event_id):
                            raise HTTPException(503, "候选人邮件待核对标记保存失败")
                    elif self.runtime.redis.get(pending_key) == event_id:
                        self.runtime.redis.delete(pending_key)
                    self._finish_log(receipt)
                    return self._result(receipt)
                if not lock.reacquire():
                    raise HTTPException(409, "邮件发送核对锁已失效，请保留本次确认稍后核对")
                # 未知结果按同一应聘、邮件类型和面试轮次隔离，新草稿也不能绕开原待核实邮件。
                if not self.runtime.redis.set(pending_key, event_id):
                    raise HTTPException(503, "候选人邮件待发送标记保存失败")
                receipt["status"] = "sending"
                self._save(key, receipt)
                try:
                    self.sender(config, to=preview["recipient"]["email"], subject=preview["subject"], text=preview["body"],
                                html=preview["html"] or None, attachments=attachments)
                except Exception:
                    receipt["status"] = "unknown"
                else:
                    receipt["status"] = "sent"
                receipt["completed_at"] = int(time.time() * 1000)
                self._save(key, receipt)
                if receipt["status"] == "sent" and self.runtime.redis.get(pending_key) == event_id:
                    self.runtime.redis.delete(pending_key)
                self._finish_log(receipt)
                return self._result(receipt)
        except LockError:
            raise HTTPException(409, "该候选人邮件正在处理，请稍后核对原请求") from None
