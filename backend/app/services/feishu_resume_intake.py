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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from redis.exceptions import RedisError

from app.integrations.email.imap_collector import AttachmentFetchResult
from app.integrations.feishu import FeishuError
from app.integrations.feishu.client import bitable_links as _links
from app.services.resume_parser import FileMeta, parse_resume

_MAX_BYTES = 20 * 1024 * 1024
_TABLES = ("投递来源", "简历版本", "候选人", "岗位库", "渠道岗位映射", "招聘需求", "应聘记录", "操作任务与发送记录")
_TARGET_TABLES = ("邮箱连接", *_TABLES)
_NUMBERS = {"投递来源": "来源编号", "简历版本": "简历编号", "候选人": "候选人编号",
            "岗位库": "岗位编号", "渠道岗位映射": "映射编号", "应聘记录": "应聘编号",
            "操作任务与发送记录": "操作编号"}
_JOB_RETRY_REASON = "岗位分析暂不可用，保留原件等待确认归岗"
_AUTO_JOB_SOURCE = "邮箱自动归岗-v1"
_AUTO_JOB_REVIEW = "automatic_job_pending_verification"
_AUTO_JOB_CATEGORIES = {"教研", "区域运营", "伴学师", "技术"}
_JOB_BATCH_SUFFIX = r"(?:秋招岗|春招岗|校招岗|社招岗|秋招|春招|校招|社招)$"
JOB_RETRY_RECEIPT_STRATEGY = "title-v1"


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
        # 缺少明确边界时保留括号原文，供标题规则和人工映射归岗，避免把学科当作城市。
        return replace(meta, job_title=content[:128] or None, city=None, salary=None)
    salary = re.sub(r"\s+", "-", suffix["salary"].strip())
    return replace(meta, job_title=suffix["title"].strip()[:128], city=suffix["city"][:64], salary=salary[:64])


def _filename_only_name(file_name: str) -> str | None:
    """空正文仅接受 BOSS 岗位括号、独立姓名和明确年限，分隔符保护姓名末尾中文数字。"""
    years = r"(?:\d+(?:\.\d+)?|[零〇一二三四五六七八九十两百]+)"
    match = re.fullmatch(
        rf"【[^】]+】[\s_]*(?P<name>[^\s_【】/\\]+)[\s_]+"
        rf"{years}(?:\s*[-~至到]\s*{years})?\s*年(?:以内|以上|内|上)?\.(?:pdf|docx?|txt)",
        file_name.strip(), re.IGNORECASE,
    )
    if match is None or match["name"].casefold() in {"resume", "cv", "简历", "个人简历", "求职简历"}:
        return None
    return match["name"]


def _job_keyword(title: str) -> str:
    """沿用旧系统的标题规则，只消除级别与开发岗冗余表达。"""
    title = re.sub(r"\s+", "", title)
    keyword = re.sub(r"^(?:中高级|初级|中级|高级|资深)", "", title)
    keyword = re.sub(
        r"(?:中高级|初级|中级|高级|资深)(?=开发|研发|工程师|测试|运维|设计)",
        "",
        keyword,
    )
    keyword = re.sub(r"(开发|研发)工程师$", r"\1", keyword)
    return (keyword or title).casefold()


def _job_name_key(title: str) -> str:
    """标准岗位名只忽略空白和全半角标点，避免把不同职责误归为同名。"""
    return re.sub(r"\s+", "", title).replace("（", "(").replace("）", ")").casefold()


def _specific_job_name(title: str | None) -> str | None:
    """模型不可用时只规范明确职位，保留方向并剔除招聘批次词。"""
    value = re.sub(r"\s+", "", title or "").replace("（", "(").replace("）", ")").strip("-_，,、")
    if not value:
        return None
    match = re.fullmatch(r"(?P<base>[^()]+?)(?:\((?P<details>[^()]*)\))?", value)
    if match is None:
        return None
    base = match["base"].removesuffix("岗位").removesuffix("岗").strip("-_，,、")
    details = match["details"]
    if details:
        parts = [part.strip() for part in re.split(r"[，,、/]", details) if part.strip()]
        directions = [part for part in parts if part.endswith("方向") and len(part) > 2]
        batch_terms = {"秋招", "秋招岗", "春招", "春招岗", "校招", "校招岗", "社招", "社招岗"}
        if len(directions) == 1 and all(part == directions[0] or part in batch_terms for part in parts):
            value = f"{base}-{directions[0]}"
        elif parts and all(part in batch_terms for part in parts):
            value = base
        else:
            return None
    else:
        value = re.sub(_JOB_BATCH_SUFFIX, "", base).strip("-_，,、")
        direction = re.fullmatch(
            r"(?P<base>.+(?:工程师|专员|经理|主管|顾问|会计|开发|研发|测试|设计|运营|教师|老师|师|员))"
            r"(?P<direction>[A-Za-z0-9\u4e00-\u9fff]{1,16}方向)",
            value,
        )
        if direction:
            value = f"{direction['base']}-{direction['direction']}"
    if (not 2 <= len(value) <= 64
            or value in {"教研", "技术", "运营", "研发", "开发", "岗位", "新业务岗位", "待确认岗位"}
            or ("-" not in value and re.search(
                r"(?:师|员|工程师|专员|经理|主管|顾问|会计|开发|研发|测试|设计|运营)$", value,
            ) is None)):
        return None
    return value


def _fallback_job_name(title: str | None) -> str | None:
    """无模型时只对明确括号条件或具体方向职位自动建岗。"""
    normalized = re.sub(r"\s+", "", title or "").replace("（", "(").replace("）", ")")
    specific = _specific_job_name(title)
    if "(" in normalized and normalized.endswith(")"):
        return specific
    return specific if re.search(r"方向(?:秋招岗|春招岗|校招岗|社招岗|秋招|春招|校招|社招)?$", normalized) else None


class FeishuResumeIntake:
    def __init__(
        self, client, redis_client, *, table_ids: Mapping[str, str], schema_path: str | Path,
        base_scope: str, actor_id: str | None, owner_ids: Sequence[str], admin_ids: Sequence[str],
        job_analyzer: Callable[[dict], dict] | None = None,
        application_lock_prefix: str | None = None,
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
        self.application_lock_prefix = application_lock_prefix

    def _discover(self) -> None:
        if self.schema:
            return
        # 字段读取彼此独立，限制并发以缩短首次入库的网络等待。
        with ThreadPoolExecutor(max_workers=4) as executor:
            requests = {table: executor.submit(self.client.list_fields, self.tables[table])
                        for table in _TABLES}
            definitions = {table: request.result() for table, request in requests.items()}
        schema = {}
        for table in _TABLES:
            fields = {f["field_name"]: f for f in definitions[table]}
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

    def _mailbox_record(self, fields: dict) -> dict | None:
        ids = _links(fields.get("邮箱连接"), target_table_id=self.tables["邮箱连接"])
        if len(ids) > 1:
            raise IntakeReview("邮箱连接关联不唯一，等待人工核对")
        if not ids:
            return None
        self._renew()
        row = self.client.get_record(self.tables["邮箱连接"], ids[0])
        if row.get("record_id") != ids[0] or not isinstance(row.get("fields"), dict):
            raise FeishuError("邮箱连接记录读回格式不符")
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
            # 仅恢复旧版空正文解析失败且文件名明确定名的来源，人工身份冲突继续保留。
            if (_text(fields.get("归岗依据")) == "简历解析失败，原件已保存待人工查看"
                    and resume["fields"].get("解析状态") == "失败待重试"
                    and not _text(resume["fields"].get("解析文本")).strip()
                    and not _links(resume["fields"].get("关联候选人"))
                    and _filename_only_name(_text(resume["fields"].get("原始文件名")))):
                return False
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
        if (status == "待确认归岗" or resume["fields"].get("解析状态") == "失败待重试"
                or candidate["fields"].get("状态") == "待核对身份"):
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

    def _candidate(self, parsed, digest: str, *, filename_only_name: str | None = None) -> dict:
        # 只按完整邮箱或完整电话匹配。分别命中不同人、同字段多条均不自动合并。
        email = (parsed.email or "").strip().lower()
        phone = (parsed.phone or "").strip()
        if email and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) is None:
            raise IntakeReview("解析邮箱格式不符，身份待核对")
        if phone and re.fullmatch(r"\+?[0-9]{7,15}", phone) is None:
            raise IntakeReview("解析电话格式不符，身份待核对")
        filename_identity = not parsed.raw_text.strip() and bool(filename_only_name)
        if not email and not phone and not filename_identity:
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
        # 空正文只用原件摘要建立临时身份，同名不同原件不自动合并，后续由 HR 核对。
        fields = {"姓名": filename_only_name if filename_identity else parsed.meta.person_name or parsed.name_hint or "未识别",
                  "状态": "有效" if email or phone else "待核对身份",
                  "邮箱": email, "手机号": phone, "城市": parsed.meta.city or "",
                  "技能": "、".join(parsed.skills), "可访问人员": self.access}
        candidate = self._create("候选人", f"candidate:{_key(email, phone, digest if not (email or phone) else '')}", fields)[0]
        return self._acl("候选人", candidate)

    @staticmethod
    def _mapping_rows(rows: Sequence[dict], title: str | None, city: str | None,
                      mailbox: str, channel: str) -> tuple[list[dict], list[dict]]:
        matching = [row for row in rows
                    if _text(row["fields"].get("渠道")) == channel
                    and _text(row["fields"].get("招聘账号或邮箱范围")) == mailbox
                    and _text(row["fields"].get("原始职位名")) == (title or "")
                    and not _text(row["fields"].get("来源职位ID"))
                    and row["fields"].get("状态") != "停用"]
        applicable = [row for row in matching
                      if (not _text(row["fields"].get("适用城市"))
                          or _text(row["fields"].get("适用城市")) == (city or ""))
                      and not _text(row["fields"].get("适用部门"))
                      and not _text(row["fields"].get("用工条件"))]
        return matching, applicable

    def _auto_job(
        self, *, name: str, category: str, title: str | None, city: str | None,
        mailbox: str, channel: str, reason: str, evidence: list[str],
        analysis_rows: dict | None,
    ) -> tuple[dict | None, str | None, str, bool, str | None]:
        """锁内重查后创建待核实岗位和来源映射，不产生招聘需求。"""
        live_jobs = self._rows("岗位库")
        live_mappings = self._rows("渠道岗位映射")
        matching, applicable = self._mapping_rows(live_mappings, title, city, mailbox, channel)
        by_id = {row["record_id"]: row for row in live_jobs}
        confirmed = [row for row in applicable if row["fields"].get("状态") == "已确认"]
        if confirmed:
            ids = {job_id for row in confirmed for job_id in _links(row["fields"].get("关联岗位"))}
            demands = {demand_id for row in confirmed for demand_id in _links(row["fields"].get("关联需求"))}
            job = by_id.get(next(iter(ids))) if len(ids) == 1 else None
            if (job and len(demands) <= 1 and job["fields"].get("状态") == "启用"
                    and job["fields"].get("核实状态") == "已核实"
                    and not _links(job["fields"].get("归并目标"))):
                return job, next(iter(demands), None), "已确认的渠道岗位映射", False, None
            return None, None, "渠道岗位映射存在冲突或关联岗位不可用", True, "mapping_conflict"
        if any(row["fields"].get("状态") != "自动待核实" for row in matching):
            return (None, None, "渠道映射存在未确认的适用条件或冲突，等待人工归岗",
                    True, "mapping_requires_review")

        automatic_ids = {job_id for row in applicable if row["fields"].get("状态") == "自动待核实"
                         for job_id in _links(row["fields"].get("关联岗位"))}
        managed_ids = {job_id for job_id in automatic_ids if job_id in by_id
                       and _text(by_id[job_id]["fields"].get("建档来源")) == _AUTO_JOB_SOURCE}
        managed_jobs = [by_id[job_id] for job_id in managed_ids
                        if by_id[job_id]["fields"].get("状态") == "启用"
                        and by_id[job_id]["fields"].get("核实状态") == "自动创建／待核实"
                        and not _links(by_id[job_id]["fields"].get("归并目标"))]
        if automatic_ids:
            if len(managed_jobs) == 1 and managed_ids == automatic_ids:
                return (managed_jobs[0], None, "复用当前来源的自动待核实岗位",
                        True, _AUTO_JOB_REVIEW)
            return None, None, "自动岗位映射存在冲突或关联岗位不可用", True, "mapping_conflict"

        mapping_number = f"auto-map-v1:{_key(channel, mailbox, title or '', city or '')}"
        numbered_mappings = [row for row in live_mappings
                             if _text(row["fields"].get("映射编号")) == mapping_number]
        if numbered_mappings:
            # 稳定编号记录被人工改过范围或关联时不能静默覆盖，也不能先创建孤立岗位。
            return None, None, "自动岗位映射已被修改，等待人工归岗", True, "mapping_conflict"

        name_key = _job_name_key(name)
        verified = [row for row in live_jobs if row["fields"].get("状态") == "启用"
                    and row["fields"].get("核实状态") == "已核实"
                    and not _links(row["fields"].get("归并目标"))
                    and _job_name_key(_text(row["fields"].get("标准名称"))) == name_key]
        if len(verified) == 1:
            return verified[0], None, "自动建岗前发现同名已核实岗位，直接复用", False, None
        if len(verified) > 1:
            return None, None, "同名已核实岗位不唯一，等待人工归岗", True, "mapping_conflict"

        pending = [row for row in live_jobs if row["fields"].get("状态") == "启用"
                   and row["fields"].get("核实状态") == "自动创建／待核实"
                   and _text(row["fields"].get("建档来源")) == _AUTO_JOB_SOURCE
                   and not _links(row["fields"].get("归并目标"))
                   and _job_name_key(_text(row["fields"].get("标准名称"))) == name_key]
        if len(pending) > 1:
            return None, None, "同名自动岗位不唯一，等待人工归岗", True, "mapping_conflict"
        job_number = f"auto-job-v1:{_key(name_key)}"
        numbered_jobs = [row for row in live_jobs
                         if _text(row["fields"].get("岗位编号")) == job_number]
        if len(numbered_jobs) > 1:
            return None, None, "自动岗位业务编号不唯一，等待人工归岗", True, "mapping_conflict"
        if numbered_jobs and numbered_jobs[0] not in pending:
            return None, None, "自动岗位已被修改，等待人工归岗", True, "mapping_conflict"
        if pending:
            job = pending[0]
        else:
            job, _ = self._create("岗位库", job_number, {
                "标准名称": name, "岗位类别": category, "岗位职责": "", "状态": "启用",
                "建档来源": _AUTO_JOB_SOURCE, "核实状态": "自动创建／待核实",
                **({"负责人": self.owners} if self.owners else {}),
            })

        basis = f"{reason.strip()}；原文依据：{'；'.join(evidence)}"[:2000]
        mapping, _ = self._create("渠道岗位映射", mapping_number, {
            "渠道": channel, "招聘账号或邮箱范围": mailbox, "来源职位ID": "",
            "原始职位名": title or "", "适用城市": city or "", "适用部门": "", "用工条件": "",
            "关联岗位": [job["record_id"]], "匹配依据": basis, "状态": "自动待核实",
        })
        if (_links(mapping["fields"].get("关联岗位")) != [job["record_id"]]
                or mapping["fields"].get("状态") != "自动待核实"):
            return None, None, "自动岗位映射写入结果不一致", True, "mapping_conflict"
        if analysis_rows is not None:
            analysis_rows["jobs"] = self._rows("岗位库")
            analysis_rows["mappings"] = self._rows("渠道岗位映射")
        return (job, None, f"自动创建待核实岗位：{name}；{basis}",
                True, _AUTO_JOB_REVIEW)

    def _job(self, title: str | None, city: str | None, mailbox: str, channel: str, *,
             filename: str = "", raw_text: str = "", analysis_rows: dict | None = None,
             propagate_analyzer_error: bool = False, allow_auto_create: bool = True,
             ) -> tuple[dict | None, str | None, str, bool, str | None]:
        mapping_rows = analysis_rows["mappings"] if analysis_rows is not None else self._rows("渠道岗位映射")
        mappings, applicable = self._mapping_rows(mapping_rows, title, city, mailbox, channel)
        confirmed = [r for r in applicable if r["fields"].get("状态") == "已确认"]
        # 只允许归入人工维护的标准岗位；渠道原名及旧自动建岗记录保留为来源证据。
        job_rows = analysis_rows["jobs"] if analysis_rows is not None else self._rows("岗位库")
        jobs = [r for r in job_rows if r["fields"].get("状态") == "启用"
                and r["fields"].get("核实状态") == "已核实" and not _links(r["fields"].get("归并目标"))
                and _text(r["fields"].get("标准名称")).strip()]
        by_id = {r["record_id"]: r for r in jobs}
        if confirmed:
            ids = {j for r in confirmed for j in _links(r["fields"].get("关联岗位"))}
            demands = {d for r in confirmed for d in _links(r["fields"].get("关联需求"))}
            if len(ids) == 1 and len(demands) <= 1:
                job = by_id.get(next(iter(ids)))
                if job:
                    return job, next(iter(demands), None), "已确认的渠道岗位映射", False, None
            return None, None, "渠道岗位映射存在冲突或关联岗位不可用", True, "mapping_conflict"
        automatic_ids = {job_id for row in applicable if row["fields"].get("状态") == "自动待核实"
                         for job_id in _links(row["fields"].get("关联岗位"))}
        automatic_by_id = {row["record_id"]: row for row in job_rows if row["record_id"] in automatic_ids}
        managed_ids = {job_id for job_id, row in automatic_by_id.items()
                       if _text(row["fields"].get("建档来源")) == _AUTO_JOB_SOURCE}
        managed_jobs = [automatic_by_id[job_id] for job_id in managed_ids
                        if automatic_by_id[job_id]["fields"].get("状态") == "启用"
                        and automatic_by_id[job_id]["fields"].get("核实状态") == "自动创建／待核实"
                        and not _links(automatic_by_id[job_id]["fields"].get("归并目标"))]
        if managed_ids:
            if len(managed_jobs) == 1 and managed_ids == automatic_ids:
                return (managed_jobs[0], None, "复用当前来源的自动待核实岗位",
                        True, _AUTO_JOB_REVIEW)
            return None, None, "自动岗位映射存在冲突或关联岗位不可用", True, "mapping_conflict"
        if any(r["fields"].get("状态") != "自动待核实" for r in mappings):
            # 有明确适用条件或人工标记的冲突时，自动归岗不能绕过尚未满足的来源约束。
            return (None, None, "渠道映射存在未确认的适用条件或冲突，等待人工归岗",
                    True, "mapping_requires_review")
        alias_title = re.sub(r"\s+", "", title or "").replace("（", "(").replace("）", ")")
        if alias_title == "AI全栈开发工程师(Android方向)":
            # 已核对的精确渠道标题明确指定 Android，人工确认映射优先，目标重复时交人工核对。
            android_jobs = [row for row in jobs if _text(row["fields"].get("标准名称")).strip() == "安卓开发"]
            if len(android_jobs) == 1:
                return android_jobs[0], None, "精确标题别名：AI全栈开发工程师(Android方向) → 安卓开发", False, None
            return None, None, "精确标题别名未唯一匹配启用且已核实的安卓开发岗位", True, "standard_jobs_unavailable"
        keyword = _job_keyword(title or "")
        matches = [r for r in jobs if keyword and _job_keyword(
            _text(r["fields"].get("标准名称")).strip()
        ) == keyword]
        if len(matches) == 1:
            return matches[0], None, "标题规范化后唯一匹配标准岗位", False, None
        unresolved_reason = ("标题对应多个启用岗位，等待人工归岗" if len(matches) > 1
                             else "尚未唯一匹配标准岗位，保留原件等待确认归岗")
        specific_name = _specific_job_name(title)
        fallback_name = _fallback_job_name(title)
        if self.job_analyzer is None:
            if fallback_name and allow_auto_create:
                evidence = [title] if title else []
                return self._auto_job(
                    name=fallback_name, category="", title=title, city=city, mailbox=mailbox,
                    channel=channel, reason="模型未配置，按明确原始职位名规范建岗", evidence=evidence,
                    analysis_rows=analysis_rows,
                )
            review_reason = "standard_jobs_unavailable" if not jobs else "analyzer_unavailable"
            return None, None, unresolved_reason, True, review_reason
        context = {"filename": filename, "raw_text": raw_text, "title": title or "", "jobs": [
            {"id": row["record_id"], "name": _text(row["fields"].get("标准名称")),
             "category": _text(row["fields"].get("岗位类别")),
             "responsibilities": _text(row["fields"].get("岗位职责"))} for row in jobs]}
        try:
            analysis = self.job_analyzer(context)
        except Exception:
            if propagate_analyzer_error:
                raise
            if fallback_name and allow_auto_create:
                evidence = [title] if title else []
                return self._auto_job(
                    name=fallback_name, category="", title=title, city=city, mailbox=mailbox,
                    channel=channel, reason="岗位模型暂不可用，按明确原始职位名规范建岗", evidence=evidence,
                    analysis_rows=analysis_rows,
                )
            return None, None, _JOB_RETRY_REASON, True, "analyzer_unavailable"
        if not isinstance(analysis, dict):
            return None, None, "岗位分析结果格式无效，等待确认归岗", True, "analyzer_result_invalid"
        job_id, new_job = analysis.get("job_id"), analysis.get("new_job")
        evidence, reason = analysis.get("evidence"), analysis.get("reason")
        if job_id is not None and new_job is not None:
            return None, None, "岗位分析同时返回两个目标，等待确认归岗", True, "analyzer_result_invalid"
        # 模型提示允许引用原始职位标题，入库校验必须使用同一份证据范围。
        evidence_valid = (
            isinstance(reason, str) and bool(reason.strip()) and len(reason) <= 2000
            and isinstance(evidence, list) and 1 <= len(evidence) <= 10
            and all(isinstance(quote, str) and bool(quote.strip()) and len(quote) <= 1000
                    and (quote in filename or quote in (title or "") or quote in raw_text)
                    for quote in evidence)
        )
        if not evidence_valid:
            return (None, None, "岗位分析缺少可核对的原文证据，等待确认归岗",
                    True, "analyzer_evidence_invalid")
        if job_id is None:
            if new_job is None:
                return None, None, "岗位分析未取得唯一结论，等待确认归岗", True, "analyzer_no_unique_job"
            if (not isinstance(new_job, dict) or not isinstance(new_job.get("name"), str)
                    or not new_job["name"].strip() or len(new_job["name"].strip()) > 64
                    or not isinstance(new_job.get("category", ""), str)):
                return None, None, "新岗位分析结果格式无效，等待确认归岗", True, "analyzer_result_invalid"
            if specific_name is None:
                return (None, None, "原始职位名不足以安全创建具体岗位，等待人工归岗",
                        True, "analyzer_evidence_invalid")
            if not allow_auto_create:
                return (None, None, "模型建议新岗位，历史记录等待人工归岗",
                        True, _AUTO_JOB_REVIEW)
            category = new_job.get("category", "").strip()
            if category not in _AUTO_JOB_CATEGORIES:
                category = ""
            return self._auto_job(
                name=specific_name, category=category, title=title, city=city, mailbox=mailbox,
                channel=channel, reason=reason, evidence=evidence, analysis_rows=analysis_rows,
            )
        if not isinstance(job_id, str) or job_id not in by_id:
            return (None, None, "岗位分析缺少可核对的原文证据，等待确认归岗",
                    True, "analyzer_evidence_invalid")
        self._renew()
        current = self.client.get_record(self.tables["岗位库"], job_id)
        before, after = by_id[job_id]["fields"], current["fields"]
        if (any(_text(after.get(name)) != _text(before.get(name))
                for name in ("标准名称", "岗位类别", "岗位职责"))
                or any(after.get(name) != before.get(name) for name in ("状态", "核实状态"))
                or _links(after.get("归并目标")) != _links(before.get("归并目标"))):
            return (None, None, "岗位分析期间标准岗位发生变化，等待确认归岗",
                    True, "job_context_changed")
        return current, None, f"标准岗位分析：{reason.strip()}；原文依据：{'；'.join(evidence)}", False, None

    def _demand_id(self, job: dict | None, demand_id: str | None, city: str | None,
                   analysis_rows: dict | None = None) -> str | None:
        if job is None:
            return None
        demand_rows = analysis_rows["demands"] if analysis_rows is not None else self._rows("招聘需求")
        demands = [r for r in demand_rows
                   if job["record_id"] in _links(r["fields"].get("关联岗位"))
                   and r["fields"].get("状态") == "进行中"
                   and (not _text(r["fields"].get("城市"))
                        or _text(r["fields"].get("城市")) == (city or ""))]
        if demand_id:
            demands = [r for r in demands if r["record_id"] == demand_id]
        if len(demands) > 1:
            raise IntakeReview("同一岗位匹配多个进行中需求，等待人工确认")
        return demands[0]["record_id"] if len(demands) == 1 else None

    def _analysis_rows(self) -> dict:
        # 租约只在主线程续期，子线程仅并发读取互不依赖的三张业务表。
        self._renew()
        tables = {"mappings": "渠道岗位映射", "jobs": "岗位库", "demands": "招聘需求"}
        with ThreadPoolExecutor(max_workers=3) as executor:
            requests = {name: executor.submit(self.client.search_records, self.tables[table])
                        for name, table in tables.items()}
            rows = {name: request.result() for name, request in requests.items()}
        self._renew()
        if any(not isinstance(row.get("record_id"), str) or not isinstance(row.get("fields"), dict)
               for records in rows.values() for row in records):
            raise ValueError("Base 记录格式不符")
        return rows

    def _analysis_digest(self, rows: dict) -> str:
        mappings = [{"id": row["record_id"], **{
            name: _text(row["fields"].get(name)) for name in (
                "渠道", "招聘账号或邮箱范围", "来源职位ID", "原始职位名", "适用城市",
                "适用部门", "用工条件", "匹配依据",
            )}, "状态": row["fields"].get("状态"),
            "关联岗位": _links(row["fields"].get("关联岗位"), target_table_id=self.tables["岗位库"]),
            "关联需求": _links(row["fields"].get("关联需求"), target_table_id=self.tables["招聘需求"]),
        } for row in rows["mappings"]]
        jobs = [{"id": row["record_id"], **{
            name: _text(row["fields"].get(name)) for name in ("标准名称", "岗位类别", "岗位职责")
        }, "状态": row["fields"].get("状态"), "核实状态": row["fields"].get("核实状态"),
            "归并目标": _links(row["fields"].get("归并目标"), target_table_id=self.tables["岗位库"]),
        } for row in rows["jobs"]]
        demands = [{"id": row["record_id"], "状态": row["fields"].get("状态"),
                    "城市": _text(row["fields"].get("城市")),
                    "关联岗位": _links(row["fields"].get("关联岗位"),
                                         target_table_id=self.tables["岗位库"])}
                   for row in rows["demands"]]
        return _key(sorted(mappings, key=lambda item: item["id"]),
                    sorted(jobs, key=lambda item: item["id"]),
                    sorted(demands, key=lambda item: item["id"]))

    def _retry_context_digest(self, source: dict, resume: dict, mailbox: dict) -> str:
        fields, resume_fields, mailbox_fields = source["fields"], resume["fields"], mailbox["fields"]
        attachments = resume_fields.get("简历附件")
        tokens = sorted(item["file_token"] for item in attachments or []
                        if isinstance(item, dict) and isinstance(item.get("file_token"), str))
        return _key({
            "source_id": source["record_id"],
            "application": _links(fields.get("关联应聘"), target_table_id=self.tables["应聘记录"]),
            "resume": _links(fields.get("关联简历"), target_table_id=self.tables["简历版本"]),
            "mailbox": _links(fields.get("邮箱连接"), target_table_id=self.tables["邮箱连接"]),
            "title": _text(fields.get("原始职位名")), "channel": _text(fields.get("渠道")),
            "resume_id": resume["record_id"],
            "filename": hashlib.sha256(_text(resume_fields.get("原始文件名")).encode()).hexdigest(),
            "raw_text": hashlib.sha256(_text(resume_fields.get("解析文本")).encode()).hexdigest(),
            "structured": hashlib.sha256(
                _text(resume_fields.get("结构化经历与技能")).encode()).hexdigest(),
            "content_sha256": _text(resume_fields.get("内容SHA256")),
            "parse_status": resume_fields.get("解析状态"), "attachments": tokens,
            "candidate": _links(resume_fields.get("关联候选人"), target_table_id=self.tables["候选人"]),
            "mailbox_id": mailbox["record_id"],
            "mailbox_email": hashlib.sha256(_text(mailbox_fields.get("邮箱地址")).encode()).hexdigest(),
            "mailbox_use": mailbox_fields.get("用途"),
            "mailbox_owners": sorted(person["id"] for person in mailbox_fields.get("飞书所有人", [])
                                     if isinstance(person, dict) and isinstance(person.get("id"), str)),
        })

    def _read_retry_context_digest(self, source: dict) -> str:
        resume = self._linked_record(source["fields"], "关联简历", "简历版本")
        mailbox = self._mailbox_record(source["fields"])
        if resume is None or mailbox is None:
            raise IntakeReview("历史归岗依赖关联不完整")
        return self._retry_context_digest(source, resume, mailbox)

    @staticmethod
    def _renew_application_lock(lock) -> None:
        try:
            renewed = lock.reacquire()
        except RedisError:
            renewed = False
        if not renewed:
            raise IntakePending("应聘记录写入锁已失效，历史归岗停止")

    def _retry_application_snapshot(self, fields: dict) -> dict:
        """归岗模型运行期间，跟进、人员和当前简历发生变化时放弃旧决策。"""
        return {
            "应聘编号": _text(fields.get("应聘编号")),
            "候选人": _links(fields.get("候选人"), target_table_id=self.tables["候选人"]),
            "岗位": _links(fields.get("岗位"), target_table_id=self.tables["岗位库"]),
            "招聘需求": _links(fields.get("招聘需求"), target_table_id=self.tables["招聘需求"]),
            "当前简历": _links(fields.get("当前简历"), target_table_id=self.tables["简历版本"]),
            "招聘负责人": sorted(person["id"] for person in fields.get("招聘负责人", [])
                               if isinstance(person, dict) and isinstance(person.get("id"), str)),
            "协作人": sorted(person["id"] for person in fields.get("协作人", [])
                           if isinstance(person, dict) and isinstance(person.get("id"), str)),
            "阶段": fields.get("阶段"), "阶段更新时间": fields.get("阶段更新时间"),
            "流程状态": fields.get("流程状态"), "最近跟进": _text(fields.get("最近跟进")),
            "下次跟进时间": fields.get("下次跟进时间"),
            "可访问人员": sorted(person["id"] for person in fields.get("可访问人员", [])
                               if isinstance(person, dict) and isinstance(person.get("id"), str)),
        }

    def _retry_source_snapshot(self, fields: dict) -> dict:
        return {
            "关联应聘": _links(fields.get("关联应聘"), target_table_id=self.tables["应聘记录"]),
            "关联简历": _links(fields.get("关联简历"), target_table_id=self.tables["简历版本"]),
            "邮箱连接": _links(fields.get("邮箱连接"), target_table_id=self.tables["邮箱连接"]),
            "归岗依据": _text(fields.get("归岗依据")), "处理状态": fields.get("处理状态"),
        }

    @staticmethod
    def _retry_application_matches(observed: dict, baseline: dict, target: dict, *, done: bool = False) -> bool:
        target_fields = {"应聘编号", "岗位", "招聘需求"}
        if observed.get("候选人") != baseline.get("候选人"):
            return False
        if any(observed.get(name) != target.get(name) for name in target_fields):
            return False
        # 归岗完成后，阶段、负责人、当前简历和跟进信息可以由 HR 继续维护。
        return done or all(observed.get(name) == baseline.get(name)
                           for name in baseline.keys() - target_fields)

    def _retry_contexts_unchanged(self, receipt: dict, application_lock, sources: list[dict]) -> bool:
        for source in sources:
            self._renew_application_lock(application_lock)
            try:
                digest = self._read_retry_context_digest(source)
            except IntakeReview:
                return False
            if digest != receipt["context_digests"].get(source["record_id"]):
                return False
        self._renew_application_lock(application_lock)
        return self._analysis_digest(self._analysis_rows()) == receipt["analysis_digest"]

    def _retry_application_number_available(self, application_id: str, number: str) -> bool:
        return not any(row["record_id"] != application_id
                       for row in self._rows("应聘记录", "应聘编号", number))

    def _application_sources(self, application_id: str) -> list[dict]:
        self._renew()
        rows = self.client.search_records(self.tables["投递来源"], {
            "conjunction": "and", "conditions": [
                {"field_name": "关联应聘", "operator": "contains", "value": [application_id]},
            ],
        }, field_names=["关联应聘", "关联简历", "邮箱连接", "渠道", "原始职位名", "归岗依据", "处理状态"])
        result = [row for row in rows
                  if _links(row["fields"].get("关联应聘"), target_table_id=self.tables["应聘记录"])
                  == [application_id]]
        if any(not isinstance(row.get("record_id"), str) or not isinstance(row.get("fields"), dict)
               for row in result):
            raise ValueError("应聘来源记录格式不符")
        return sorted(result, key=lambda row: row["record_id"])

    def _resume_job_retry(self, key: str, receipt: dict) -> dict:
        required = {"state", "application_id", "source_ids", "baseline_application",
                    "target_application", "baseline_sources", "target_sources", "context_digests",
                    "analysis_digest", "application_state"}
        if (not isinstance(receipt, dict) or not required <= receipt.keys()
                or receipt["state"] not in {"prepared", "done"}
                or receipt["application_state"] not in {"prepared", "writing", "written"}
                or not isinstance(receipt["application_id"], str)
                or not isinstance(receipt["source_ids"], list)
                or any(not isinstance(source_id, str) for source_id in receipt["source_ids"])
                or not isinstance(receipt["baseline_application"], dict)
                or not isinstance(receipt["target_application"], dict)
                or not isinstance(receipt["baseline_sources"], dict)
                or not isinstance(receipt["target_sources"], dict)
                or not isinstance(receipt["context_digests"], dict)
                or not isinstance(receipt["analysis_digest"], str)):
            raise IntakePending("历史归岗恢复凭证格式异常")
        application_id = receipt["application_id"]
        application_lock = self.redis.lock(
            f"{self.application_lock_prefix}:web-stage:lock:{application_id}",
            timeout=120, blocking_timeout=0,
        )
        if not application_lock.acquire(blocking=False):
            raise IntakePending("应聘记录正在更新，历史归岗稍后重试")
        try:
            baseline = receipt["baseline_application"]
            target = receipt["target_application"]
            source_ids = receipt["source_ids"]
            sources = self._application_sources(application_id)
            if [source["record_id"] for source in sources] != source_ids:
                return {"status": "needs_review", "reason": "source_set_changed",
                        "source_count": len(source_ids)}
            if receipt["state"] == "done":
                self._renew_application_lock(application_lock)
                current = self.client.get_record(self.tables["应聘记录"], application_id)
                observed = self._retry_application_snapshot(current["fields"])
                if not self._retry_application_matches(observed, baseline, target, done=True):
                    return {"status": "needs_review", "reason": "application_changed",
                            "source_count": len(source_ids)}
                for source in sources:
                    if self._retry_source_snapshot(source["fields"]) != receipt["target_sources"][source["record_id"]]:
                        return {"status": "needs_review", "reason": "source_changed",
                                "source_count": len(source_ids)}
                return {"status": "updated", "source_count": len(source_ids),
                        "application_id": application_id, "job_id": target["岗位"][0],
                        "demand_id": target["招聘需求"][0] if target["招聘需求"] else None}

            application_fields = {
                "应聘编号": target["应聘编号"], "岗位": target["岗位"],
                "招聘需求": target["招聘需求"],
            }
            application_write_key = (
                f"{self.prefix}:write:{_key('update', '应聘记录', application_id, application_fields)}"
            )
            # 开写前复用本轮刚读到的来源，完整核对一次决策依赖。
            # 写后核实实际目标字段，避免正文后续补充让已完成写入留下假半完成回执。
            if not self._retry_contexts_unchanged(receipt, application_lock, sources):
                return {"status": "needs_review", "reason": "analysis_context_changed",
                        "source_count": len(source_ids)}
            if not self._retry_application_number_available(application_id, target["应聘编号"]):
                return {"status": "needs_review", "reason": "application_number_conflict",
                        "source_count": len(source_ids)}
            self._renew_application_lock(application_lock)
            current = self.client.get_record(self.tables["应聘记录"], application_id)
            observed = self._retry_application_snapshot(current["fields"])
            target_matches = self._retry_application_matches(observed, baseline, target)
            if receipt["application_state"] == "prepared" and observed != baseline:
                return {"status": "needs_review", "reason": "application_changed",
                        "source_count": len(source_ids)}
            if receipt["application_state"] == "writing" and not (observed == baseline or target_matches):
                return {"status": "needs_review", "reason": "application_changed",
                        "source_count": len(source_ids)}
            if receipt["application_state"] == "written" and not target_matches:
                return {"status": "needs_review", "reason": "application_changed",
                        "source_count": len(source_ids)}

            if receipt["application_state"] != "written":
                write_receipt = self._load(application_write_key)
                if target_matches and write_receipt is None:
                    # prepared/writing 期间人工恰好写成相同目标，不能冒认成恢复任务结果。
                    return {"status": "needs_review", "reason": "application_changed",
                            "source_count": len(source_ids)}
                if receipt["application_state"] == "prepared":
                    receipt["application_state"] = "writing"
                    self._save(key, receipt)
                self._renew_application_lock(application_lock)
                current = self._write("update", "应聘记录", application_fields, record_id=application_id)
                observed = self._retry_application_snapshot(current["fields"])
                if not self._retry_application_matches(observed, baseline, target):
                    raise IntakePending("历史归岗应聘写入尚未核实")
                receipt["application_state"] = "written"
                self._save(key, receipt)
            completed = set(receipt.get("completed_sources", []))
            for source_id in source_ids:
                self._renew_application_lock(application_lock)
                source = self.client.get_record(self.tables["投递来源"], source_id)
                source_snapshot = self._retry_source_snapshot(source["fields"])
                source_target = receipt["target_sources"][source_id]
                if source_snapshot == source_target:
                    completed.add(source_id)
                    continue
                if source_snapshot != receipt["baseline_sources"][source_id]:
                    return {"status": "needs_review", "reason": "source_changed",
                            "source_count": len(source_ids)}
                self._update("投递来源", source, {
                    "归岗依据": source_target["归岗依据"], "处理状态": source_target["处理状态"],
                })
                completed.add(source_id)
                receipt["completed_sources"] = sorted(completed)
                self._save(key, receipt)
            sources = self._application_sources(application_id)
            if [source["record_id"] for source in sources] != source_ids:
                return {"status": "needs_review", "reason": "source_set_changed",
                        "source_count": len(source_ids)}
            for source in sources:
                if self._retry_source_snapshot(source["fields"]) != receipt["target_sources"][source["record_id"]]:
                    return {"status": "needs_review", "reason": "source_changed",
                            "source_count": len(source_ids)}
            self._renew_application_lock(application_lock)
            confirmed = self.client.get_record(self.tables["应聘记录"], application_id)
            final_snapshot = self._retry_application_snapshot(confirmed["fields"])
            if not self._retry_application_matches(final_snapshot, baseline, target):
                return {"status": "needs_review", "reason": "application_changed",
                        "source_count": len(source_ids)}
            receipt.update(state="done", completed_sources=sorted(completed))
            self._save(key, receipt)
            return {"status": "updated", "source_count": len(source_ids),
                    "application_id": application_id, "job_id": target["岗位"][0],
                    "demand_id": target["招聘需求"][0] if target["招聘需求"] else None}
        finally:
            try:
                application_lock.release()
            except RedisError:
                pass

    def retry_job_analysis(self, source_id: str) -> dict:
        """先按标题、再按可用模型恢复旧失败来源，只窄更新归岗字段。"""
        if self.application_lock_prefix is None:
            raise ValueError("历史归岗恢复未配置应聘写入锁")
        self._discover()
        self.lock = self.redis.lock(self.lock_key, timeout=300, blocking_timeout=0)
        if not self.lock.acquire(blocking=False):
            raise IntakePending("同一 Base 的入库任务正在执行")
        try:
            self._pending()
            source = self.client.get_record(self.tables["投递来源"], source_id)
            application = self._linked_record(source["fields"], "关联应聘", "应聘记录")
            if application is None:
                return {"status": "needs_review", "reason": "incomplete_relation", "source_count": 1}
            application_id = application["record_id"]
            # 已有版本回执可能已写入应聘但尚未完成来源，继续原事务可避免遗留半完成状态。
            receipt_key = f"{self.prefix}:job-retry:{JOB_RETRY_RECEIPT_STRATEGY}:{application_id}"
            receipt = self._load(receipt_key)
            if receipt is not None:
                was_done = receipt.get("state") == "done"
                result = self._resume_job_retry(receipt_key, receipt)
                if result["status"] == "updated" and was_done:
                    result["status"] = "already_done"
                return result
            if _text(source["fields"].get("归岗依据")) != _JOB_RETRY_REASON:
                return {"status": "already_done", "source_count": 1}
            sources = self._application_sources(application_id)
            if not sources:
                return {"status": "needs_review", "reason": "incomplete_relation", "source_count": 1}
            if any(_text(row["fields"].get("归岗依据")) != _JOB_RETRY_REASON for row in sources):
                return {"status": "needs_review", "reason": "shared_with_other_source",
                        "source_count": len(sources)}
            if _links(application["fields"].get("岗位")) or _links(application["fields"].get("招聘需求")):
                return {"status": "needs_review", "reason": "application_already_assigned",
                        "source_count": len(sources)}
            candidate_id = _links(application["fields"].get("候选人"), target_table_id=self.tables["候选人"])
            if len(candidate_id) != 1:
                return {"status": "needs_review", "reason": "application_candidate_invalid",
                        "source_count": len(sources)}
            baseline = self._retry_application_snapshot(application["fields"])
            analysis_rows = self._analysis_rows()
            analysis_digest = self._analysis_digest(analysis_rows)
            targets = []
            context_digests = {}
            for grouped_source in sources:
                grouped_resume = self._linked_record(grouped_source["fields"], "关联简历", "简历版本")
                grouped_mailbox = self._mailbox_record(grouped_source["fields"])
                if (grouped_resume is None or grouped_mailbox is None or not self._has_original(grouped_resume)
                        or _links(grouped_resume["fields"].get("关联候选人"),
                                  target_table_id=self.tables["候选人"]) != candidate_id):
                    return {"status": "needs_review", "reason": "incomplete_relation",
                            "source_count": len(sources)}
                filename = _text(grouped_resume["fields"].get("原始文件名"))
                raw_text = _text(grouped_resume["fields"].get("解析文本"))
                if not filename:
                    return {"status": "needs_review", "reason": "filename_missing",
                            "source_count": len(sources)}
                context_digests[grouped_source["record_id"]] = self._retry_context_digest(
                    grouped_source, grouped_resume, grouped_mailbox)
                try:
                    structured = json.loads(_text(grouped_resume["fields"].get("结构化经历与技能")) or "{}")
                    saved_meta = structured.get("meta", {}) if isinstance(structured, dict) else {}
                    meta = _filename_meta(filename, FileMeta(
                        job_title=_text(grouped_source["fields"].get("原始职位名")) or None,
                        city=saved_meta.get("city") if isinstance(saved_meta.get("city"), str) else None,
                    ))
                    mailbox_owners = sorted(person["id"] for person in grouped_mailbox["fields"].get("飞书所有人", [])
                                            if isinstance(person, dict) and isinstance(person.get("id"), str))
                    if mailbox_owners != sorted(person["id"] for person in self.owners):
                        return {"status": "needs_review", "reason": "mailbox_owner_changed",
                                "source_count": len(sources)}
                    job, demand, reason, review, review_reason = self._job(
                        meta.job_title, meta.city, _text(grouped_mailbox["fields"].get("邮箱地址")),
                        _text(grouped_source["fields"].get("渠道")), filename=filename, raw_text=raw_text,
                        analysis_rows=analysis_rows, allow_auto_create=False,
                    )
                    demand_id = self._demand_id(job, demand, meta.city, analysis_rows)
                except (IntakeReview, TypeError, ValueError):
                    return {"status": "needs_review", "reason": "job_context_invalid",
                            "source_count": len(sources)}
                if review or job is None:
                    return {"status": "needs_review", "reason": "job_unresolved",
                            "review_reason": review_reason or "job_unresolved",
                            "source_count": len(sources)}
                targets.append((grouped_source, job["record_id"], demand_id, reason))
            if len({(job_id, demand_id) for _, job_id, demand_id, _ in targets}) != 1:
                return {"status": "needs_review", "reason": "shared_application_conflict",
                        "source_count": len(sources)}
            job_id, demand_id = targets[0][1:3]
            number = f"application:{_key(candidate_id[0], [job_id], demand_id)}"
            duplicates = [row for row in self._rows("应聘记录", "应聘编号", number)
                          if row["record_id"] != application_id]
            if duplicates:
                return {"status": "needs_review", "reason": "application_number_conflict",
                        "source_count": len(sources)}
            baseline_sources = {row["record_id"]: self._retry_source_snapshot(row["fields"])
                                for row in sources}
            target_sources = {}
            for grouped_source, _, _, reason in targets:
                target_sources[grouped_source["record_id"]] = {
                    **baseline_sources[grouped_source["record_id"]],
                    "归岗依据": reason, "处理状态": "已导入",
                }
            receipt = {
                "state": "prepared", "application_state": "prepared", "application_id": application_id,
                "source_ids": [row["record_id"] for row in sources],
                "baseline_application": baseline,
                "target_application": {**baseline, "应聘编号": number, "岗位": [job_id],
                                       "招聘需求": [demand_id] if demand_id else []},
                "baseline_sources": baseline_sources, "target_sources": target_sources,
                "context_digests": context_digests, "analysis_digest": analysis_digest,
                "completed_sources": [],
            }
            self._save(receipt_key, receipt)
            return self._resume_job_retry(receipt_key, receipt)
        finally:
            try:
                self.lock.release()
            except RedisError:
                pass
            self.lock = None

    def _application(self, candidate: dict, resume: dict, job: dict | None, demand_id: str | None,
                     city: str | None) -> dict:
        demand_id = self._demand_id(job, demand_id, city)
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
                parsed.meta = _filename_meta(attachment.file_name, parsed.meta)
            except Exception:
                self._update("简历版本", resume, {"解析状态": "失败待重试"})
                # 原件和来源已关联，可人工查看附件；推进收件游标让后续新邮件继续入库。
                raise IntakeReview("简历解析失败，原件已保存待人工查看") from None
            has_text = bool(parsed.raw_text.strip())
            filename_only_name = _filename_only_name(attachment.file_name) if not has_text else None
            if filename_only_name:
                parsed.meta = replace(parsed.meta, person_name=filename_only_name)
            if resume["fields"].get("解析状态") != "已解析":
                resume = self._update("简历版本", resume, {
                    # 文件名可用于建档与标题归岗，正文未提取成功时仍明确保留失败状态。
                    "解析状态": "已解析" if has_text else "失败待重试", "解析文本": parsed.raw_text,
                    "结构化经历与技能": json.dumps({"email": parsed.email, "phone": parsed.phone,
                        "skills": parsed.skills, "meta": asdict(parsed.meta)}, ensure_ascii=False),
                })
            source = self._update("投递来源", source, {"原始职位名": parsed.meta.job_title or ""})
            candidate = self._candidate(parsed, digest, filename_only_name=filename_only_name)
            existing_candidate = self._linked_record(resume["fields"], "关联候选人", "候选人")
            if existing_candidate and existing_candidate["record_id"] != candidate["record_id"]:
                raise IntakeReview("简历已关联其他候选人，等待身份核对")
            resume = self._update("简历版本", resume, {"关联候选人": [candidate["record_id"]]})
            if original_application is not None:
                application = self._restore_application(original_application, candidate, resume)
                reason = _text(source["fields"].get("归岗依据"))
                review = source["fields"].get("处理状态") != "已导入"
            else:
                job, demand, reason, review, _review_reason = self._job(
                    parsed.meta.job_title, parsed.meta.city, mailbox, channel,
                    filename=attachment.file_name, raw_text=parsed.raw_text,
                )
                application = self._application(candidate, resume, job, demand, parsed.meta.city)
            self._update("投递来源", source, {"关联应聘": [application["record_id"]], "归岗依据": reason,
                         "处理状态": "待确认归岗" if review else "已导入"})
            result.application_record_ids.append(application["record_id"])
            if review or not has_text or candidate["fields"].get("状态") == "待核对身份":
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
