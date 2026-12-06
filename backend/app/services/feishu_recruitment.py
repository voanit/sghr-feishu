"""飞书招聘待办的首个执行闭环，业务事实直接读取指定 Base。

长连接身份只用于确认消息来源；招聘角色及启用状态仍逐次从成员表核对。
本入口不访问旧 PostgreSQL，也不启动邮箱采集，避免迁移期间出现两个业务写入方。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from urllib.parse import urlsplit

from redis.exceptions import RedisError

from app.integrations.feishu import FeishuClient, FeishuError

_MEMBER_TYPES = {"企业标识": 1, "应用内用户标识": 1, "招聘角色": 3, "启用": 7}
_TASK_TYPES = {
    "任务编号": 1, "任务标题": 1, "任务类型": 3, "状态": 3, "处理人": 11,
    "处理结果": 1, "结果说明": 1, "完成时间": 5, "任务版本": 2,
}
HR_ROLES = {"招聘助理", "招聘专员", "招聘负责人", "招聘管理员"}
_ROLES = HR_ROLES | {"面试官", "管理层查看"}
_OPEN_STATES = {"待处理", "处理中"}
_RESULTS = {"简历初筛": {"进入约面", "暂缓", "不进入面试"}, "约面联系": {"已联系", "候选人放弃"},
            "面试反馈": {"已提交反馈"}, "归岗确认": {"已确认归岗"}}
_READ_REQUEST: ContextVar[dict | None] = ContextVar("recruitment_read_request", default=None)
_SCHEMA_CACHE_LOCK = Lock()
_SCHEMA_READ_SECONDS = 60


@contextmanager
def recruitment_read_scope():
    """身份仅当前只读请求复用，字段定义跨读请求最多复用 60 秒，写入仍实时核对。"""
    token = _READ_REQUEST.set({})
    try:
        yield
    finally:
        _READ_REQUEST.reset(token)


class RecruitmentError(RuntimeError):
    """允许回复给当前使用者的业务错误。"""


def _plain(value: object) -> str:
    """飞书文本写入为字符串，读取可能为明确的富文本片段数组。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(x, dict) and x.get("type") == "text" for x in value):
        return "".join(x["text"] for x in value)
    raise RecruitmentError("招聘表文本字段格式不符，请管理员核对字段定义。")


def _condition(name: str, operator: str, value: list[str] | None = None) -> dict:
    result = {"field_name": name, "operator": operator}
    if value is not None:
        result["value"] = value
    return result


def person_ids(value: object) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {person["id"] for person in value if isinstance(person, dict) and isinstance(person.get("id"), str)}


def mailbox_scope(app_id: str, connection_id: str) -> str:
    """同一邮箱的网页请求、技能请求、执行回执与增量游标共用一个作用域。"""
    return f"feishu:mailbox:{hashlib.sha256(f'{app_id}:{connection_id}'.encode()).hexdigest()[:24]}"


def _task_snapshot(fields: dict) -> dict:
    """只记录完成决策依赖的真实字段，手工改号、改类型或转交均须中止旧决策。"""
    snapshot = {name: fields.get(name) for name in ["任务类型", "处理人", "状态", "任务版本"]}
    snapshot["任务编号"] = _plain(fields.get("任务编号"))
    return snapshot


class RecruitmentRuntime:
    def __init__(
        self, client: FeishuClient, redis_client, *, app_id: str, tenant_key: str,
        members_table: str, tasks_table: str, base_url: str,
    ) -> None:
        self.client = client
        self.redis = redis_client
        self.app_id = app_id
        self.tenant_key = tenant_key
        self.members_table = members_table
        self.tasks_table = tasks_table
        self.base_url = base_url
        self.prefix = f"shiguang-hr:feishu:{app_id}"

    def _schema(self, table: str, required: dict[str, int]) -> dict:
        request = _READ_REQUEST.get()
        key = (self, "schema", table)
        # 懒初始化兼容直接构造 runtime 的测试；同表并发共用冷读取，不阻塞其他表。
        with _SCHEMA_CACHE_LOCK:
            cache = self.__dict__.setdefault("_schema_read_cache", {})
            locks = self.__dict__.setdefault("_schema_table_locks", {})
            table_lock = locks.setdefault(table, Lock())
        with table_lock:
            fields = request.get(key) if request is not None else None
            fresh = False
            if fields is None:
                cached = cache.get(table)
                if request is not None and cached is not None and cached[0] > time.monotonic():
                    fields = cached[1]
                else:
                    # 写操作永远读取飞书当前定义，并清除同表旧缓存；失败结果不会进入缓存。
                    cache.pop(table, None)
                    fields = {row["field_name"]: row for row in self.client.list_fields(table)}
                    fresh = True
            if any(name not in fields or fields[name]["type"] != kind for name, kind in required.items()):
                cache.pop(table, None)
                if request is not None:
                    request.pop(key, None)
                raise RecruitmentError("招聘表字段或类型与本版契约不一致，本次未执行修改。")
            if request is not None:
                request[key] = fields
                if fresh:
                    cache[table] = (time.monotonic() + _SCHEMA_READ_SECONDS, fields)
            return fields

    def _member(self, open_id: str) -> dict:
        request = _READ_REQUEST.get()
        key = (self, "member", open_id)
        if request is not None and key in request:
            return request[key]
        self._schema(self.members_table, _MEMBER_TYPES)
        records = self.client.search_records(self.members_table, {
            "conjunction": "and", "conditions": [
                _condition("企业标识", "is", [self.tenant_key]),
                _condition("应用内用户标识", "is", [open_id]),
            ],
        }, field_names=list(_MEMBER_TYPES))
        if len(records) != 1:
            raise RecruitmentError("你的招聘身份尚未唯一绑定，请由搭建负责人核对后启用。可发送“我的身份”取得本人绑定标识。")
        fields = records[0]["fields"]
        if (_plain(fields.get("企业标识")) != self.tenant_key
                or _plain(fields.get("应用内用户标识")) != open_id
                or fields.get("启用") is not True
                or fields.get("招聘角色") not in _ROLES):
            raise RecruitmentError("你的招聘成员未启用或角色尚未授权，本次没有读取招聘待办。")
        if request is not None:
            request[key] = fields
        return fields

    @staticmethod
    def _owns(fields: dict, open_id: str) -> bool:
        people = fields.get("处理人", [])
        return (isinstance(people, list) and len(people) == 1
                and isinstance(people[0], dict) and people[0].get("id") == open_id)

    def _receipt(self, key: str) -> dict | None:
        raw = self.redis.get(key)
        if raw is None:
            return None
        try:
            receipt = json.loads(raw)
        except (ValueError, TypeError):
            raise RecruitmentError("执行凭证格式异常，请管理员核对；本次不会重复提交。") from None
        if (not isinstance(receipt, dict) or receipt.get("operation") != "complete"
                or not isinstance(receipt.get("open_id"), str)
                or not isinstance(receipt.get("record_id"), str)
                or not isinstance(receipt.get("before"), dict)
                or "update" not in receipt
                or (receipt["update"] is not None and not isinstance(receipt["update"], dict))):
            raise RecruitmentError("执行凭证格式异常，请管理员核对；本次不会重复提交。")
        return receipt

    @staticmethod
    def _renew_lock(lock) -> None:
        # Redis 原子校验当前持有者并续租；失去租约后不得沿用旧的任务决策写入。
        try:
            renewed = lock.reacquire()
        except RedisError:
            renewed = False
        if not renewed:
            raise RecruitmentError("待办处理锁已失效，本次未提交修改，请查看最新任务。")

    def _read_result(self, open_id: str, receipt: dict, fields: dict) -> str:
        """凭证仅定位原操作；每次回复必须用当前归属和读回字段重新确认。"""
        if receipt["open_id"] != open_id or not self._owns(fields, open_id):
            raise RecruitmentError("你不是这条待办当前的处理人，本次没有修改。")
        expected = dict(receipt["before"])
        update = receipt["update"]
        if update is not None:
            expected.update({"状态": update["状态"], "任务版本": update["任务版本"]})
        if _task_snapshot(fields) != expected or (update is not None and (
                _plain(fields.get("处理结果")) != update["处理结果"]
                or _plain(fields.get("结果说明")) != update["结果说明"]
                or fields.get("完成时间") != update["完成时间"])):
            raise RecruitmentError("原操作结果尚未核实或待办已变化，请查看原待办；本次不会自动再次修改。")
        number = expected["任务编号"]
        if update is None:
            return f"待办 {number} 已完成，本次没有重复修改。\n{self._link(receipt['record_id'])}"
        return (f"已读回确认：待办 {number} 已完成，处理结果为“{update['处理结果']}”。\n"
                f"{self._link(receipt['record_id'])}\n本版只记录本次待办结果，后续任务与企微日程尚需接通执行。")

    def _link(self, record_id: str) -> str:
        separator = "&" if "?" in self.base_url else "?"
        return f"{self.base_url}{separator}table={self.tasks_table}&record={record_id}"

    def _tasks(self, open_id: str) -> str:
        self._schema(self.tasks_table, _TASK_TYPES)
        rows = self.client.search_records(self.tasks_table, {
            "conjunction": "and", "conditions": [_condition("处理人", "is", [open_id])],
        }, field_names=list(_TASK_TYPES))
        # 服务端过滤后再校验人员字段，不能把 API 筛选结果当成唯一授权依据。
        rows = [row for row in rows if self._owns(row["fields"], open_id)
                and row["fields"].get("状态") in _OPEN_STATES]
        if not rows:
            return "已查询飞书招聘待办：你当前没有待处理或处理中的任务。"
        lines = [f"你的招聘待办共 {len(rows)} 项（最多展示前 20 项）："]
        for row in rows[:20]:
            fields = row["fields"]
            lines.append(f"{_plain(fields.get('任务编号'))}｜{_plain(fields.get('任务标题'))}｜{fields['状态']}\n{self._link(row['record_id'])}")
        lines.append("处理后发送：完成待办 任务编号 处理结果 结果说明。简历初筛、约面及反馈由各自处理人确认。")
        return "\n\n".join(lines)

    def _complete(self, open_id: str, role: str, number: str, result: str, note: str, message_id: str) -> str:
        if role == "管理层查看":
            raise RecruitmentError("当前招聘角色仅可查看，不能完成待办。")
        receipt_key = f"{self.prefix}:write:{message_id}"
        receipt = self._receipt(receipt_key)
        if receipt is not None:
            if receipt["open_id"] != open_id:
                raise RecruitmentError("此消息的执行身份不一致，本次没有读取招聘待办。")
            record_id = receipt["record_id"]
        else:
            definitions = self._schema(self.tasks_table, _TASK_TYPES)
            states = {item["name"] for item in definitions["状态"]["property"]["options"]}
            if not (_OPEN_STATES | {"已完成"}).issubset(states):
                raise RecruitmentError("招聘待办状态选项尚未接齐，本次没有修改。")
            rows = self.client.search_records(self.tasks_table, {
                "conjunction": "and", "conditions": [_condition("任务编号", "is", [number])],
            })
            if len(rows) != 1:
                raise RecruitmentError("任务编号没有唯一匹配，请核对后重试。")
            record_id = rows[0]["record_id"]
            searched = _task_snapshot(rows[0]["fields"])
        lock = self.redis.lock(f"{self.prefix}:task-lock:{record_id}", timeout=120, blocking_timeout=0)
        if not lock.acquire(blocking=False):
            raise RecruitmentError("这条待办正在处理，请稍后查看最新状态。")
        pending_key = f"{self.prefix}:pending:{record_id}"
        try:
            fields = self.client.get_record(self.tasks_table, record_id)["fields"]
            if not self._owns(fields, open_id):
                raise RecruitmentError("你不是这条待办当前的处理人，本次没有修改。")
            pending = self._receipt(pending_key)
            if receipt is not None or pending is not None:
                prior = receipt if receipt is not None else pending
                if prior["open_id"] != open_id:
                    raise RecruitmentError("这条待办存在尚未核实的历史操作，请管理员核对；本次不会再次修改。")
                # 新消息也绑定原操作；即使任务之后重开，旧消息都只能读回原结果。
                self.redis.set(receipt_key, json.dumps(prior, ensure_ascii=False), nx=True)
                text = self._read_result(open_id, prior, fields)
                if pending == prior:
                    try:
                        self._renew_lock(lock)
                        self.redis.delete(pending_key)
                    except (RedisError, RecruitmentError):
                        pass  # 已读回的业务结果有效；清理失败只会保守保留防重哨兵。
                return text
            before = _task_snapshot(fields)
            if before["任务编号"] != number or before != searched:
                raise RecruitmentError("待办已变化，本次没有提交，请查看最新任务。")
            if fields.get("状态") == "已完成":
                receipt = {"operation": "complete", "open_id": open_id, "record_id": record_id,
                           "before": before, "update": None}
                self.redis.set(receipt_key, json.dumps(receipt, ensure_ascii=False), nx=True)
                return self._read_result(open_id, receipt, fields)
            if fields.get("状态") not in _OPEN_STATES:
                raise RecruitmentError("待办不是待处理或处理中状态，请核对是否已取消或转交。")
            kind = fields.get("任务类型")
            if kind not in _RESULTS or result not in _RESULTS[kind]:
                allowed = "、".join(sorted(_RESULTS.get(kind, set())))
                raise RecruitmentError(f"该类待办的处理结果应为：{allowed or '请管理员核对任务类型'}。")
            if not note.strip():
                raise RecruitmentError("请附上结果说明，不能只把任务标记为完成。")
            version = fields.get("任务版本")
            if type(version) not in (int, float) or version < 0 or version != int(version):
                raise RecruitmentError("任务版本无效，请管理员核对。")
            update = {"状态": "已完成", "处理结果": result, "结果说明": note.strip(),
                      "完成时间": int(time.time() * 1000), "任务版本": int(version) + 1}
            # 写前重新核权及重读，缩小外部表格手工转交造成的竞争窗口。
            if self._member(open_id)["招聘角色"] == "管理层查看":
                raise RecruitmentError("当前招聘角色仅可查看，不能完成待办。")
            fresh = self.client.get_record(self.tasks_table, record_id)["fields"]
            if not self._owns(fresh, open_id) or _task_snapshot(fresh) != before:
                raise RecruitmentError("待办已变化，本次没有提交，请查看最新任务。")
            self._renew_lock(lock)
            receipt = {"operation": "complete", "open_id": open_id, "record_id": record_id,
                       "before": before, "update": update}
            encoded = json.dumps(receipt, ensure_ascii=False)
            # 任务级哨兵不自动过期：超时请求可能晚到，新消息也须先核实原写结果。
            if not self.redis.set(pending_key, encoded, nx=True):
                raise RecruitmentError("这条待办存在尚未核实的操作，本次不会再次修改。")
            if not self.redis.set(receipt_key, encoded, nx=True):
                self.redis.delete(pending_key)
                raise RecruitmentError("此消息已有执行凭证，本次不会重复提交。")
            self._renew_lock(lock)
            try:
                self.client.update_record(self.tasks_table, record_id, update)
            except FeishuError as exc:
                if not exc.outcome_unknown:
                    self._renew_lock(lock)
                    self.redis.delete(pending_key)
                    self.redis.delete(receipt_key)
                    raise
            actual = self.client.get_record(self.tasks_table, record_id)["fields"]
            text = self._read_result(open_id, receipt, actual)
            try:
                self._renew_lock(lock)
                self.redis.delete(pending_key)
            except (RedisError, RecruitmentError):
                pass
            return text
        finally:
            try:
                lock.release()
            except RedisError:
                pass  # 租约过期或 Redis 清理失败不能覆盖已经读回的执行结果。

    def command(self, open_id: str, text: str, message_id: str) -> str:
        if text in {"我的身份", "身份"}:
            identity = f"本次飞书验证身份：\n企业：{self.tenant_key}\n应用：{self.app_id}\n本人 open_id：{open_id}"
            # 飞书来源身份与招聘授权分别展示；角色实时读取成员表，不按旧用户资料推断。
            try:
                member = self._member(open_id)
            except RecruitmentError as exc:
                return f"{identity}\n\n{exc}"
            except FeishuError as exc:
                return f"{identity}\n\n暂时无法核实招聘身份绑定：{exc}。请稍后重试。"
            return f"{identity}\n\n招聘身份已绑定；角色：{member['招聘角色']}；状态：已启用。"
        if text in {"帮助", "help", "你好"}:
            return ("招聘助手首版已接入：\n我的身份：查看本人绑定标识\n我的待办：查询本人招聘任务\n"
                    "完成待办 任务编号 处理结果 结果说明：记录本人任务结果并读回确认\n"
                    "自动拉取、分配、催办和企微日程仍在接入中。")
        member = self._member(open_id)
        handler = getattr(self, "skill_command", None)
        if handler is not None:
            result = handler(open_id, text)
            if result is not None:
                return result
        if text == "我的待办":
            return self._tasks(open_id)
        match = re.fullmatch(r"完成待办\s+(\S+)\s+(\S+)\s+(.+)", text, re.S)
        if match:
            return self._complete(open_id, member["招聘角色"], *match.groups(), message_id)
        raise RecruitmentError("当前支持：我的身份、我的待办、完成待办。发送“帮助”查看格式。")

    def handle_message(self, payload: dict) -> None:
        header = payload["header"]
        event = payload["event"]
        sender, message = event["sender"], event["message"]
        if (header.get("app_id") != self.app_id or header.get("tenant_key") != self.tenant_key
                or sender.get("tenant_key") != self.tenant_key or sender.get("sender_type") != "user"):
            return
        open_id = sender["sender_id"].get("open_id")
        if not open_id or message.get("message_type") != "text":
            return
        # 首版把含招聘资料的结果限定在本人单聊，避免把个人待办泄露给群内其他成员。
        if message.get("chat_type") != "p2p":
            return
        message_id = message["message_id"]
        try:
            content = json.loads(message["content"])
            if not isinstance(content, dict) or not isinstance(content.get("text"), str):
                raise ValueError
            request = content["text"].strip()
        except (KeyError, ValueError, TypeError):
            text = "消息格式无法识别，本次没有执行招聘操作。"
        else:
            identity_not_saved = False
            if request in {"我的身份", "身份"}:
                # 此快照只证明本人官方入站身份，供人工绑定核对；不授予招聘角色或邮箱权限。
                snapshot = {"app_id": self.app_id, "tenant_key": self.tenant_key,
                            "open_id": open_id, "message_id": message_id,
                            "verified_at": int(time.time() * 1000)}
                try:
                    identity_not_saved = not self.redis.set(
                        f"{self.prefix}:identity:{open_id}",
                        json.dumps(snapshot, ensure_ascii=False), ex=7 * 86400,
                    )
                except RedisError:
                    identity_not_saved = True
            try:
                if len(request) > 3000:
                    raise RecruitmentError("请求过长，请缩小到一条待办操作。")
                # 列表逐次核权和刷新；完成命令仅重放结构化凭证对应的只读核验。
                text = self.command(open_id, request, message_id)
            except RecruitmentError as exc:
                text = str(exc)
            except FeishuError as exc:
                text = f"{exc}。本次未确认完成，请核对原记录。"
            if identity_not_saved:
                text += "\n管理员验证记录暂未保存，请稍后再次发送“我的身份”。"
        reply_uuid = hashlib.sha256(f"{self.app_id}:{message_id}".encode()).hexdigest()[:32]
        self.client.reply_message(message_id, text, uuid=reply_uuid)


def build_runtime(env: Mapping[str, str], *, redis_client=None) -> RecruitmentRuntime:
    """只读专用进程环境；不导入全局配置或加载旧系统 .env。"""
    names = ["FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_APP_TOKEN", "FEISHU_TENANT_KEY",
             "FEISHU_MEMBERS_TABLE_ID", "FEISHU_TASKS_TABLE_ID", "FEISHU_BASE_URL", "FEISHU_REDIS_URL"]
    if any(not env.get(name) for name in names):
        raise RecruitmentError("招聘机器人配置不完整，请通过受控环境注入必需项。")
    url = urlsplit(env["FEISHU_BASE_URL"])
    if url.scheme != "https" or not url.hostname or not url.hostname.endswith(".feishu.cn") or url.query or url.fragment:
        raise RecruitmentError("招聘 Base 链接应为飞书 HTTPS 页面，不能包含查询条件或片段。")
    if redis_client is None:
        from redis import Redis
        redis_client = Redis.from_url(env["FEISHU_REDIS_URL"], decode_responses=True, socket_timeout=5)
    client = FeishuClient(env["FEISHU_APP_ID"], env["FEISHU_APP_SECRET"], env["FEISHU_APP_TOKEN"],
                          timeout=30.0)
    return RecruitmentRuntime(client, redis_client, app_id=env["FEISHU_APP_ID"],
                              tenant_key=env["FEISHU_TENANT_KEY"], members_table=env["FEISHU_MEMBERS_TABLE_ID"],
                              tasks_table=env["FEISHU_TASKS_TABLE_ID"], base_url=env["FEISHU_BASE_URL"])
