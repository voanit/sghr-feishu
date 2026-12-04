"""Base 面试的企微自建应用日程，独立于旧 WorkBuddy 个人授权链路。

Redis 凭证须持久保存且禁止淘汰：企微写入前的 pending 永不过期；创建结果不明
时禁止重建。已取得的日程 ID 先保存，再回写 Base，重试只补写同一日程引用。
"""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from redis.exceptions import RedisError

from app.integrations.feishu import FeishuError
from app.integrations.wecom import WeComAPIConfig, WeComError, create_schedule
from app.services.feishu_recruitment import RecruitmentError, _plain
from app.services.feishu_resume_intake import _links

_INTERVIEW_FIELDS = {"面试编号": 1, "关联应聘": 18, "面试官": 11, "开始时间": 5,
                     "结束时间": 5, "时区": 1, "地点或会议链接": 1, "状态": 3,
                     "日程状态": 3, "外部日程引用": 1}
_APPLICATION_FIELDS = {"可访问人员": 11, "招聘负责人": 11, "协作人": 11}
_CREATE_ROLES = {"招聘助理", "招聘专员", "招聘负责人", "招聘管理员"}
_OPEN_INTERVIEWS = {"待安排", "已安排"}
_CREATABLE = {"未创建", "待创建", "创建失败"}
_CONFIRM_SECONDS = 600


def _people(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(
        not isinstance(person, dict) or not isinstance(person.get("id"), str) or not person["id"]
        for person in value
    ):
        raise RecruitmentError("Base 人员字段格式不符，请管理员核对。")
    return list(dict.fromkeys(person["id"] for person in value))


class FeishuCalendar:
    def __init__(
        self, runtime, *, tables: Mapping[str, str], config: WeComAPIConfig,
        member_userids: Mapping[str, str], create_schedule_fn=create_schedule,
    ) -> None:
        self.runtime = runtime
        self.tables = dict(tables)
        self.config = config
        self.member_userids = dict(member_userids)
        self.create_schedule_fn = create_schedule_fn
        self.prefix = (f"{runtime.prefix}:calendar-app:{self.tables['面试记录']}:"
                       f"{self.tables['应聘记录']}")

    def _context(self, open_id: str, interview_id: str) -> dict:
        """每次按当前成员角色、唯一关联应聘及其人员范围重新核权。"""
        if self.runtime._member(open_id)["招聘角色"] not in _CREATE_ROLES:
            raise RecruitmentError("当前招聘角色不能创建企微日程。")
        definitions = self.runtime._schema(self.tables["面试记录"], _INTERVIEW_FIELDS)
        self.runtime._schema(self.tables["应聘记录"], _APPLICATION_FIELDS)
        if definitions["关联应聘"]["property"]["table_id"] != self.tables["应聘记录"]:
            raise RecruitmentError("面试关联应聘指向了其他表，本次未执行。")
        options = {item["name"] for item in definitions["日程状态"]["property"]["options"]}
        if not (_CREATABLE | {"已创建", "已取消"}).issubset(options):
            raise RecruitmentError("日程状态选项与本版契约不一致，本次未执行。")
        fields = self.runtime.client.get_record(self.tables["面试记录"], interview_id)["fields"]
        try:
            applications = _links(fields.get("关联应聘"), target_table_id=self.tables["应聘记录"])
        except ValueError:
            raise RecruitmentError("面试关联应聘格式不符，本次未执行。") from None
        if len(applications) != 1:
            raise RecruitmentError("面试必须唯一关联一条应聘记录，本次未执行。")
        application = self.runtime.client.get_record(self.tables["应聘记录"], applications[0])["fields"]
        access = {name: _people(application.get(name)) for name in _APPLICATION_FIELDS}
        if not any(open_id in users for users in access.values()):
            raise RecruitmentError("你不在该应聘记录的可访问人员、招聘负责人或协作人范围内。")
        number = _plain(fields.get("面试编号")).strip()
        timezone = _plain(fields.get("时区")).strip()
        try:
            zone = ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise RecruitmentError("面试时区无效，请先修正 Base 排期。") from None
        start, end = fields.get("开始时间"), fields.get("结束时间")
        if (type(start) is not int or type(end) is not int or start <= 0
                or end <= start or end // 1000 <= start // 1000):
            raise RecruitmentError("面试起止时间不完整或顺序无效。")
        try:
            starts_at = datetime.fromtimestamp(start / 1000, zone).isoformat()
            ends_at = datetime.fromtimestamp(end / 1000, zone).isoformat()
        except (OverflowError, OSError, ValueError):
            raise RecruitmentError("面试起止时间超出有效范围。") from None
        interviewers = _people(fields.get("面试官"))
        if not number or not interviewers:
            raise RecruitmentError("面试编号和面试官不能为空。")
        # 只使用管理员配置的 open_id→企微 userid，不通过姓名或邮箱推断身份。
        attendee_ids = list(dict.fromkeys([open_id, *interviewers]))
        if any(not isinstance(self.member_userids.get(person), str)
               or not self.member_userids[person].strip() for person in attendee_ids):
            raise RecruitmentError("当前操作人或面试官尚未配置唯一企微账号映射。")
        payload = {"start_time": start // 1000, "end_time": end // 1000,
                   "attendee_userids": list(dict.fromkeys(self.member_userids[p].strip() for p in attendee_ids)),
                   "summary": f"面试：{number}"[:128],
                   "description": f"面试编号：{number}\n时区：{timezone}"[:1000],
                   "location": _plain(fields.get("地点或会议链接"))[:128]}
        # 快照包含权限来源及完整业务字段，任何排期、人员或关联变化都会使旧确认失效。
        snapshot = {"application_id": applications[0], "access": access, "number": number,
                    "executor": {"corp_id": self.config.corp_id, "agent_id": self.config.agent_id},
                    "interviewers": interviewers, "start": start, "end": end,
                    "timezone": timezone, "location": _plain(fields.get("地点或会议链接")),
                    "state": fields.get("状态"), "calendar_state": fields.get("日程状态"),
                    "reference": _plain(fields.get("外部日程引用"))}
        return {"snapshot": snapshot, "payload": payload, "interview_id": interview_id,
                "preview": {"interview_id": interview_id, "interview_number": number,
                            "application_id": applications[0], "starts_at": starts_at,
                            "ends_at": ends_at, "timezone": timezone, **payload}}

    def _read(self, key: str) -> dict | None:
        raw = self.runtime.redis.get(key)
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            raise RecruitmentError("日程执行凭证异常，禁止重复创建，请管理员核对。") from None
        if (not isinstance(data, dict) or data.get("operation") != "create_wecom_app"
                or not isinstance(data.get("open_id"), str)
                or not isinstance(data.get("interview_id"), str)
                or not isinstance(data.get("snapshot"), dict)
                or not isinstance(data.get("payload"), dict)):
            raise RecruitmentError("日程执行凭证异常，禁止重复创建，请管理员核对。")
        return data

    def _save(self, key: str, value: dict, **options) -> bool:
        return bool(self.runtime.redis.set(key, json.dumps(value, ensure_ascii=False), **options))

    @staticmethod
    def _result(status: str, interview_id: str, schedule_id: str | None = None) -> dict:
        messages = {"success": "企微自建应用日程已创建，Base 已读回确认。",
                    "already_created": "Base 已记录企微自建应用日程，本次没有重复创建。",
                    "unknown": "企微创建结果待核对，禁止自动重试，请管理员核对原日程。",
                    "writeback_pending": "已创建企微日程，Base 回写待核对；再次确认只补写原日程，不会重建。"}
        return {"status": status, "interview_id": interview_id,
                "message": messages[status], **({"schedule_id": schedule_id} if schedule_id else {})}

    @staticmethod
    def _existing(context: dict) -> str | None:
        snapshot = context["snapshot"]
        reference = snapshot["reference"]
        if snapshot["calendar_state"] == "已创建":
            try:
                value = json.loads(reference)
            except (ValueError, TypeError):
                value = None
            if (not isinstance(value, dict) or value.get("provider") != "wecom_app"
                    or not isinstance(value.get("schedule_id"), str) or not value["schedule_id"].strip()):
                raise RecruitmentError("已有日程来源或标识不匹配，请人工核对，本次不会覆盖。")
            return value["schedule_id"]
        if reference or snapshot["calendar_state"] not in _CREATABLE:
            raise RecruitmentError("当前日程状态或外部引用禁止自动创建。")
        if snapshot["state"] not in _OPEN_INTERVIEWS:
            raise RecruitmentError("当前面试状态禁止创建日程。")
        return None

    def prepare(self, open_id: str, interview_id: str) -> dict:
        context = self._context(open_id, interview_id)
        receipt = self._read(f"{self.prefix}:receipt:{interview_id}")
        if receipt is not None:
            if receipt.get("status") in {"pending", "unknown"}:
                return self._result("unknown", interview_id)
            if (receipt.get("status") != "created"
                    or not isinstance(receipt.get("schedule_id"), str) or not receipt["schedule_id"].strip()):
                raise RecruitmentError("日程执行凭证异常，请管理员核对，禁止重建。")
        existing = self._existing(context)
        if existing:
            return self._result("already_created", interview_id, existing)
        confirmation_id = str(uuid.uuid4())
        confirmation = {"operation": "create_wecom_app", "open_id": open_id, **context,
                        "expires_at": time.time() + _CONFIRM_SECONDS}
        if not self._save(f"{self.prefix}:confirmation:{confirmation_id}", confirmation,
                          ex=_CONFIRM_SECONDS, nx=True):
            raise RecruitmentError("日程预览凭证未保存，本次未执行。")
        return {"status": "preview", "confirmation_id": confirmation_id,
                "expires_in": _CONFIRM_SECONDS, "preview": context["preview"]}

    @staticmethod
    def _same_business(context: dict, receipt: dict) -> bool:
        # 回写仅改变两个输出字段；其他排期、关联、权限快照必须仍与创建时一致。
        fields = set(receipt["snapshot"]) - {"calendar_state", "reference"}
        return (context["payload"] == receipt["payload"] and all(
            context["snapshot"].get(name) == receipt["snapshot"][name] for name in fields
        ))

    def _writeback(self, open_id: str, receipt: dict, lock) -> dict:
        interview_id, schedule_id = receipt["interview_id"], receipt["schedule_id"]
        try:
            context = self._context(open_id, interview_id)
            if not self._same_business(context, receipt):
                return self._result("writeback_pending", interview_id, schedule_id)
            current = context["snapshot"]
            expected = json.dumps({"provider": "wecom_app", "schedule_id": schedule_id}, ensure_ascii=False)
            if current["calendar_state"] == "已创建" and current["reference"] == expected:
                return self._result("success", interview_id, schedule_id)
            if (current["state"] not in _OPEN_INTERVIEWS
                    or current["calendar_state"] not in _CREATABLE or current["reference"]):
                return self._result("writeback_pending", interview_id, schedule_id)
            self._renew(lock)
            try:
                self.runtime.client.update_record(self.tables["面试记录"], interview_id,
                                                  {"日程状态": "已创建", "外部日程引用": expected})
            except FeishuError:
                pass  # Base 失败也只读回或补写；Redis 中的日程 ID 保证不再次创建。
            actual = self._context(open_id, interview_id)
            if (not self._same_business(actual, receipt)
                    or actual["snapshot"]["calendar_state"] != "已创建"
                    or actual["snapshot"]["reference"] != expected):
                return self._result("writeback_pending", interview_id, schedule_id)
            return self._result("success", interview_id, schedule_id)
        except (FeishuError, RecruitmentError, RedisError):
            return self._result("writeback_pending", interview_id, schedule_id)

    @staticmethod
    def _renew(lock) -> None:
        if not lock.reacquire():
            raise RecruitmentError("日程处理锁已失效，请核对原操作。")

    def confirm(self, open_id: str, confirmation_id: str) -> dict:
        confirmation = self._read(f"{self.prefix}:confirmation:{confirmation_id}")
        if confirmation is None or confirmation.get("expires_at", 0) <= time.time():
            raise RecruitmentError("日程预览已过期，请重新预览后确认。")
        if confirmation["open_id"] != open_id:
            raise RecruitmentError("日程确认身份不一致，本次未执行。")
        interview_id = confirmation["interview_id"]
        lock = self.runtime.redis.lock(f"{self.prefix}:lock:{interview_id}", timeout=120, blocking_timeout=0)
        if not lock.acquire(blocking=False):
            raise RecruitmentError("该面试日程正在处理，请稍后核对。")
        key = f"{self.prefix}:receipt:{interview_id}"
        try:
            context = self._context(open_id, interview_id)
            receipt = self._read(key)
            if receipt is not None:
                if receipt["open_id"] != open_id:
                    raise RecruitmentError("该面试已有其他人员的日程操作，请由原操作人或管理员核对。")
                if receipt.get("status") in {"pending", "unknown"}:
                    return self._result("unknown", interview_id)
                if (receipt.get("status") != "created"
                        or not isinstance(receipt.get("schedule_id"), str) or not receipt["schedule_id"].strip()):
                    raise RecruitmentError("日程执行凭证异常，请管理员核对，禁止重建。")
                return self._writeback(open_id, receipt, lock)
            existing = self._existing(context)
            if existing:
                return self._result("already_created", interview_id, existing)
            if (context["snapshot"] != confirmation["snapshot"]
                    or context["payload"] != confirmation["payload"]):
                raise RecruitmentError("面试、应聘权限或企微人员映射已变化，请重新预览。")
            if confirmation["expires_at"] <= time.time():
                raise RecruitmentError("日程预览已过期，请重新预览后确认。")
            self._renew(lock)
            receipt = {"operation": "create_wecom_app", "open_id": open_id, **context,
                       "status": "pending", "confirmation_id": confirmation_id}
            if not self._save(key, receipt, nx=True):
                raise RecruitmentError("面试已有日程执行凭证，本次不会重复创建。")
            self._renew(lock)
            try:
                schedule_id = self.create_schedule_fn(self.config, **context["payload"])
                if not isinstance(schedule_id, str) or not schedule_id.strip():
                    raise WeComError("企微未返回有效日程标识")
            except (WeComError, OSError):
                # 旧客户端无法区分明确拒绝和请求已受理后的断线，统一保守隔离。
                try:
                    self._save(key, {**receipt, "status": "unknown"})
                except RedisError:
                    pass  # 原 pending 不过期，保存 unknown 失败仍禁止再次创建。
                return self._result("unknown", interview_id)
            receipt.update({"status": "created", "schedule_id": schedule_id})
            try:
                # 即使租约刚失效也先保住已取得的日程 ID；pending 阻止其他请求重建。
                if not self._save(key, receipt):
                    return self._result("unknown", interview_id)
            except RedisError:
                # pending 已持久保存；保存 ID 失败时不碰 Base，也不自动重建。
                return self._result("unknown", interview_id)
            return self._writeback(open_id, receipt, lock)
        finally:
            try:
                lock.release()
            except RedisError:
                pass
