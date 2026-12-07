"""飞书招聘需求和邮件模板管理。"""
from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from redis.exceptions import LockError

from app.integrations.feishu import FeishuError
from app.integrations.feishu.client import bitable_links
from app.services.feishu_candidate_email import validate_candidate_email_template
from app.services.feishu_recruitment import HR_ROLES, _condition, _plain, person_ids

_EDIT_ROLES = {"招聘管理员", "招聘负责人"}
_TEMPLATE_READ_ROLES = _EDIT_ROLES | {"招聘专员"}
_DEMAND = "招聘需求"
_POSITION = "岗位库"
_TEMPLATE = "邮件模板"
_DEMAND_FIELDS = ["需求编号", "关联岗位", "部门", "城市", "用工类型", "计划人数", "状态", "招聘负责人"]
_DEMAND_PEOPLE = ("需求人", "招聘负责人", "简历审核人", "约面负责人", "默认面试官")
_POSITION_FIELDS = ["标准名称", "岗位编号", "岗位类别"]
_TEMPLATE_FIELDS = ["模板名称", "用途编码", "版本", "实际发送主题", "正文纯文本", "正文HTML",
                    "发布状态", "可发送", "允许变量", "必填变量"]
_DEMAND_CHANGES = {"status": "状态", "planned_count": "计划人数", "city": "城市", "department": "部门"}
_TEMPLATE_CHANGES = {"name": "模板名称", "subject": "实际发送主题", "body": "正文纯文本",
                     "purpose": "用途编码", "version": "版本", "status": "发布状态"}
_DEMAND_TYPES = {"状态": 3, "计划人数": 2, "城市": 1, "部门": 1}
_TEMPLATE_TYPES = {"模板名称": 1, "实际发送主题": 1, "正文纯文本": 1, "用途编码": 1, "版本": 1,
                   "发布状态": 3, "正文HTML": 1, "内容SHA256": 1, "可发送": 7}
_RECORD_ID = r"^rec[A-Za-z0-9_-]{1,100}$"


class DemandPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str | None = Field(default=None, min_length=1, max_length=100)
    planned_count: StrictInt | None = Field(default=None, ge=0)
    city: str | None = Field(default=None, max_length=200)
    department: str | None = Field(default=None, max_length=200)


class TemplatePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    subject: str | None = Field(default=None, max_length=1000)
    body: str | None = Field(default=None, max_length=100_000)
    purpose: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,99}$")
    version: str | None = Field(default=None, min_length=1, max_length=100)
    status: str | None = Field(default=None, min_length=1, max_length=100)
    expected_version: str | None = Field(default=None, max_length=100)


def _public(row: dict, field_names: list[str]) -> dict:
    fields = row["fields"]
    return {"record_id": row["record_id"], "fields": {name: fields[name] for name in field_names if name in fields}}


def _option_names(definitions: dict, field: str) -> list[str]:
    try:
        return [option["name"] for option in definitions[field]["property"]["options"]]
    except (TypeError, KeyError):
        raise FeishuError(f"飞书未返回「{field}」的选项信息") from None


def _field_updates(body: BaseModel, fields: dict[str, str]) -> dict:
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
    if not changes or any(value is None for value in changes.values()):
        raise HTTPException(422, "请提交至少一个有效的修改字段")
    return {fields[name]: value for name, value in changes.items()}


def _matches(fields: dict, expected: dict, types: dict) -> bool:
    for name, value in expected.items():
        current = fields.get(name)
        if types[name] == 1:
            current = _plain(current)
        elif types[name] == 2 and type(current) not in (int, float):
            return False
        if current != value:
            return False
    return True


class RecruitmentBusiness:
    def __init__(self, runtime, *, tables: dict) -> None:
        self.runtime = runtime
        self.client = runtime.client
        self.tables = tables

    def _table(self, name: str) -> str:
        table_id = self.tables.get(name)
        if not table_id:
            raise HTTPException(503, f"飞书尚未配置「{name}」表")
        return table_id

    def _record(self, table: str, record_id: str) -> dict:
        try:
            row = self.client.get_record(table, record_id)
        except FeishuError as exc:
            if exc.http_status == 404 or exc.code == 1254043:
                raise HTTPException(404, "飞书记录不存在或已不可见") from None
            raise
        if row.get("record_id") != record_id:
            raise FeishuError("飞书读回了不同的记录")
        return row

    def demands(self, open_id: str) -> dict:
        role = self.runtime._member(open_id)["招聘角色"]
        can_edit = role in _EDIT_ROLES
        if role not in HR_ROLES | {"面试官", "管理层查看"}:
            raise HTTPException(403, "当前招聘角色无权查看招聘需求")
        table = self._table(_DEMAND)
        definitions = self.runtime._schema(table, {"状态": 3, "用工类型": 3, "招聘负责人": 11})
        server_filter = None
        names = _DEMAND_FIELDS
        if not can_edit:
            names = list(dict.fromkeys([*_DEMAND_FIELDS, *_DEMAND_PEOPLE]))
            server_filter = {"conjunction": "or", "conditions": [
                _condition(name, "contains", [open_id]) for name in _DEMAND_PEOPLE
            ]}
        rows = self.client.search_records(table, server_filter, field_names=names)
        if not can_edit:
            # 飞书应用可读全表，返回前仍核对需求实际参与人。
            rows = [row for row in rows if any(open_id in person_ids(row["fields"].get(name))
                                               for name in _DEMAND_PEOPLE)]
        # 仅统计已核权需求，按应聘记录 ID 去重，同一应聘在每条关联需求中只计一次。
        application_ids = {row["record_id"]: set() for row in rows}
        if application_ids:
            applications = self.client.search_records(self._table("应聘记录"), field_names=["招聘需求"])
            for application in applications:
                try:
                    demand_ids = bitable_links(application["fields"].get("招聘需求"), target_table_id=table)
                except ValueError:
                    raise FeishuError("应聘记录的招聘需求关联格式无效") from None
                for demand_id in demand_ids:
                    if demand_id in application_ids:
                        application_ids[demand_id].add(application["record_id"])
        position_table = self._table(_POSITION)
        position_ids = set()
        for row in rows:
            try:
                position_ids.update(bitable_links(row["fields"].get("关联岗位"), target_table_id=position_table))
            except ValueError:
                raise FeishuError("招聘需求的岗位关联格式无效") from None
        positions = [row for row in self.client.search_records(position_table, field_names=_POSITION_FIELDS)
                     if row["record_id"] in position_ids] if position_ids else []
        return {"items": [_public(row, _DEMAND_FIELDS) for row in rows], "can_edit": can_edit,
                "options": {name: _option_names(definitions, name) for name in ("状态", "用工类型")},
                "positions": [_public(row, _POSITION_FIELDS) for row in positions],
                "application_counts": {demand_id: len(ids) for demand_id, ids in application_ids.items()}}

    def templates(self, open_id: str) -> dict:
        role = self.runtime._member(open_id)["招聘角色"]
        if role not in _TEMPLATE_READ_ROLES:
            raise HTTPException(403, "当前招聘角色无权查看邮件模板")
        table = self._table(_TEMPLATE)
        definitions = self.runtime._schema(table, {"发布状态": 3})
        rows = self.client.search_records(table, field_names=_TEMPLATE_FIELDS)
        return {"items": [_public(row, _TEMPLATE_FIELDS) for row in rows], "can_edit": role in _EDIT_ROLES,
                "options": {"发布状态": _option_names(definitions, "发布状态")}}

    def _patch(self, open_id, table, record_id, prepare, field_types, public_fields):
        if self.runtime._member(open_id)["招聘角色"] not in _EDIT_ROLES:
            raise HTTPException(403, "只有招聘负责人或招聘管理员可以编辑")
        lock_key = f"{self.runtime.prefix}:web-business:{table}:{record_id}"
        try:
            with self.runtime.redis.lock(lock_key, timeout=60, blocking_timeout=0) as lock:
                row = self._record(table, record_id)
                changes = prepare(row["fields"])
                if not changes:
                    return _public(row, public_fields)
                if not lock.reacquire():
                    raise HTTPException(409, "该记录正在更新，请刷新后重试")
                # 飞书写响应损坏时只读回同一记录确认本次字段，避免盲重发。
                try:
                    self.client.update_record(table, record_id, changes)
                except FeishuError as exc:
                    if not exc.outcome_unknown:
                        raise
                observed = self._record(table, record_id)
                if not _matches(observed["fields"], changes, field_types):
                    raise HTTPException(409, "本次更新结果尚未核实，请在飞书核对原记录")
                return _public(observed, public_fields)
        except LockError:
            raise HTTPException(409, "该记录正在更新，请刷新后查看") from None

    def update_demand(self, open_id: str, record_id: str, body: DemandPatch) -> dict:
        table = self._table(_DEMAND)

        def prepare(fields):
            changes = _field_updates(body, _DEMAND_CHANGES)
            definitions = self.runtime._schema(table, {name: _DEMAND_TYPES[name] for name in changes})
            if "状态" in changes and changes["状态"] not in _option_names(definitions, "状态"):
                raise HTTPException(422, "需求状态不在飞书当前选项中")
            return {name: value for name, value in changes.items()
                    if not _matches(fields, {name: value}, _DEMAND_TYPES)}

        return self._patch(open_id, table, record_id, prepare, _DEMAND_TYPES, _DEMAND_FIELDS)

    def update_template(self, open_id: str, record_id: str, body: TemplatePatch) -> dict:
        table = self._table(_TEMPLATE)

        def prepare(fields):
            if body.expected_version is not None and body.expected_version != _plain(fields.get("版本")):
                raise HTTPException(409, "模板版本已变化，请刷新后再编辑")
            changes = {name: value for name, value in _field_updates(body, _TEMPLATE_CHANGES).items()
                       if not _matches(fields, {name: value}, _TEMPLATE_TYPES)}
            if not changes:
                return changes
            if "用途编码" in changes:
                raise HTTPException(409, "模板用途编码关联发送流程，不能在网站中修改")
            published = fields.get("发布状态") == "已发布"
            content_fields = set(changes) & {"模板名称", "实际发送主题", "正文纯文本"}
            if published and "版本" in changes:
                raise HTTPException(409, "已发布模板保存内容时由系统自动递增版本")
            if "正文纯文本" in changes:
                changes["正文HTML"] = ""
            if changes.keys() & {"实际发送主题", "正文纯文本", "正文HTML"}:
                content = [changes[name] if name in changes else _plain(fields.get(name))
                           for name in ("实际发送主题", "正文纯文本", "正文HTML")]
                encoded = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
                changes["内容SHA256"] = hashlib.sha256(encoded.encode()).hexdigest()
            if published and content_fields:
                try:
                    changes["版本"] = str(int(_plain(fields.get("版本"))) + 1)
                except ValueError:
                    raise HTTPException(409, "已发布模板版本须为整数，请先在飞书核对") from None
                changes.update({"发布状态": "已发布", "可发送": True})
            elif changes.get("发布状态") == "已发布":
                changes["可发送"] = True
            else:
                # 草稿、迁入待核对与停用状态均不能进入候选人发件选择。
                changes["可发送"] = False
            definitions = self.runtime._schema(table, {name: _TEMPLATE_TYPES[name] for name in changes})
            if "发布状态" in changes and changes["发布状态"] not in _option_names(definitions, "发布状态"):
                raise HTTPException(422, "发布状态不在飞书当前选项中")
            candidate = {**fields, **changes}
            if changes.get("发布状态") == "已发布" or published and content_fields:
                validate_candidate_email_template(candidate, require_sendable=False)
            return changes

        return self._patch(open_id, table, record_id, prepare, _TEMPLATE_TYPES, _TEMPLATE_FIELDS)


def create_business_router(service: RecruitmentBusiness, principal, require_origin) -> APIRouter:
    router = APIRouter()
    actor = Depends(principal)
    record = Path(pattern=_RECORD_ID)
    same_origin = [Depends(require_origin)]

    @router.get("/demands")
    def demands(response: Response, open_id: str = actor):
        response.headers["Cache-Control"] = "no-store"
        return service.demands(open_id)

    @router.patch("/demands/{record_id}", dependencies=same_origin)
    def update_demand(body: DemandPatch, response: Response, record_id: str = record, open_id: str = actor):
        response.headers["Cache-Control"] = "no-store"
        return service.update_demand(open_id, record_id, body)

    @router.get("/templates")
    def templates(response: Response, open_id: str = actor):
        response.headers["Cache-Control"] = "no-store"
        return service.templates(open_id)

    @router.patch("/templates/{record_id}", dependencies=same_origin)
    def update_template(body: TemplatePatch, response: Response, record_id: str = record, open_id: str = actor):
        response.headers["Cache-Control"] = "no-store"
        return service.update_template(open_id, record_id, body)

    return router
