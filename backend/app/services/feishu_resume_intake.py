"""将已采集的邮件附件写入招聘 Base；不连接邮箱，不读取旧数据库，不发送通知。

调用方负责确认执行身份及表权限。Redis 必须启用持久化且不能淘汰本模块的凭证：
每次外部写入前保存 pending，响应不确定时只读回；上传缺 token 时隔离等待人工核对。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from redis.exceptions import RedisError

from app.integrations.email.imap_collector import AttachmentFetchResult
from app.integrations.feishu import FeishuError
from app.integrations.feishu.client import bitable_links as _links
from app.services.resume_parser import parse_resume

_MAX_BYTES = 20 * 1024 * 1024
_TABLES = ("投递来源", "简历版本", "候选人", "岗位库", "渠道岗位映射", "招聘需求", "应聘记录", "操作任务与发送记录")
_TARGET_TABLES = ("邮箱连接", *_TABLES)
_NUMBERS = {"投递来源": "来源编号", "简历版本": "简历编号", "候选人": "候选人编号",
            "岗位库": "岗位编号", "渠道岗位映射": "映射编号", "应聘记录": "应聘编号",
            "操作任务与发送记录": "操作编号"}


class IntakePending(RuntimeError):
    """外部写结果或执行租约未核实，禁止再次提交。"""


class IntakeUploadPending(IntakePending):
    """只隔离当前附件，不阻塞其他内容的独立入库。"""


class IntakeReview(RuntimeError):
    """原件已保存，但身份或岗位关系需要人工确认。"""


@dataclass
class MessageIntakeResult:
    message_uid: str
    status: str = "success"
    new_resumes: int = 0
    new_sources: int = 0
    source_record_ids: list[str] = field(default_factory=list)
    application_record_ids: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class IntakeResult:
    operation_record_id: str | None
    messages: list[MessageIntakeResult]
    safe_last_uid: int | None
    uid_validity: str | None
    pending: bool = False


def _key(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def intake_target_generation(base_scope: str, table_ids: Mapping[str, str]) -> str:
    """按 Base 和采集实际依赖的九表隔离回执，额外配置表和字段调整沿用原检查点。"""
    if not base_scope or any(not isinstance(table_ids.get(name), str) or not table_ids[name]
                             for name in _TARGET_TABLES):
        raise ValueError("招聘 Base 范围或采集目标表映射不完整")
    return _key(base_scope, sorted((name, table_ids[name]) for name in _TARGET_TABLES))


def _text(value: object) -> str:
    """飞书文本读回可能是字符串或明确的 text 富文本片段，不猜其他字段。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(p, dict) and p.get("type") == "text" for p in value):
        return "".join(p["text"] for p in value)
    raise ValueError("Base 文本字段格式不符")


def _millis(value: datetime) -> int:
    # collector 的历史无时区回退值来自 utcnow，不能套用运行机器的本地时区。
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp() * 1000)


def _filename_meta(file_name: str, meta):
    """飞书入库按城市、薪资尾部边界拆分，保留具体岗位中的横线和空格。"""
    bracket = re.search(r"【([^】]+)】", file_name)
    if bracket is None:
        return meta
    content = bracket.group(1).strip()
    suffix = re.fullmatch(
        r"(?P<title>.+?)[\s_]+(?P<city>[^\s_]+)[\s_]+"
        r"(?P<salary>(?:\d+(?:\.\d+)?(?:\s*[-~至到\s]\s*\d+(?:\.\d+)?)?"
        r"\s*(?:[kK千万]|元)(?:/(?:月|年|天|日|时|小时))?|面议))",
        content,
    )
    if suffix is None:
        # 缺少明确边界时保留括号原文，供模型结合正文归岗，避免把学科当作城市。
        return replace(meta, job_title=content[:128] or None, city=None, salary=None)
    salary = re.sub(r"\s+", "-", suffix["salary"].strip())
    return replace(meta, job_title=suffix["title"].strip()[:128], city=suffix["city"][:64], salary=salary[:64])


class FeishuResumeIntake:
    def __init__(
        self, client, redis_client, *, table_ids: Mapping[str, str], schema_path: str | Path,
        base_scope: str, actor_id: str | None, owner_ids: Sequence[str], admin_ids: Sequence[str],
        job_analyzer: Callable[[dict], dict] | None = None,
    ) -> None:
        contract = json.loads(Path(schema_path).read_text(encoding="utf-8"))
        if contract.get("schema_version") != 2 or any(t not in table_ids for t in _TABLES):
            raise ValueError("招聘 Base v2 字段契约或表映射不完整")
        if not base_scope or not admin_ids:
            raise ValueError("必须传入 Base 范围和已确认的管理员 open_id")
        # 邮箱归属未绑定时，只允许调用方已核权的管理员发起单次手动导入，不代填所有人。
        if not owner_ids and (actor_id is None or actor_id not in admin_ids):
            raise ValueError("邮箱归属未绑定时，必须由已确认的管理员手动导入")
        people = list(dict.fromkeys([*owner_ids, *admin_ids]))
        if any(not isinstance(p, str) or not p.startswith("ou_") for p in people):
            raise ValueError("招聘执行人员必须使用明确的 open_id")
        if actor_id is not None and (not isinstance(actor_id, str) or not actor_id.startswith("ou_")):
            raise ValueError("触发人必须使用明确的 open_id")
        self.client, self.redis = client, redis_client
        self.tables = dict(table_ids)
        self.contract = {t: {f["name"]: f for f in contract["tables"][t]} for t in _TABLES}
        self.actor_id = actor_id
        self.owners = [{"id": p} for p in dict.fromkeys(owner_ids)]
        self.access = [{"id": p} for p in people]
        self.target_generation = intake_target_generation(base_scope, self.tables)
        self.prefix = f"shiguang-hr:feishu-intake:{self.target_generation}"
        # 新旧目标仍可能共用岗位、需求表，沿用 Base 级锁防止不同批次同时建档。
        self.lock_key = f"shiguang-hr:feishu-intake:{_key(base_scope)}:lock"
        self.schema = {}
        self.lock = None
        self.stop_event = None
        self.job_analyzer = job_analyzer

    def _discover(self) -> None:
        if self.schema:
            return
        schema = {}
        for table in _TABLES:
            fields = {f["field_name"]: f for f in self.client.list_fields(self.tables[table])}
            for name, expected in self.contract[table].items():
                if expected["api_type"] in (1001, 1002):
                    continue
                if name not in fields or fields[name]["type"] != expected["api_type"]:
                    raise ValueError(f"Base 字段契约不符：{table}.{name}")
                properties = fields[name].get("property") or {}
                options = {o["name"] for o in properties.get("options", [])}
                if not set(expected.get("options", [])) <= options:
                    raise ValueError(f"Base 单选选项不符：{table}.{name}")
                target = expected.get("expected_target")
                if target and properties.get("table_id") != self.tables.get(target):
                    raise ValueError(f"Base 关联目标不符：{table}.{name}")
            schema[table] = fields
        self.schema = schema

    def _renew(self) -> None:
        try:
            ok = self.lock is not None and self.lock.reacquire()
        except RedisError:
            ok = False
        if not ok:
            raise IntakePending("Base 入库租约失效，当前写入需核对")

    def _load(self, key: str) -> dict | None:
        raw = self.redis.get(key)
        if raw is None:
            return None
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise IntakePending("入库执行凭证格式异常")
        return value

    def _save(self, key: str, value: dict) -> None:
        if not self.redis.set(key, json.dumps(value, ensure_ascii=False)):
            raise IntakePending("无法持久保存入库执行凭证")

    def _rows(self, table: str, name: str | None = None, value: str | None = None) -> list[dict]:
        self._renew()
        filter_value = None if name is None else {"conjunction": "and", "conditions": [
            {"field_name": name, "operator": "is", "value": [value]},
        ]}
        rows = self.client.search_records(self.tables[table], filter_value)
        if any(not isinstance(r.get("record_id"), str) or not isinstance(r.get("fields"), dict) for r in rows):
            raise ValueError("Base 记录格式不符")
        if name is not None:
            if table == "候选人" and name == "邮箱":
                # 与候选人身份匹配一致，保留接口返回的大小写不同但地址相同的邮箱。
                rows = [r for r in rows if _text(r["fields"].get(name)).strip().lower() == value.strip().lower()]
            else:
                rows = [r for r in rows if _text(r["fields"].get(name)) == value]
        return rows

    def _matches(self, table: str, actual: dict, expected: dict) -> bool:
        for name, value in expected.items():
            observed = actual.get(name)
            kind = self.contract[table][name]["api_type"]
            if kind == 1:
                observed = _text(observed)
            elif kind == 2:
                # 已核实 GET 数字字段可返回十进制字符串；精确比较，禁止 bool 冒充计数。
                if type(value) not in (int, float) or type(observed) not in (int, float, str):
                    return False
                if isinstance(observed, str) and re.fullmatch(
                    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", observed
                ) is None:
                    return False
                try:
                    observed, value = Decimal(str(observed)), Decimal(str(value))
                except InvalidOperation:
                    return False
                if not observed.is_finite() or not value.is_finite():
                    return False
            elif kind == 11:
                if not isinstance(observed, list) or any(not isinstance(p, dict) or "id" not in p for p in observed):
                    return False
                observed = [{"id": p["id"]} for p in observed]
            elif kind == 17:
                if not isinstance(observed, list) or any(not isinstance(p, dict) or "file_token" not in p for p in observed):
                    return False
                observed = [{"file_token": p["file_token"]} for p in observed]
            elif kind == 18:
                target = self.contract[table][name].get("expected_target")
                observed = _links(observed, target_table_id=self.tables[target] if target else None)
            if observed != value:
                return False
        return True

    def _resolve(self, receipt_key: str, receipt: dict) -> dict:
        if receipt["kind"] == "upload":
            raise IntakePending("原件上传结果未知且没有 file_token，已隔离，禁止自动重传")
        table = receipt["table"]
        if receipt["kind"] == "create":
            rows = self._rows(table, _NUMBERS[table], receipt["fields"][_NUMBERS[table]])
            if len(rows) != 1:
                raise IntakePending("Base 创建结果尚未唯一读回，保留 pending 等待核对")
            row = rows[0]
        else:
            self._renew()
            row = self.client.get_record(self.tables[table], receipt["record_id"])
        if not self._matches(table, row["fields"], receipt["fields"]):
            raise IntakePending("Base 写入结果尚未核实，保留 pending 等待核对")
        receipt.update(state="done", record_id=row["record_id"])
        self._save(receipt_key, receipt)
        self.redis.delete(f"{self.prefix}:pending")
        return row

    def _pending(self) -> None:
        pending = self._load(f"{self.prefix}:pending")
        if pending is None:
            return
        receipt = self._load(pending["key"])
        if receipt is None:
            raise IntakePending("Base 存在未核实写入，但执行凭证缺失")
        if receipt["state"] == "done":
            self.redis.delete(f"{self.prefix}:pending")
        else:
            self._resolve(pending["key"], receipt)

    def _write(self, kind: str, table: str, fields: dict, *, record_id: str | None = None) -> dict:
        self._pending()
        for name, value in fields.items():
            expected = self.contract[table].get(name)
            if not expected or expected["api_type"] in (1001, 1002):
                raise ValueError(f"不可写入未定义字段：{table}.{name}")
            if expected["api_type"] == 3 and value not in expected.get("options", []):
                raise ValueError(f"未定义的单选值：{table}.{name}")
        receipt_key = f"{self.prefix}:write:{_key(kind, table, record_id, fields)}"
        old = self._load(receipt_key)
        if old:
            if old["state"] == "pending":
                return self._resolve(receipt_key, old)
            if old["state"] != "done":
                raise IntakeReview("原操作已取消或隔离，请核对原执行凭证")
            self._renew()
            actual = self.client.get_record(self.tables[table], old["record_id"])
            if not self._matches(table, actual["fields"], old["fields"]):
                raise IntakeReview("原操作完成后的记录已发生变化，请人工核对")
            return actual
        receipt = {"state": "pending", "kind": kind, "table": table, "record_id": record_id, "fields": fields}
        self._renew()
        self._save(receipt_key, receipt)
        self._save(f"{self.prefix}:pending", {"key": receipt_key})
        self._renew()
        try:
            row = (self.client.create_record(self.tables[table], fields) if kind == "create"
                   else self.client.update_record(self.tables[table], record_id, fields))
        except FeishuError as exc:
            if not exc.outcome_unknown:
                self.redis.delete(f"{self.prefix}:pending")
                self.redis.delete(receipt_key)
                raise
            return self._resolve(receipt_key, receipt)
        # 成功响应仍须 GET 读回实际记录；读回失败留下 pending，不能把响应当成落库证明。
        if isinstance(row.get("record_id"), str):
            receipt["record_id"] = row["record_id"]
            receipt["kind"] = "update"
            self._save(receipt_key, receipt)
        return self._resolve(receipt_key, receipt)

    def _create(self, table: str, number: str, fields: dict) -> tuple[dict, bool]:
        rows = self._rows(table, _NUMBERS[table], number)
        if len(rows) > 1:
            raise IntakePending(f"{table}业务编号重复，需要核对")
        if rows:
            return rows[0], False
        return self._write("create", table, {_NUMBERS[table]: number, **fields}), True

    def _update(self, table: str, row: dict, fields: dict) -> dict:
        if self._matches(table, row["fields"], fields):
            return row
        return self._write("update", table, fields, record_id=row["record_id"])

    def _upload(self, digest: str, name: str, data: bytes) -> str:
        self._pending()
        receipt_key = f"{self.prefix}:upload:{digest}"
        receipt = self._load(receipt_key)
        if receipt:
            if receipt["state"] == "done":
                return receipt["file_token"]
            raise IntakeUploadPending("原件上传结果未知，已隔离，禁止自动重传")
        receipt = {"kind": "upload", "state": "pending", "sha256": digest}
        self._renew()
        self._save(receipt_key, receipt)
        self._renew()
        try:
            result = self.client.upload_bitable_file(name, data)
        except FeishuError as exc:
            if not exc.outcome_unknown:
                self.redis.delete(receipt_key)
                raise
            raise IntakeUploadPending("原件上传结果未知，已隔离，禁止自动重传") from None
        token = result.get("file_token")
        if not isinstance(token, str) or not token:
            raise IntakeUploadPending("原件上传未返回 file_token，已隔离，禁止自动重传")
        receipt.update(state="done", file_token=token)
        self._save(receipt_key, receipt)
        return token

    def _acl(self, table: str, row: dict) -> dict:
        current = row["fields"].get("可访问人员", [])
        if not isinstance(current, list) or any(not isinstance(p, dict) or not isinstance(p.get("id"), str) for p in current):
            raise ValueError("可访问人员字段格式不符")
        ids = list(dict.fromkeys([p["id"] for p in current] + [p["id"] for p in self.access]))
        return self._update(table, row, {"可访问人员": [{"id": p} for p in ids]})

    def _linked_record(self, fields: dict, name: str, table: str, *, observed: dict | None = None) -> dict | None:
        ids = _links(fields.get(name), target_table_id=self.tables[table])
        if len(ids) > 1:
            raise IntakeReview(f"{name}关联不唯一，等待人工核对")
        if not ids:
            return None
        self._renew()
        row = observed
        if row is None or row.get("record_id") != ids[0]:
            try:
                row = self.client.get_record(self.tables[table], ids[0])
            except FeishuError as exc:
                # 只有已证实的记录不存在才允许重建，权限和网络错误必须保留当前检查点。
                if exc.code in {1254043, 1254041}:
                    return None
                raise
        if row.get("record_id") != ids[0] or not isinstance(row.get("fields"), dict):
            raise FeishuError("Base 关联记录读回格式不符")
        return row

    @staticmethod
    def _has_original(resume: dict | None, digest: str | None = None) -> bool:
        if resume is None:
            return False
        fields = resume["fields"]
        files = fields.get("简历附件")
        return (isinstance(files, list) and any(isinstance(item, dict) and item.get("file_token") for item in files)
                and (digest is None or _text(fields.get("内容SHA256")) == digest))

    def _source_complete(self, source: dict, resume: dict | None, application: dict | None,
                         digest: str, result: MessageIntakeResult) -> bool:
        fields = source["fields"]
        if not self._has_original(resume, digest):
            return False
        status = fields.get("处理状态")
        if (status == "待处理" and _text(fields.get("归岗依据")) and application is None
                and not _links(fields.get("关联应聘"))
                and resume["fields"].get("解析状态") in {"已解析", "失败待重试"}):
            # 原件已保存的身份或解析待核对来源保持人工状态，补拉无需重复解析。
            result.status = "needs_review"
            return True
        if status not in {"已导入", "待确认归岗"} or application is None:
            return False
        candidate = self._linked_record(resume["fields"], "关联候选人", "候选人")
        # 同一附件的只读校验复用刚读回的记录，关联目标和唯一性仍逐字段核对，其他 ID 继续 GET。
        assigned = self._linked_record(application["fields"], "候选人", "候选人", observed=candidate)
        current = self._linked_record(application["fields"], "当前简历", "简历版本", observed=resume)
        if not candidate or not assigned or candidate["record_id"] != assigned["record_id"] or not self._has_original(current):
            return False
        current_candidate = self._linked_record(current["fields"], "关联候选人", "候选人", observed=candidate)
        if not current_candidate or current_candidate["record_id"] != candidate["record_id"]:
            return False
        result.application_record_ids.append(application["record_id"])
        if status == "待确认归岗":
            result.status = "needs_review"
        return True

    def _restore_application(self, application: dict, candidate: dict, resume: dict) -> dict:
        # 来源仍指向原应聘时只修复丢失关联，手工阶段、负责人、岗位、需求及有效当前简历均保留。
        fields = application["fields"]
        existing_candidate = self._linked_record(fields, "候选人", "候选人")
        if existing_candidate and existing_candidate["record_id"] != candidate["record_id"]:
            raise IntakeReview("来源原应聘已关联其他候选人，等待身份核对")
        current = self._linked_record(fields, "当前简历", "简历版本")
        updates = {}
        if existing_candidate is None:
            updates["候选人"] = [candidate["record_id"]]
        if current is not None:
            current_candidate = self._linked_record(current["fields"], "关联候选人", "候选人")
            if current_candidate and current_candidate["record_id"] != candidate["record_id"]:
                raise IntakeReview("来源原应聘的当前简历属于其他候选人，等待身份核对")
            if current_candidate is None:
                self._update("简历版本", current, {"关联候选人": [candidate["record_id"]]})
        if not self._has_original(current):
            updates["当前简历"] = [resume["record_id"]]
        if updates:
            application = self._update("应聘记录", application, updates)
        return self._acl("应聘记录", application)

    def _candidate(self, parsed, digest: str) -> dict:
        # 只按完整邮箱或完整电话匹配。分别命中不同人、同字段多条均不自动合并。
        email = (parsed.email or "").strip().lower()
        phone = (parsed.phone or "").strip()
        if email and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) is None:
            raise IntakeReview("解析邮箱格式不符，身份待核对")
        if phone and re.fullmatch(r"\+?[0-9]{7,15}", phone) is None:
            raise IntakeReview("解析电话格式不符，身份待核对")
        if not email and not phone:
            raise IntakeReview("未取得可严格匹配的邮箱或手机号，身份待核对")
        # 邮箱与电话分别使用准确字段定向查找，避免每个附件扫描整个人才库。
        rows_by_id = {}
        for name, value in (("邮箱", email), ("手机号", phone)):
            if value:
                rows_by_id.update({r["record_id"]: r for r in self._rows("候选人", name, value)})
        rows = rows_by_id.values()
        matches = [r for r in rows if (email and _text(r["fields"].get("邮箱")).strip().lower() == email)
                   or (phone and _text(r["fields"].get("手机号")).strip() == phone)]
        if len(matches) > 1:
            raise IntakeReview("邮箱或电话命中多个候选人，保留原件等待身份核对")
        if matches:
            row = matches[0]
            for key, value in (("邮箱", email), ("手机号", phone)):
                old = _text(row["fields"].get(key)).strip()
                old = old.lower() if key == "邮箱" else old
                if old and value and old != value:
                    raise IntakeReview("匹配候选人的联系信息冲突，等待身份核对")
            return self._acl("候选人", row)
        fields = {"姓名": parsed.meta.person_name or parsed.name_hint or "未识别", "状态": "有效",
                  "邮箱": email, "手机号": phone, "城市": parsed.meta.city or "",
                  "技能": "、".join(parsed.skills), "可访问人员": self.access}
        return self._create("候选人", f"candidate:{_key(email, phone, digest if not (email or phone) else '')}", fields)[0]

    def _job(self, title: str | None, city: str | None, mailbox: str, channel: str, *,
             filename: str = "", raw_text: str = "") -> tuple[dict | None, str | None, str, bool]:
        mappings = [r for r in self._rows("渠道岗位映射")
                    if _text(r["fields"].get("渠道")) == channel
                    and _text(r["fields"].get("招聘账号或邮箱范围")) == mailbox
                    and _text(r["fields"].get("原始职位名")) == title
                    and not _text(r["fields"].get("来源职位ID"))
                    and r["fields"].get("状态") != "停用"]
        applicable = [r for r in mappings
                      if (not _text(r["fields"].get("适用城市")) or _text(r["fields"].get("适用城市")) == (city or ""))
                      and not _text(r["fields"].get("适用部门")) and not _text(r["fields"].get("用工条件"))]
        confirmed = [r for r in applicable if r["fields"].get("状态") == "已确认"]
        # 只允许归入人工维护的标准岗位；渠道原名及旧自动建岗记录保留为来源证据。
        jobs = [r for r in self._rows("岗位库") if r["fields"].get("状态") == "启用"
                and r["fields"].get("核实状态") == "已核实" and not _links(r["fields"].get("归并目标"))
                and _text(r["fields"].get("标准名称")).strip()]
        by_id = {r["record_id"]: r for r in jobs}
        if confirmed:
            ids = {j for r in confirmed for j in _links(r["fields"].get("关联岗位"))}
            demands = {d for r in confirmed for d in _links(r["fields"].get("关联需求"))}
            if len(ids) == 1 and len(demands) <= 1:
                job = by_id.get(next(iter(ids)))
                if job:
                    return job, next(iter(demands), None), "已确认的渠道岗位映射", False
            return None, None, "渠道岗位映射存在冲突或关联岗位不可用", True
        if any(r["fields"].get("状态") != "自动待核实" for r in mappings):
            # 有明确适用条件或人工标记的冲突时，模型不能绕过尚未满足的来源约束。
            return None, None, "渠道映射存在未确认的适用条件或冲突，等待人工归岗", True
        exact = [r for r in jobs if _text(r["fields"].get("标准名称")).strip() == (title or "").strip()]
        if len(exact) == 1:
            return exact[0], None, "标准名称完整且唯一匹配", False
        if len(exact) > 1:
            return None, None, "标准名称对应多个启用岗位，等待人工归岗", True
        if not jobs or self.job_analyzer is None:
            return None, None, "尚未唯一匹配标准岗位，保留原件等待确认归岗", True
        context = {"filename": filename, "raw_text": raw_text, "title": title or "", "jobs": [
            {"id": row["record_id"], "name": _text(row["fields"].get("标准名称")),
             "category": _text(row["fields"].get("岗位类别")),
             "responsibilities": _text(row["fields"].get("岗位职责"))} for row in jobs]}
        try:
            analysis = self.job_analyzer(context)
        except Exception:
            # 模型不可用时原件仍已入库，待人工归岗可推进邮箱游标，后续邮件继续处理。
            return None, None, "岗位分析暂不可用，保留原件等待确认归岗", True
        if not isinstance(analysis, dict):
            return None, None, "岗位分析结果格式无效，等待确认归岗", True
        job_id, evidence, reason = analysis.get("job_id"), analysis.get("evidence"), analysis.get("reason")
        if job_id is None:
            return None, None, "岗位分析未取得唯一结论，等待确认归岗", True
        if (not isinstance(job_id, str) or job_id not in by_id
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 2000
                or not isinstance(evidence, list) or not 1 <= len(evidence) <= 10
                or any(not isinstance(quote, str) or not quote.strip() or len(quote) > 1000
                       or (quote not in filename and quote not in raw_text) for quote in evidence)):
            return None, None, "岗位分析缺少可核对的原文证据，等待确认归岗", True
        self._renew()
        current = self.client.get_record(self.tables["岗位库"], job_id)
        # 模型请求期间岗位可能被人工调整；决策依赖的职责或状态变化后须重新确认。
        before, after = by_id[job_id]["fields"], current["fields"]
        if (any(_text(after.get(name)) != _text(before.get(name)) for name in ("标准名称", "岗位类别", "岗位职责"))
                or any(after.get(name) != before.get(name) for name in ("状态", "核实状态"))
                or _links(after.get("归并目标")) != _links(before.get("归并目标"))):
            return None, None, "岗位分析期间标准岗位发生变化，等待确认归岗", True
        return current, None, f"标准岗位分析：{reason.strip()}；原文依据：{'；'.join(evidence)}", False

    def _application(self, candidate: dict, resume: dict, job: dict | None, demand_id: str | None,
                     city: str | None) -> dict:
        if job:
            demands = [r for r in self._rows("招聘需求")
                       if job["record_id"] in _links(r["fields"].get("关联岗位"))
                       and r["fields"].get("状态") == "进行中"
                       and (not _text(r["fields"].get("城市")) or _text(r["fields"].get("城市")) == (city or ""))]
            if demand_id:
                demands = [r for r in demands if r["record_id"] == demand_id]
            if len(demands) > 1:
                raise IntakeReview("同一岗位匹配多个进行中需求，等待人工确认")
            demand_id = demands[0]["record_id"] if len(demands) == 1 else None
        else:
            demand_id = None
        jobs = [job["record_id"]] if job else []
        related = [r for r in self._rows("应聘记录")
                   if _links(r["fields"].get("候选人")) == [candidate["record_id"]]
                   and _links(r["fields"].get("岗位")) == jobs
                   and _links(r["fields"].get("招聘需求")) == ([demand_id] if demand_id else [])]
        matches = [r for r in related if r["fields"].get("流程状态") != "已结束"]
        if len(matches) > 1:
            raise IntakeReview("同一候选人的应聘记录不唯一，等待人工关联")
        if matches:
            # 新简历来源不能重置既有应聘的负责人、阶段、需求或当前简历。
            return self._acl("应聘记录", matches[0])
        if related:
            # 已结束流程是历史事实，新邮件不能自动开启新轮或关联回已结束的应聘。
            raise IntakeReview("同一候选人的应聘已结束，是否开启新轮需人工确认")
        fields = {"候选人": [candidate["record_id"]], "当前简历": [resume["record_id"]],
                  **({"招聘负责人": self.owners} if self.owners else {}),
                  "阶段": "待联系", "阶段更新时间": int(time.time() * 1000),
                  "流程状态": "进行中" if demand_id else "储备", "可访问人员": self.access}
        if jobs:
            fields["岗位"] = jobs
        if demand_id:
            fields["招聘需求"] = [demand_id]
        return self._create("应聘记录", f"application:{_key(candidate['record_id'], jobs, demand_id)}", fields)[0]

    def _attachment(self, bundle, attachment, ordinal: int, *, connection: str, folder: str,
                    validity: str, mailbox: str, snapshot: str, channel: str, task: dict,
                    result: MessageIntakeResult) -> None:
        digest = hashlib.sha256(attachment.data).hexdigest()
        source_number = f"source:{_key(connection, folder, validity, bundle.message_uid, ordinal, digest)}"
        source, created = self._create("投递来源", source_number, {
            "邮箱连接": [connection], "邮箱所有人快照": snapshot,
            **({"触发人": [{"id": self.actor_id}]} if self.actor_id else {}), "渠道": channel,
            "邮件标识": json.dumps([folder, validity, bundle.message_uid], ensure_ascii=False),
            "附件标识": f"{ordinal}:{digest}", "接收时间": _millis(bundle.received_at),
            "首次导入时间": int(time.time() * 1000), "导入任务": [task["record_id"]], "处理状态": "待处理",
        })
        result.new_sources += int(created)
        result.source_record_ids.append(source["record_id"])
        try:
            original_application = self._linked_record(source["fields"], "关联应聘", "应聘记录")
            original_resume = self._linked_record(source["fields"], "关联简历", "简历版本")
            if self._source_complete(source, original_resume, original_application, digest, result):
                return
            if len(attachment.data) > _MAX_BYTES:
                raise ValueError("简历附件超过 20 MiB，未上传")
            resumes = self._rows("简历版本", "内容SHA256", digest)
            if len(resumes) > 1:
                raise IntakeReview("相同内容存在多条简历，等待人工核对")
            # BOSS 岗位名称可能带斜杠，上传文件名转换为合法名称，原始名称仍保存在业务字段。
            upload_name = re.sub(r"[/\\\x00-\x1f\x7f]", "_", attachment.file_name).strip()
            if len(upload_name) > 250:
                suffix = Path(upload_name).suffix
                upload_name = upload_name[:250 - len(suffix)] + suffix
            if resumes:
                resume = self._acl("简历版本", resumes[0])
                if not self._has_original(resume):
                    token = self._upload(digest, upload_name, attachment.data)
                    resume = self._update("简历版本", resume, {"简历附件": [{"file_token": token}]})
            else:
                token = self._upload(digest, upload_name, attachment.data)
                resume, created = self._create("简历版本", f"resume:{digest}", {
                    "原始文件名": attachment.file_name, "简历附件": [{"file_token": token}],
                    "内容SHA256": digest, "解析状态": "待解析", "版本时间": _millis(bundle.received_at),
                    "可访问人员": self.access,
                })
                result.new_resumes += int(created)
            source = self._update("投递来源", source, {"关联简历": [resume["record_id"]]})
            # 先保留原件和来源关系再执行解析；解析失败不丢失可人工复核的附件。
            try:
                parsed = parse_resume(attachment.file_name, attachment.mime, attachment.data)
                if not parsed.raw_text.strip():
                    raise ValueError("简历解析未提取有效文本")
                parsed.meta = _filename_meta(attachment.file_name, parsed.meta)
            except Exception:
                self._update("简历版本", resume, {"解析状态": "失败待重试"})
                # 原件和来源已关联，可人工查看附件；推进收件游标让后续新邮件继续入库。
                raise IntakeReview("简历解析失败，原件已保存待人工查看") from None
            if resume["fields"].get("解析状态") != "已解析":
                resume = self._update("简历版本", resume, {
                    "解析状态": "已解析", "解析文本": parsed.raw_text,
                    "结构化经历与技能": json.dumps({"email": parsed.email, "phone": parsed.phone,
                        "skills": parsed.skills, "meta": asdict(parsed.meta)}, ensure_ascii=False),
                })
            source = self._update("投递来源", source, {"原始职位名": parsed.meta.job_title or ""})
            candidate = self._candidate(parsed, digest)
            existing_candidate = self._linked_record(resume["fields"], "关联候选人", "候选人")
            if existing_candidate and existing_candidate["record_id"] != candidate["record_id"]:
                raise IntakeReview("简历已关联其他候选人，等待身份核对")
            resume = self._update("简历版本", resume, {"关联候选人": [candidate["record_id"]]})
            if original_application is not None:
                application = self._restore_application(original_application, candidate, resume)
                reason = _text(source["fields"].get("归岗依据"))
                review = source["fields"].get("处理状态") != "已导入"
            else:
                job, demand, reason, review = self._job(parsed.meta.job_title, parsed.meta.city, mailbox, channel,
                                                       filename=attachment.file_name, raw_text=parsed.raw_text)
                application = self._application(candidate, resume, job, demand, parsed.meta.city)
            self._update("投递来源", source, {"关联应聘": [application["record_id"]], "归岗依据": reason,
                         "处理状态": "待确认归岗" if review else "已导入"})
            result.application_record_ids.append(application["record_id"])
            if review:
                result.status = "needs_review"
        except IntakeReview as exc:
            self._update("投递来源", source, {"处理状态": "待处理", "归岗依据": str(exc)})
            result.status, result.error = "needs_review", str(exc)
        except (ValueError, FeishuError) as exc:
            self._update("投递来源", source, {"处理状态": "失败待重试"})
            raise exc

    def run(
        self, fetch_result: AttachmentFetchResult, *, connection_record_id: str, mailbox_address: str,
        folder: str, mailbox_owner_snapshot: str, operation_id: str, channel: str = "BOSS",
    ) -> IntakeResult:
        """逐 UID 返回安全检查点；failed/pending 停在首个未完成 UID 之前。

        needs_review 仅在原件、解析结果和来源已落地时允许推进。调用方负责保存返回游标，
        同一 operation_id 重跑会恢复原任务；不同邮箱的相同文件只增加来源，不复制原件。
        """
        if not fetch_result.uid_validity:
            raise ValueError("缺少 UIDVALIDITY，不能建立稳定邮件来源")
        if not connection_record_id or not folder or not operation_id or "@" not in mailbox_address:
            raise ValueError("邮箱连接、目录、操作编号和完整邮箱必须明确")
        bundles = sorted(fetch_result.bundles, key=lambda b: int(b.message_uid))
        if any(int(b.message_uid) <= 0 or not b.attachments for b in bundles):
            raise ValueError("采集结果缺少有效 UID 或附件")
        result = IntakeResult(None, [], fetch_result.last_uid, fetch_result.uid_validity)
        if not bundles:
            return result
        self._discover()
        # ponytail: 同一 Base 串行处理，先保证跨邮箱人员和附件去重；吞吐需要时再分区。
        self.lock = self.redis.lock(self.lock_key, timeout=300, blocking_timeout=0)
        if not self.lock.acquire(blocking=False):
            raise IntakePending("同一 Base 的入库任务正在执行")
        task = None
        task_receipt_key = f"{self.prefix}:task:{_key(operation_id)}"
        try:
            self._pending()
            task, _ = self._create("操作任务与发送记录", f"intake:{operation_id}", {
                "操作类型": "邮箱简历入库", "实际执行身份": "飞书应用",
                **({"触发人": [{"id": self.actor_id}]} if self.actor_id else {}),
                **({"邮箱所有人": self.owners} if self.owners else {}),
                "开始时间": int(time.time() * 1000), "状态": "执行中",
                "幂等键": f"intake:{operation_id}",
            })
            result.operation_record_id = task["record_id"]
            self._save(task_receipt_key, {"state": "pending", "operation_record_id": task["record_id"]})
            blocked = False
            for bundle in bundles:
                message = MessageIntakeResult(bundle.message_uid)
                result.messages.append(message)
                if blocked:
                    message.status, message.error = "pending", "前序未完成待处理"
                    result.pending = True
                    continue
                for ordinal, attachment in enumerate(bundle.attachments, start=1):
                    try:
                        if self.stop_event is not None and self.stop_event.is_set():
                            raise IntakePending("邮箱服务正在关闭，已保留当前附件检查点")
                        self._attachment(bundle, attachment, ordinal, connection=connection_record_id,
                            folder=folder, validity=fetch_result.uid_validity, mailbox=mailbox_address,
                            snapshot=mailbox_owner_snapshot, channel=channel, task=task, result=message)
                    except IntakeUploadPending as exc:
                        message.status, message.error, result.pending = "pending", str(exc), True
                        break
                    except IntakePending as exc:
                        message.status, message.error, result.pending = "pending", str(exc), True
                        blocked = True
                        break
                    except (ValueError, FeishuError) as exc:
                        message.status, message.error = "failed", str(exc)
                        break
                if message.status in ("failed", "pending"):
                    result.safe_last_uid = min(result.safe_last_uid, int(bundle.message_uid) - 1)
            if not result.pending:
                failures = sum(m.status in ("failed", "needs_review") for m in result.messages)
                task = self._update("操作任务与发送记录", task, {
                    "状态": "部分失败" if failures else "成功", "结束时间": int(time.time() * 1000),
                    "成功数量": sum(m.status == "success" for m in result.messages), "失败数量": failures,
                    "错误摘要": "；".join(m.error for m in result.messages if m.error),
                    "重试信息": json.dumps({"safe_last_uid": result.safe_last_uid,
                                           "uid_validity": result.uid_validity}, ensure_ascii=False),
                })
            self._save(task_receipt_key, {"state": "pending" if result.pending else "done", **asdict(result)})
            return result
        except IntakePending as exc:
            result.pending = True
            result.safe_last_uid = int(bundles[0].message_uid) - 1 if bundles else None
            if not result.messages:
                result.messages = [MessageIntakeResult(b.message_uid, "pending", error=str(exc)) for b in bundles]
            self._save(task_receipt_key, {"state": "pending", **asdict(result)})
            return result
        finally:
            try:
                self.lock.release()
            except RedisError:
                pass
            self.lock = None
