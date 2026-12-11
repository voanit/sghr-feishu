"""招聘网站的简历、应聘进度及面试查询，阶段更新沿用投递和邮箱授权。"""
from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime
from itertools import islice
from typing import Literal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from redis.exceptions import LockError

from app.integrations.feishu import FeishuError
from app.integrations.feishu.client import bitable_links
from app.services.feishu_attachment_preview import create_attachment_preview_router
from app.services.feishu_candidate_email import (
    CandidateEmailPreview,
    CandidateEmails,
    CandidateEmailSend,
)
from app.services.feishu_offer_attachment import create_offer_attachment_router
from app.services.feishu_read_snapshot import read_snapshot
from app.services.feishu_recruitment import (
    HR_ROLES,
    RecruitmentError,
    _condition,
    _plain,
    mailbox_scope,
    person_ids,
)
from app.services.feishu_training_camp import TrainingCamp, TrainingCampChange
from app.services.feishu_web_notifications import (
    NotificationPreview,
    NotificationSend,
    WebNotifications,
)

_MAIL_FIELDS = ["邮箱地址", "用途", "飞书所有人", "迁入启用", "归属确认状态", "自动拉取设置"]
_SOURCE = ["邮箱连接", "关联简历", "关联应聘", "接收时间", "原始职位名", "处理状态"]
_RESUME = ["关联候选人", "姓名", "原始文件名", "解析状态", "简历附件", "可访问人员"]
_APPLICATION = ["阶段", "流程状态", "可访问人员"]
_APPLICATION_PARTICIPANTS = ("招聘负责人", "协作人")
_APPLICATION_LINKS = ["候选人", "岗位"]
_POSITION = ["标准名称", "岗位类别", "状态", "核实状态", "归并目标"]
_INTERVIEW = ["关联应聘", "面试官", "开始时间", "结束时间", "面试方式", "地点或会议链接", "状态", "结果", "评价", "面试确认", "轮次"]
_TABLES = {"邮箱连接", "投递来源", "简历版本", "应聘记录", "候选人"}
_RECORD_ID = r"^rec[A-Za-z0-9_-]{1,100}$"
JobCategory = Literal["", "教研", "区域运营", "伴学师", "技术"]
_CONFIRMATIONS = ["未确认", "确认参加", "不参加"]
_SCHEDULABLE_STAGES = {"待联系", "已联系", "待面试", "面试中", "待决策"}


class StageChange(BaseModel):
    stage: str = Field(min_length=1, max_length=100)
    expected_stage: str = Field(max_length=100)
    expected_application_id: str | None = Field(default=None, pattern=_RECORD_ID)


class InterviewConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    application_id: str = Field(pattern=_RECORD_ID)
    confirmation: Literal["未确认", "确认参加", "不参加"]
    expected_confirmation: str = Field(max_length=100)
    expected_stage: str = Field(max_length=100)


class InterviewSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{16,100}$")
    expected_stage: str = Field(max_length=100)
    round_name: str = Field(default="初试", min_length=1, max_length=100)
    start_at: StrictInt = Field(gt=0)
    end_at: StrictInt = Field(gt=0)
    method: str = Field(min_length=1, max_length=100)
    location: str = Field(min_length=1, max_length=1000)
    interviewer_ids: list[str] = Field(min_length=1, max_length=30)


def _owned_mailbox(fields: dict, open_id: str) -> bool:
    # 展示范围取邮箱配置里的飞书人员关联；迁移和采集开关只约束重新收件。
    return open_id in person_ids(fields.get("飞书所有人")) and fields.get("用途") == "收件"


def _stage(fields: dict) -> dict:
    return {"stage": fields.get("阶段") or "", "phase": fields.get("流程状态") or ""}


def _date(fields: dict, name: str) -> int | None:
    value = fields.get(name)
    return value if type(value) is int else None


def _named_people(value: object) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [{"id": person["id"], "name": person.get("name") or ""} for person in value
            if isinstance(person, dict) and isinstance(person.get("id"), str) and person["id"]]


def _page(items: list[dict], page: int, limit: int) -> dict:
    start = (page - 1) * limit
    return {"items": items[start:start + limit], "total": len(items)}


def _attachments(fields: dict) -> list[dict]:
    attachments = fields.get("简历附件")
    if not isinstance(attachments, list):
        return []
    return [item for item in attachments if isinstance(item, dict) and isinstance(item.get("file_token"), str)
            and item["file_token"]]


def _attachment_name(attachment: dict, resume: dict) -> str:
    return attachment.get("name") or _plain(resume.get("原始文件名")) or "简历附件"


def create_web_resume_router(runtime, *, tables, principal, require_origin, connections, pull, job,
                             notification_chat_id: str = "", notification_default_owner: str = "",
                             mailbox_settings=None, session_principal=None) -> APIRouter:
    if _TABLES - tables.keys() or any(not tables[name] for name in _TABLES):
        raise RecruitmentError("网站未配置邮箱连接、投递来源、简历版本、候选人或应聘记录表")

    router = APIRouter()
    client = runtime.client
    session_actor = session_principal or principal
    training_camp = TrainingCamp(runtime, tables=tables)

    def linked_id(fields: dict, name: str, target: str) -> str | None:
        try:
            ids = bitable_links(fields.get(name), target_table_id=tables[target])
        except ValueError:
            return None
        # 网页只处理明确关联的记录，多条或缺失时交给飞书里原有的人工核对流程。
        return ids[0] if len(ids) == 1 else None

    def load(table: str, record_id: str) -> dict:
        try:
            row = client.get_record(tables[table], record_id)
        except FeishuError as exc:
            if exc.http_status == 404 or exc.code == 1254043:  # RecordIdNotFound
                raise HTTPException(404, "该招聘记录不存在或已不可见") from None
            raise
        if row.get("record_id") != record_id:
            raise FeishuError("飞书读回了不同的招聘记录")
        return row["fields"]

    def record_fields(table: str, field_names: list[str], record_ids: list[str] | None = None) -> dict[str, dict]:
        rows = (client.search_records(tables[table], field_names=field_names) if record_ids is None
                else client.get_records(tables[table], record_ids))
        # 关联范围批量查询立即投影列表需要的字段，正文与其他业务数据不进入列表处理。
        return {row["record_id"]: {name: row["fields"][name] for name in field_names if name in row["fields"]}
                for row in rows}

    def standard_positions(record_ids: list[str] | None = None) -> dict[str, dict]:
        # 渠道自动建档的旧岗位仍待核实，网站标准归岗只展示当前有效的已核实岗位。
        try:
            return {record_id: fields for record_id, fields in record_fields("岗位库", _POSITION, record_ids).items()
                    if fields.get("状态") == "启用" and fields.get("核实状态") == "已核实"
                    and not bitable_links(fields.get("归并目标"), target_table_id=tables["岗位库"])}
        except ValueError:
            raise FeishuError("岗位库的归并目标关联格式无效") from None

    def can_pull(mailbox_id: str, fields: dict, open_id: str) -> bool:
        return (connections.get(mailbox_id, {}).get("owner_open_id") == open_id
                and fields.get("迁入启用") is True and _plain(fields.get("归属确认状态")) == "已确认"
                and person_ids(fields.get("飞书所有人")) == {open_id}
                and bool(runtime.redis.get(f"{mailbox_scope(runtime.app_id, mailbox_id)}:ready")))

    def mailbox_rows(open_id: str, field_names: list[str], *, all_resumes: bool = False) -> dict[str, dict]:
        query = None if all_resumes else {
            "conjunction": "and", "conditions": [_condition("飞书所有人", "contains", [open_id])],
        }
        rows = client.search_records(tables["邮箱连接"], query, field_names=field_names)
        return {row["record_id"]: row["fields"] for row in rows
                if row["fields"].get("用途") == "收件" and (all_resumes or _owned_mailbox(row["fields"], open_id))}

    def available_mailboxes(open_id: str, *, all_resumes: bool = False) -> dict[str, dict]:
        return {
            mailbox_id: {
                "id": mailbox_id, "email": _plain(fields.get("邮箱地址")),
                "owners": _named_people(fields.get("飞书所有人")),
                "can_pull": can_pull(mailbox_id, fields, open_id),
            }
            for mailbox_id, fields in mailbox_rows(open_id, _MAIL_FIELDS, all_resumes=all_resumes).items()
        }

    def mailbox_sources(mailbox_ids, field_names: list[str]):
        # 每个条件只传一个收件邮箱 ID，返回后仍逐条校验唯一关联及邮箱归属。
        box_ids = iter(mailbox_ids)
        while batch := list(islice(box_ids, 10)):
            rows = client.search_records(tables["投递来源"], {
                "conjunction": "or", "conditions": [_condition("邮箱连接", "contains", [box]) for box in batch],
            }, page_size=200, field_names=field_names)
            for row in rows:
                fields = row["fields"]
                box = linked_id(fields, "邮箱连接", "邮箱连接")
                if box in batch:
                    yield row["record_id"], fields, box

    def application_sources(open_id: str) -> dict[str, list[tuple[str, str | None]]]:
        mailboxes = mailbox_rows(open_id, ["用途", "飞书所有人"])
        sources = {}
        for source_id, fields, _ in mailbox_sources(mailboxes, ["邮箱连接", "关联应聘", "关联简历"]):
            application_id = linked_id(fields, "关联应聘", "应聘记录")
            if application_id:
                resume_id = linked_id(fields, "关联简历", "简历版本")
                sources.setdefault(application_id, []).append((source_id, resume_id))
        return sources

    def own_application_ids(rows: dict[str, dict], sources: dict, open_id: str) -> set[str]:
        # 简历采集和人工分配都能使应聘进入本人范围，单有可访问人员权限不构成参与关系。
        return {record_id for record_id, fields in rows.items() if record_id in sources
                or any(open_id in person_ids(fields.get(name)) for name in _APPLICATION_PARTICIPANTS)}

    def application_names(fields: dict, candidates: dict, positions: dict) -> dict:
        candidate = candidates.get(linked_id(fields, "候选人", "候选人"), {})
        position = positions.get(linked_id(fields, "岗位", "岗位库"), {})
        return {"candidate_name": _plain(candidate.get("姓名")), "position_title": _plain(position.get("标准名称")),
                "position_category": _plain(position.get("岗位类别"))}

    def require_tables(*names: str) -> None:
        for name in names:
            if not tables.get(name):
                raise HTTPException(503, f"飞书尚未配置「{name}」表")

    def stage_options() -> list[str]:
        definitions = runtime._schema(tables["应聘记录"], {"阶段": 3, "阶段更新时间": 5})
        return [option["name"] for option in definitions["阶段"]["property"]["options"]]

    def can_manage(fields: dict, open_id: str, role: str) -> bool:
        return role in HR_ROLES and any(open_id in person_ids(fields.get(name)) for name in
                                       ("可访问人员", *_APPLICATION_PARTICIPANTS))

    def managed_application(application_id: str, open_id: str) -> dict:
        # 成员资格与应聘记录相互独立，仍须两者都读回并通过核权后才读取候选人等业务详情。
        with ThreadPoolExecutor(max_workers=2) as executor:
            member_request = executor.submit(copy_context().run, runtime._member, open_id)
            application_request = executor.submit(copy_context().run, load, "应聘记录", application_id)
            try:
                role = member_request.result()["招聘角色"]
            except RecruitmentError:
                # 网站会话仍存在但成员已停用时，保持通用登录依赖的重新登录语义。
                raise HTTPException(401, "飞书登录已失效或招聘成员未授权") from None
            fields = application_request.result()
        if not can_manage(fields, open_id, role):
            raise HTTPException(403, "当前成员不能办理该应聘记录")
        return fields

    def interview_item(record_id: str, fields: dict) -> dict:
        return {"id": record_id, "start_at": _date(fields, "开始时间"), "end_at": _date(fields, "结束时间"),
                "round_name": _plain(fields.get("轮次")),
                "interviewers": _named_people(fields.get("面试官")), "method": fields.get("面试方式") or "",
                "location": _plain(fields.get("地点或会议链接")), "status": fields.get("状态") or "",
                "result": fields.get("结果") or "", "confirmation": fields.get("面试确认") or "未确认"}

    def enabled_interviewers() -> list[dict]:
        rows = client.search_records(runtime.members_table, field_names=[
            "企业标识", "应用内用户标识", "飞书人员", "招聘角色", "启用",
        ])
        members = {}
        for row in rows:
            fields = row["fields"]
            member_id = _plain(fields.get("应用内用户标识"))
            if (fields.get("启用") is True and _plain(fields.get("企业标识")) == runtime.tenant_key
                    and fields.get("招聘角色") in HR_ROLES | {"面试官", "管理层查看"}
                    and member_id.startswith("ou_")):
                people = _named_people(fields.get("飞书人员"))
                members[member_id] = {"id": member_id, "name": next(
                    (person["name"] for person in people if person["id"] == member_id), "") or member_id}
        return sorted(members.values(), key=lambda person: (person["name"], person["id"]))

    def application_context(application_id: str, open_id: str, fields: dict | None = None) -> dict:
        fields = managed_application(application_id, open_id) if fields is None else fields
        require_tables("岗位库", "面试记录")
        candidate_id = linked_id(fields, "候选人", "候选人")
        position_id = linked_id(fields, "岗位", "岗位库")
        # 应聘核权完成后独立读取相关档案；复制请求上下文，沿用本请求已验证的身份与字段。
        with ThreadPoolExecutor(max_workers=4) as executor:
            candidate_request = executor.submit(copy_context().run, load, "候选人", candidate_id) if candidate_id else None
            position_request = executor.submit(copy_context().run, load, "岗位库", position_id) if position_id else None
            interviews_request = executor.submit(copy_context().run, client.search_records, tables["面试记录"], {
                "conjunction": "and", "conditions": [_condition("关联应聘", "contains", [application_id])],
            }, field_names=_INTERVIEW)
            candidate = candidate_request.result() if candidate_request else {}
            position = position_request.result() if position_request else {}
            rows = interviews_request.result()
        interviews = [interview_item(row["record_id"], row["fields"]) for row in rows
                      if linked_id(row["fields"], "关联应聘", "应聘记录") == application_id]
        return {"id": application_id, **_stage(fields), "can_manage": True,
                "candidate": {"name": _plain(candidate.get("姓名")), "email": _plain(candidate.get("邮箱")),
                              "phone": _plain(candidate.get("手机号"))},
                "position_title": _plain(position.get("标准名称")),
                # Offer 正文对应本次应聘已确认的聘用文件，不使用候选人的简历附件代替。
                "offer_attachments": fields.get("Offer附件") or [],
                "owners": _named_people(fields.get("招聘负责人")),
                "access": {name: sorted(person_ids(fields.get(name))) for name in
                           ("可访问人员", *_APPLICATION_PARTICIPANTS)},
                "interviews": sorted(interviews, key=lambda item: (item["start_at"] or 0, item["id"]), reverse=True)}

    def notification_context(application_id: str, open_id: str, body: NotificationPreview) -> dict:
        context = application_context(application_id, open_id)
        if context["stage"] != body.expected_stage:
            raise HTTPException(409, "应聘阶段已变化，请刷新后重新预览")
        if not notification_chat_id:
            raise HTTPException(503, "尚未配置招聘通知群")
        candidate_name, position_title = context["candidate"]["name"], context["position_title"]
        if not candidate_name or not position_title:
            raise HTTPException(422, "候选人姓名或岗位未配置完整，请先在飞书核对")
        people = list(context["owners"])
        snapshot = {key: value for key, value in context.items() if key != "interviews"}
        lines = [f"候选人：{candidate_name}", f"岗位：{position_title}"]
        if body.kind == "interview":
            if context["phase"] == "已结束" or context["stage"] not in _SCHEDULABLE_STAGES:
                raise HTTPException(409, "当前应聘已不处于面试阶段，请先核对候选人的最新进度")
            interview = next((item for item in context["interviews"] if item["id"] == body.interview_id), None)
            if interview is None:
                raise HTTPException(422, "请选择该应聘记录下的面试安排")
            if (not interview["start_at"] or not interview["end_at"]
                    or interview["end_at"] <= interview["start_at"] or not interview["location"]):
                raise HTTPException(422, "面试起止时间或地点未配置完整，请先在飞书核对")
            if interview["status"] != "已安排":
                raise HTTPException(422, "请先在飞书将面试设为已安排")
            if interview["confirmation"] == "不参加":
                raise HTTPException(409, "该候选人已确认不参加，请先核对面试答复或重新安排")
            snapshot["interview"] = interview
            people.extend(interview["interviewers"])
            start, end = interview["start_at"], interview["end_at"]
            lines.extend([f"面试时间：{format_time(start)} 至 {format_time(end)}",
                          f"面试方式：{interview['method']}", f"地点或会议链接：{interview['location']}",
                          f"面试确认：{interview['confirmation']}"])
            subject = f"面试通知 · {candidate_name} · {position_title}"
        else:
            if not body.start_at or not body.location.strip() or not body.contact_name.strip():
                raise HTTPException(422, "请填写真实入职时间、报到地点和报到联系人")
            lines.extend([f"入职时间：{format_time(body.start_at)}", f"报到地点：{body.location.strip()}",
                          f"报到联系人：{body.contact_name.strip()}"])
            if body.contact_phone.strip():
                lines.append(f"联系电话：{body.contact_phone.strip()}")
            subject = f"入职通知 · {candidate_name} · {position_title}"
        if not people and notification_default_owner:
            people = [{"id": notification_default_owner, "name": "默认招聘负责人"}]
        people = list({person["id"]: person for person in people}.values())
        if not people:
            raise HTTPException(422, "招聘负责人或面试官未配置，请先在飞书核对")
        lines.extend([f"应聘记录：{runtime.base_url}?table={tables['应聘记录']}&record={application_id}",
                      "请负责人查看并完成候选人联系。"])
        return {"snapshot": snapshot,
                "preview": {"kind": body.kind, "channel": "feishu_group",
                            "recipient": {"chat_id": notification_chat_id, "mentions": people},
                            "subject": subject, "body": "\n".join(lines), "attachments": []}}

    def format_time(value: int) -> str:
        try:
            return datetime.fromtimestamp(value / 1000, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            raise HTTPException(422, "日期超出有效范围，请核对") from None

    notifications = WebNotifications(runtime, notification_context, managed_application)
    candidate_emails = CandidateEmails(runtime, tables=tables, mailboxes=mailbox_settings,
                                       context=application_context, authorize=managed_application)
    router.include_router(create_offer_attachment_router(
        runtime, tables=tables, principal=principal, require_origin=require_origin,
        managed_application=managed_application,
    ))

    def authorized_source(source_id: str, open_id: str, *, all_resumes: bool = False) -> tuple[dict, str, dict]:
        source = load("投递来源", source_id)
        mailbox_id = linked_id(source, "邮箱连接", "邮箱连接")
        if not mailbox_id:
            raise HTTPException(404, "该投递不属于本人已授权的邮箱")
        mailbox_fields = load("邮箱连接", mailbox_id)
        if mailbox_fields.get("用途") != "收件" or (not all_resumes and not _owned_mailbox(mailbox_fields, open_id)):
            raise HTTPException(404, "该投递不属于所选收件范围")
        resume_id = linked_id(source, "关联简历", "简历版本")
        if not resume_id:
            raise HTTPException(404, "该投递没有已关联的简历")
        resume = load("简历版本", resume_id)
        return source, resume_id, resume

    router.include_router(create_attachment_preview_router(
        runtime, principal=principal, authorize_source=authorized_source, tables=tables,
        attachments=_attachments, attachment_name=_attachment_name,
    ))

    @router.get("/resumes")
    def resumes(response: Response, page: int = Query(default=1, ge=1), limit: int = Query(default=25, ge=1, le=100),
                q: str = Query(default="", max_length=100), mailbox_id: str = Query(default="", max_length=100),
                scope: Literal["mine", "all"] = "mine",
                category: JobCategory = "",
                fresh: bool = False,
                open_id: str = Depends(principal)):
        response.headers["Cache-Control"] = "no-store"
        role = runtime._member(open_id)["招聘角色"]
        # 成员资格每次实时核验，短快照只复用列表结果；手动刷新和业务写入后立即读取飞书。
        arguments = {"page": page, "limit": limit, "q": q, "mailbox_id": mailbox_id,
                     "scope": scope, "category": category, "role": role}
        return read_snapshot(runtime, open_id, "resumes", arguments,
                             lambda: load_resumes(page, limit, q, mailbox_id, scope, category, open_id, role), fresh=fresh)

    def load_resumes(page: int, limit: int, q: str, mailbox_id: str, scope: str,
                     category: str, open_id: str, role: str) -> dict:
        # 所有已启用招聘成员可切换全部简历；默认筛选仍取当前飞书用户关联的全部收件邮箱。
        all_resumes = scope == "all"
        mailboxes = available_mailboxes(open_id, all_resumes=all_resumes)
        if mailbox_id and mailbox_id not in mailboxes:
            raise HTTPException(404, "该邮箱不在本人范围内")
        can_write = role in HR_ROLES
        result = {"items": [], "total": 0, "mailboxes": sorted(mailboxes.values(), key=lambda item: item["email"]),
                  "stage_options": [], "can_update_stage": can_write}
        if not mailboxes:
            return result

        sources = list(mailbox_sources([mailbox_id] if mailbox_id else mailboxes, _SOURCE))
        if not sources:
            return result

        term = q.strip().casefold()
        sources.sort(key=lambda source: (_date(source[1], "接收时间") or 0, source[0]), reverse=True)
        total_sources = len(sources)
        page_sources = not term and not category
        if page_sources:
            # 无关联字段筛选时先按来源分页，首屏只补读当前页档案，未关联的待处理来源照常计数。
            start = (page - 1) * limit
            sources = sources[start:start + limit]
        # 纯投递批次只读来源，已关联的简历和应聘各自补查，避免空关联阻断收件箱。
        resume_ids = {source_id: linked_id(fields, "关联简历", "简历版本") for source_id, fields, _ in sources}
        application_ids = {source_id: linked_id(fields, "关联应聘", "应聘记录") for source_id, fields, _ in sources}
        with ThreadPoolExecutor(max_workers=4) as executor:
            resumes_request = executor.submit(copy_context().run, record_fields, "简历版本", _RESUME,
                                              sorted({value for value in resume_ids.values() if value}))
            applications_request = executor.submit(copy_context().run, record_fields, "应聘记录",
                                                   [*_APPLICATION, *_APPLICATION_PARTICIPANTS, "岗位"],
                                                   sorted({value for value in application_ids.values() if value}))
            stages_request = (executor.submit(copy_context().run, stage_options)
                              if can_write and any(application_ids.values()) else None)
            # 岗位库规模小且岗位读取不依赖应聘结果，提前并行可省去列表最后一次串行等待。
            positions_request = (executor.submit(copy_context().run, standard_positions)
                                 if tables.get("岗位库") and any(application_ids.values()) else None)
            visible_resumes, applications = resumes_request.result(), applications_request.result()
            positions = positions_request.result() if positions_request else {}
            stages = stages_request.result() if stages_request and applications else []
        owned_ids = {box for box, info in mailboxes.items() if open_id in person_ids(info["owners"])}
        items = []
        for source_id, fields, box in sources:
            # 采集未完成的投递仍参与列表，附件和阶段操作必须有可读的关联简历。
            resume = visible_resumes.get(resume_ids[source_id])
            resume_fields = resume if resume is not None else {}
            # 姓名公式直接取关联候选人的姓名，沿用已可读简历，省去列表的候选人补查。
            name_formula = resume_fields.get("姓名")
            if name_formula is not None and (not isinstance(name_formula, dict)
                    or type(name_formula.get("type")) is not int or name_formula["type"] != 1
                    or not isinstance(name_formula.get("value"), list)
                    or any(not isinstance(part, dict) or part.get("type") != "text"
                           or not isinstance(part.get("text"), str) for part in name_formula["value"])):
                raise RecruitmentError("招聘表文本字段格式不符，请管理员核对字段定义。")
            name = _plain(name_formula["value"] if name_formula is not None else None)
            filename = _plain(resume_fields.get("原始文件名"))
            application_id = application_ids[source_id]
            application = applications.get(application_id)
            # 标准岗位来自应聘关联，渠道原始标题单独保留，便于核对归岗结果。
            position = positions.get(linked_id(application, "岗位", "岗位库"), {}) if application and positions else {}
            position_title = _plain(position.get("标准名称"))
            position_category = _plain(position.get("岗位类别"))
            original_title = _plain(fields.get("原始职位名"))
            if category and position_category != category:
                continue
            if term and not any(term in value.casefold() for value in
                                (name, filename, position_title, position_category, original_title)):
                continue
            files = []
            for attachment in _attachments(resume_fields):
                attachment_name = _attachment_name(attachment, resume_fields)
                files.append({"name": attachment_name,
                              "url": f"{runtime.base_url}?{urlencode({'table': tables['简历版本'], 'record': resume_ids[source_id]})}"})
            items.append({
                "source_id": source_id, "mailbox_id": box, "mailbox_email": mailboxes[box]["email"],
                "owners": mailboxes[box]["owners"],
                "received_at": _date(fields, "接收时间"),
                "filename": filename, "candidate_name": name,
                "position_title": position_title, "position_category": position_category,
                "original_position_title": original_title, "parse_status": resume_fields.get("解析状态") or "",
                "source_status": fields.get("处理状态") or "", "attachments": files,
                "can_update_stage": (can_write and box in owned_ids and resume is not None and application is not None
                                     and open_id in person_ids(application.get("可访问人员"))),
                "can_manage_actions": application is not None and can_manage(application, open_id, role),
                **({"application": {"id": application_id, **_stage(application)}} if application is not None else {}),
            })
        items.sort(key=lambda item: (item["received_at"] or 0, item["source_id"]), reverse=True)
        return {**result, **({"items": items, "total": total_sources} if page_sources else _page(items, page, limit)),
                "stage_options": stages}

    @router.get("/applications")
    def applications(response: Response, page: int = Query(default=1, ge=1), limit: int = Query(default=25, ge=1, le=100),
                     q: str = Query(default="", max_length=100), scope: Literal["mine", "all"] = "mine",
                     category: JobCategory = "",
                     open_id: str = Depends(principal)):
        response.headers["Cache-Control"] = "no-store"
        role = runtime._member(open_id)["招聘角色"]
        require_tables("岗位库")
        sources = application_sources(open_id)
        rows = record_fields("应聘记录", [*_APPLICATION, *_APPLICATION_LINKS, *_APPLICATION_PARTICIPANTS,
                                    "阶段更新时间", "最近跟进", "下次跟进时间"])
        if scope == "mine":
            owned = own_application_ids(rows, sources, open_id)
            rows = {record_id: fields for record_id, fields in rows.items() if record_id in owned}
        if not rows:
            return {"items": [], "total": 0, "stage_options": []}

        candidates = record_fields("候选人", ["姓名"])
        positions = standard_positions()
        # 仅从本人来源中挑出可供现有阶段入口核权的一条投递，多个投递仍只显示一条应聘。
        readable_resumes = record_fields("简历版本", ["关联候选人"]) if sources else {}
        term = q.strip().casefold()
        items = []
        ordered = sorted(rows.items(), key=lambda row: (_date(row[1], "阶段更新时间") or 0, row[0]), reverse=True)
        for record_id, fields in ordered:
            names = application_names(fields, candidates, positions)
            if category and names["position_category"] != category:
                continue
            if term and not any(term in name.casefold() for name in names.values()):
                continue
            source_id = min((source for source, resume in sources.get(record_id, []) if resume in readable_resumes),
                            default=None)
            items.append({
                "id": record_id, **names, "owners": _named_people(fields.get("招聘负责人")), **_stage(fields),
                "last_followup": _plain(fields.get("最近跟进")), "next_followup_at": _date(fields, "下次跟进时间"),
                "feishu_url": f"{runtime.base_url}?table={tables['应聘记录']}&record={record_id}",
                **({"source_id": source_id} if source_id else {}),
                "can_update_stage": (role in HR_ROLES and source_id is not None
                                     and open_id in person_ids(fields.get("可访问人员"))),
                "can_manage_actions": can_manage(fields, open_id, role),
            })
        return {**_page(items, page, limit), "stage_options": stage_options() if role in HR_ROLES else []}

    @router.get("/interviews")
    def interviews(response: Response, page: int = Query(default=1, ge=1), limit: int = Query(default=25, ge=1, le=100),
                   q: str = Query(default="", max_length=100), scope: Literal["mine", "all"] = "mine",
                   category: JobCategory = "",
                   open_id: str = Depends(principal)):
        response.headers["Cache-Control"] = "no-store"
        role = runtime._member(open_id)["招聘角色"]
        require_tables("岗位库", "面试记录")
        rows = record_fields("面试记录", _INTERVIEW)
        if not rows:
            return {"items": [], "total": 0}
        applications = record_fields("应聘记录", [*_APPLICATION, *_APPLICATION_LINKS, *_APPLICATION_PARTICIPANTS])
        owned = own_application_ids(applications, application_sources(open_id), open_id) if scope == "mine" else set()
        candidates = record_fields("候选人", ["姓名"])
        positions = standard_positions()
        term = q.strip().casefold()
        items = []
        ordered = sorted(rows.items(), key=lambda row: (_date(row[1], "开始时间") or 0, row[0]), reverse=True)
        for record_id, fields in ordered:
            application_id = linked_id(fields, "关联应聘", "应聘记录")
            # 本人的面试包含本人负责面试的安排，以及本人应聘进度下的其他轮次。
            if scope == "mine" and application_id not in owned and open_id not in person_ids(fields.get("面试官")):
                continue
            names = application_names(applications.get(application_id, {}), candidates, positions)
            if category and names["position_category"] != category:
                continue
            if term and not any(term in name.casefold() for name in names.values()):
                continue
            items.append({
                "id": record_id, "application_id": application_id, **names,
                "start_at": _date(fields, "开始时间"), "end_at": _date(fields, "结束时间"),
                "interviewers": _named_people(fields.get("面试官")), "method": fields.get("面试方式") or "",
                "location": _plain(fields.get("地点或会议链接")), "status": fields.get("状态") or "",
                "result": fields.get("结果") or "", "feedback": _plain(fields.get("评价")),
                "confirmation": fields.get("面试确认") or "未确认",
                "application_stage": _stage(applications.get(application_id, {}))["stage"],
                "can_manage_actions": can_manage(applications.get(application_id, {}), open_id, role),
                "feishu_url": f"{runtime.base_url}?table={tables['面试记录']}&record={record_id}",
            })
        return _page(items, page, limit)

    @router.get("/applications/{application_id}/hr-context")
    def hr_context(response: Response, application_id: str = Path(pattern=_RECORD_ID),
                   fresh: bool = False,
                   open_id: str = Depends(session_actor)):
        response.headers["Cache-Control"] = "no-store"
        fields = managed_application(application_id, open_id)
        # 当前应聘的人员权限与阶段实时读回，快照键绑定原记录，撤权或阶段变化立即失效。
        return read_snapshot(runtime, open_id, "hr-context", {"id": application_id, "application": fields},
                             lambda: load_hr_context(application_id, open_id, fields), fresh=fresh)

    def load_hr_context(application_id: str, open_id: str, fields: dict) -> dict:
        active = runtime.redis.get(f"{runtime.prefix}:web-interview-create:active:{application_id}")
        pending_schedule = None
        if active:
            saved = runtime.redis.get(json.loads(active)["key"])
            receipt = json.loads(saved) if saved else None
            if receipt and receipt.get("open_id") == open_id:
                pending_schedule = receipt["request"]
        # 核权已经完成，候选人详情、字段选项和面试官名单可在同一批次读取。
        with ThreadPoolExecutor(max_workers=5) as executor:
            context_request = executor.submit(copy_context().run, application_context, application_id, open_id, fields)
            stages_request = executor.submit(copy_context().run, stage_options)
            interviewers_request = executor.submit(copy_context().run, enabled_interviewers)
            methods_request = executor.submit(copy_context().run, runtime._schema, tables["面试记录"], {"面试方式": 3})
            camp_request = executor.submit(copy_context().run, training_camp.context, application_id, fields)
            context = context_request.result()
            stages, interviewers, methods = stages_request.result(), interviewers_request.result(), methods_request.result()
        context.pop("access")
        return {**context, "stage_options": stages, "confirmation_options": _CONFIRMATIONS,
                "training_camp": camp_request.result(),
                "pending_interview_schedule": pending_schedule,
                "interviewer_options": interviewers,
                "interview_method_options": [item["name"] for item in methods["面试方式"]["property"]["options"]],
                "notification_channels": [
                    {"channel": "feishu_group", "available": bool(notification_chat_id),
                     **({} if notification_chat_id else {"reason": "尚未配置招聘通知群"})},
                    {"channel": "email", "available": mailbox_settings is not None,
                     "reason": "展开候选人邮件后核对本人发件邮箱和飞书模板" if mailbox_settings is not None
                     else "候选人邮件发件配置尚未接通"},
                ]}

    @router.patch("/applications/{application_id}/training-camp", dependencies=[Depends(require_origin)])
    def change_training_camp(body: TrainingCampChange, application_id: str = Path(pattern=_RECORD_ID),
                             open_id: str = Depends(principal)):
        # 复用应聘锁和实时人员核权，避免网站内更换当前简历时写到旧候选人。
        lock = runtime.redis.lock(f"{runtime.prefix}:web-stage:lock:{application_id}", timeout=90, blocking_timeout=0)
        try:
            with lock:
                fields = managed_application(application_id, open_id)
                # 同一份简历的不同岗位应聘共用候选人锁，集训营设置不能并发覆盖。
                with runtime.redis.lock(f"{runtime.prefix}:training-camp:lock:{body.candidate_id}",
                                        timeout=90, blocking_timeout=0):
                    return training_camp.change(application_id, fields, body)
        except LockError:
            raise HTTPException(409, "该候选人正在跟进，请稍后刷新") from None

    @router.post("/applications/{application_id}/interviews", dependencies=[Depends(require_origin)])
    def schedule_interview(body: InterviewSchedule, application_id: str = Path(pattern=_RECORD_ID),
                           open_id: str = Depends(principal)):
        require_tables("面试记录")
        if body.end_at <= body.start_at:
            raise HTTPException(422, "面试结束时间须晚于开始时间")
        format_time(body.start_at)
        format_time(body.end_at)
        if len(set(body.interviewer_ids)) != len(body.interviewer_ids):
            raise HTTPException(422, "面试官不可重复选择")
        request = body.model_dump()
        key = f"{runtime.prefix}:web-interview-create:{application_id}:{body.request_id}"
        active_key = f"{runtime.prefix}:web-interview-create:active:{application_id}"
        stage_key = f"{key}:stage"
        pending_stage_key = f"{runtime.prefix}:web-stage:pending:{application_id}"
        lock = runtime.redis.lock(f"{runtime.prefix}:web-stage:lock:{application_id}", timeout=120, blocking_timeout=0)
        number = "web-interview:" + hashlib.sha256(f"{application_id}:{body.request_id}".encode()).hexdigest()[:32]

        def save(receipt_key: str, value: dict) -> None:
            if not lock.reacquire() or not runtime.redis.set(receipt_key, json.dumps(value, ensure_ascii=False)):
                raise HTTPException(409, "面试安排执行凭证未保存，请保留本次请求稍后核对")

        def read_interview(number: str) -> tuple[str, dict] | None:
            rows = client.search_records(tables["面试记录"], {
                "conjunction": "and", "conditions": [_condition("面试编号", "is", [number])],
            }, field_names=["面试编号"])
            matches = [row for row in rows if _plain(row["fields"].get("面试编号")) == number]
            if len(matches) > 1:
                raise HTTPException(409, "本次面试编号存在重复记录，请在飞书核对")
            return (matches[0]["record_id"], load("面试记录", matches[0]["record_id"])) if matches else None

        def reject_before_create(status: int, detail: str) -> JSONResponse:
            # 同锁确认无执行凭证和稳定编号记录后，网页才可释放表单并另起请求；结果未知继续保留原编号。
            error = {"detail": detail}
            if receipt is None and read_interview(number) is None:
                if not lock.reacquire():
                    raise HTTPException(409, "面试安排核对锁已失效，请保留本次请求稍后重试")
                error["schedule_request_state"] = "not_started"
            return JSONResponse(error, status_code=status)

        try:
            with lock:
                application = managed_application(application_id, open_id)
                raw = runtime.redis.get(key)
                receipt = json.loads(raw) if raw else None
                if receipt is not None and (receipt.get("request") != request or receipt.get("open_id") != open_id):
                    raise HTTPException(409, "本次安排请求已绑定其他内容或操作人，请核对原安排")
                if receipt is None and (application.get("阶段") not in _SCHEDULABLE_STAGES
                                        or application.get("流程状态") == "已结束"):
                    return reject_before_create(409, "当前应聘阶段或流程已结束，不能安排面试，请刷新后核对")
                active = runtime.redis.get(active_key)
                if active and json.loads(active).get("key") != key:
                    return reject_before_create(409, "该应聘有尚未完成的面试安排，请先核对原请求")
                if receipt and receipt.get("interview_id"):
                    record_id = receipt["interview_id"]
                    fields = load("面试记录", record_id)
                else:
                    definitions = runtime._schema(tables["面试记录"], {
                        "面试编号": 1, "关联应聘": 18, "轮次": 1, "开始时间": 5, "结束时间": 5,
                        "时区": 1, "面试方式": 3, "地点或会议链接": 1, "面试官": 11,
                        "状态": 3, "结果": 3, "日程状态": 3, "面试确认": 3,
                    })
                    if definitions["关联应聘"]["property"].get("table_id") != tables["应聘记录"]:
                        raise HTTPException(503, "飞书面试关联应聘目标不符，请管理员核对")
                    required_options = {"面试方式": body.method, "状态": "已安排", "结果": "待反馈",
                                        "日程状态": "未创建", "面试确认": "未确认"}
                    if any(value not in {item["name"] for item in definitions[name]["property"]["options"]}
                           for name, value in required_options.items()):
                        return reject_before_create(422, "面试方式或初始化状态不在飞书当前选项中")
                    if receipt is None and _stage(application)["stage"] != body.expected_stage:
                        return reject_before_create(409, "应聘阶段已变化，请刷新后安排")
                    if "待面试" not in stage_options():
                        raise HTTPException(503, "飞书应聘阶段缺少待面试选项")
                    expected = {"面试编号": number, "关联应聘": [application_id], "轮次": body.round_name,
                                "开始时间": body.start_at, "结束时间": body.end_at, "时区": "Asia/Shanghai",
                                "面试方式": body.method, "地点或会议链接": body.location,
                                "面试官": [{"id": member_id} for member_id in body.interviewer_ids],
                                "状态": "已安排", "结果": "待反馈", "日程状态": "未创建", "面试确认": "未确认"}
                    found = read_interview(number)
                    if found is None:
                        if receipt and receipt.get("status") == "sending":
                            raise HTTPException(409, "面试创建结果尚未核实，请保留本次请求稍后重试或在飞书核对")
                        if (application.get("阶段") not in _SCHEDULABLE_STAGES
                                or application.get("流程状态") == "已结束"):
                            return reject_before_create(409, "当前应聘阶段或流程已结束，不能安排面试，请刷新后核对")
                        valid_ids = {person["id"] for person in enabled_interviewers()}
                        if not set(body.interviewer_ids) <= valid_ids:
                            return reject_before_create(422, "面试官须从本企业已启用的招聘成员中选择")
                        if _stage(application)["stage"] != body.expected_stage:
                            return reject_before_create(409, "应聘阶段已变化，请刷新后安排")
                        if runtime.redis.get(pending_stage_key):
                            return reject_before_create(409, "该应聘存在尚未核实的阶段修改，请先核对")
                        receipt = {"request": request, "open_id": open_id, "status": "sending"}
                        save(active_key, {"key": key})
                        save(key, receipt)
                        try:
                            client.create_record(tables["面试记录"], expected)
                        except FeishuError as exc:
                            if not exc.outcome_unknown:
                                save(key, {**receipt, "status": "failed"})
                                runtime.redis.delete(active_key)
                                raise
                        found = read_interview(number)
                        if found is None:
                            raise HTTPException(409, "面试创建结果尚未核实，请保留本次请求稍后核对")
                    record_id, fields = found
                    if (any(fields.get(name) != value for name, value in expected.items()
                            if name not in {"关联应聘", "面试官", "面试编号", "轮次", "时区", "地点或会议链接"})
                            or any(_plain(fields.get(name)) != expected[name] for name in
                                   ("面试编号", "轮次", "时区", "地点或会议链接"))
                            or linked_id(fields, "关联应聘", "应聘记录") != application_id
                            or person_ids(fields.get("面试官")) != set(body.interviewer_ids)):
                        raise HTTPException(409, "创建后的面试内容尚未读回确认，请在飞书核对原记录")
                    receipt = {"request": request, "open_id": open_id, "status": "created", "interview_id": record_id}
                    save(key, receipt)
                if linked_id(fields, "关联应聘", "应聘记录") != application_id:
                    raise HTTPException(409, "原面试关联已变化，请在飞书核对")

                # 创建和应聘阶段分别留痕，阶段失败后仅恢复原面试的阶段写回。
                raw_stage = runtime.redis.get(stage_key)
                stage_receipt = json.loads(raw_stage) if raw_stage else None
                application = managed_application(application_id, open_id)
                if stage_receipt is None or stage_receipt.get("status") != "done":
                    # 新轮排期与旧请求恢复均不能把终态或已取消面试重新推进为待面试。
                    if fields.get("状态") != "已安排":
                        raise HTTPException(409, "面试已创建，但当前已取消或已完成，请在飞书核对，应聘阶段未自动推进")
                    if (application.get("阶段") not in _SCHEDULABLE_STAGES
                            or application.get("流程状态") == "已结束"):
                        raise HTTPException(409, "面试已创建，但应聘已进入其他阶段或流程已结束，请在飞书核对，应聘阶段未自动推进")
                    updates = stage_receipt["updates"] if stage_receipt else {
                        "阶段": "待面试", "阶段更新时间": int(time.time() * 1000),
                    }
                    observed = all(application.get(name) == value for name, value in updates.items())
                    if not observed and stage_receipt and stage_receipt.get("status") == "sending":
                        raise HTTPException(409, "面试已创建，应聘阶段写回尚未核实，请保留本次请求稍后核对")
                    if not observed and _stage(application)["stage"] != "待面试":
                        if _stage(application)["stage"] != body.expected_stage:
                            raise HTTPException(409, "面试已创建，应聘阶段已变化，请在飞书核对")
                        pending = runtime.redis.get(pending_stage_key)
                        if pending:
                            raise HTTPException(409, "面试已创建，应聘另有未核实的阶段修改")
                        save(stage_key, {"status": "sending", "updates": updates})
                        save(pending_stage_key, updates)
                        try:
                            client.update_record(tables["应聘记录"], application_id, updates)
                        except FeishuError as exc:
                            if not exc.outcome_unknown:
                                save(stage_key, {"status": "failed", "updates": updates})
                                runtime.redis.delete(pending_stage_key)
                                raise
                        application = managed_application(application_id, open_id)
                        if not all(application.get(name) == value for name, value in updates.items()):
                            raise HTTPException(409, "面试已创建，应聘阶段写回尚未核实，请稍后核对本次请求")
                    save(stage_key, {"status": "done", "updates": updates})
                    runtime.redis.delete(pending_stage_key)
                runtime.redis.delete(active_key)
                training_camp.sync_stage(application)
                return {"interview": interview_item(record_id, fields), **_stage(application)}
        except LockError:
            raise HTTPException(409, "该应聘正在安排或更新，请稍后重试本次请求") from None

    @router.post("/applications/{application_id}/notifications/preview", dependencies=[Depends(require_origin)])
    def preview_notification(body: NotificationPreview, application_id: str = Path(pattern=_RECORD_ID),
                             open_id: str = Depends(principal)):
        return notifications.preview(open_id, application_id, body)

    @router.post("/applications/{application_id}/notifications/send", dependencies=[Depends(require_origin)])
    def send_notification(body: NotificationSend, application_id: str = Path(pattern=_RECORD_ID),
                          open_id: str = Depends(principal)):
        return notifications.send(open_id, application_id, body.confirmation_id)

    @router.get("/applications/{application_id}/candidate-email-options")
    def candidate_email_options(response: Response, application_id: str = Path(pattern=_RECORD_ID),
                                open_id: str = Depends(principal)):
        response.headers["Cache-Control"] = "no-store"
        return candidate_emails.options(open_id, application_id)

    @router.post("/applications/{application_id}/candidate-emails/preview", dependencies=[Depends(require_origin)])
    def preview_candidate_email(body: CandidateEmailPreview, application_id: str = Path(pattern=_RECORD_ID),
                                open_id: str = Depends(principal)):
        return candidate_emails.preview(open_id, application_id, body)

    @router.post("/applications/{application_id}/candidate-emails/send", dependencies=[Depends(require_origin)])
    def send_candidate_email(body: CandidateEmailSend, application_id: str = Path(pattern=_RECORD_ID),
                             open_id: str = Depends(principal)):
        return candidate_emails.send(open_id, application_id, body.confirmation_id)

    @router.get("/resumes/{source_id}/attachments/{index}")
    def attachment(source_id: str = Path(pattern=_RECORD_ID), index: int = Path(ge=0),
                   scope: Literal["mine", "all"] = "mine",
                   open_id: str = Depends(principal)):
        runtime._member(open_id)
        _, resume_id, resume = authorized_source(source_id, open_id, all_resumes=scope == "all")
        attachments = _attachments(resume)
        if index >= len(attachments):
            raise HTTPException(404, "飞书上没有这份简历附件")
        _attachment_name(attachments[index], resume)
        # 兼容旧页面中的下载地址，核权后直接交给飞书打开附件所在记录。
        target = f"{runtime.base_url}?{urlencode({'table': tables['简历版本'], 'record': resume_id})}"
        return RedirectResponse(target, status_code=303, headers={
            "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        })

    @router.patch("/resumes/{source_id}/stage", dependencies=[Depends(require_origin)])
    def update_stage(body: StageChange, source_id: str = Path(pattern=_RECORD_ID), open_id: str = Depends(principal)):
        if runtime._member(open_id)["招聘角色"] not in HR_ROLES:
            raise HTTPException(403, "该招聘角色不能更新应聘阶段")
        source, _, _ = authorized_source(source_id, open_id)
        application_id = linked_id(source, "关联应聘", "应聘记录")
        # 提交时核对弹窗所选应聘，避免改关联后写到恰好处于同一阶段的其他记录。
        if body.expected_application_id is not None and application_id != body.expected_application_id:
            raise HTTPException(409, "投递关联的应聘记录已变化，请刷新后操作")
        if not application_id:
            raise HTTPException(404, "该投递未关联唯一应聘记录")
        return change_stage(application_id, body, open_id, source_id=source_id)

    @router.patch("/applications/{application_id}/stage", dependencies=[Depends(require_origin)])
    def update_application_stage(body: StageChange, application_id: str = Path(pattern=_RECORD_ID),
                                 open_id: str = Depends(principal)):
        if body.expected_application_id is not None and body.expected_application_id != application_id:
            raise HTTPException(409, "所选应聘记录已变化，请刷新后操作")
        return change_stage(application_id, body, open_id)

    def change_stage(application_id: str, body: StageChange, open_id: str, *, source_id: str | None = None) -> dict:
        # 同一个应聘可以对应多份投递，按应聘 ID 串行；飞书直接编辑仍以写前读到的阶段为准。
        pending_key = f"{runtime.prefix}:web-stage:pending:{application_id}"
        lock = runtime.redis.lock(f"{runtime.prefix}:web-stage:lock:{application_id}", timeout=90, blocking_timeout=0)
        try:
            with lock:
                if source_id is not None:
                    fresh_source, _, _ = authorized_source(source_id, open_id)
                    if linked_id(fresh_source, "关联应聘", "应聘记录") != application_id:
                        raise HTTPException(409, "投递关联的应聘记录已变化，请刷新后操作")
                    fields = load("应聘记录", application_id)
                    if open_id not in person_ids(fields.get("可访问人员")):
                        raise HTTPException(404, "该应聘记录不可见")
                else:
                    fields = managed_application(application_id, open_id)
                previous = runtime.redis.get(pending_key)
                if previous:
                    if not all(fields.get(key) == value for key, value in json.loads(previous).items()):
                        raise HTTPException(409, "上次阶段更新尚未核实，请在飞书核对原记录")
                    runtime.redis.delete(pending_key)
                if _stage(fields)["stage"] == body.stage:
                    training_camp.sync_stage(fields)
                    return _stage(fields)
                if _stage(fields)["stage"] != body.expected_stage:
                    raise HTTPException(409, "应聘阶段已变化，请刷新后选择")
                if body.stage not in stage_options():
                    raise HTTPException(422, "该阶段不在飞书当前的阶段选项中")

                # 招聘阶段和流程状态是独立字段，本次只更新阶段及时间。结果未知时先查回，不能盲目重写。
                updates = {"阶段": body.stage, "阶段更新时间": int(time.time() * 1000)}
                if not lock.reacquire() or not runtime.redis.set(
                    pending_key, json.dumps(updates, ensure_ascii=False), nx=True,
                ):
                    raise HTTPException(409, "该应聘阶段正在更新，请刷新后查看")
                try:
                    client.update_record(tables["应聘记录"], application_id, updates)
                except FeishuError as exc:
                    if not exc.outcome_unknown:
                        runtime.redis.delete(pending_key)
                        raise
                observed = load("应聘记录", application_id)
                if not all(observed.get(name) == value for name, value in updates.items()):
                    raise HTTPException(409, "本次阶段更新尚未核实，请在飞书核对原记录")
                runtime.redis.delete(pending_key)
                if source_id is not None and open_id not in person_ids(observed.get("可访问人员")):
                    raise HTTPException(404, "该应聘记录已不可见")
                if source_id is None:
                    managed_application(application_id, open_id)
                training_camp.sync_stage(observed)
                return _stage(observed)
        except LockError:
            raise HTTPException(409, "该应聘阶段正在更新，请刷新后查看") from None

    @router.patch("/interviews/{interview_id}/confirmation", dependencies=[Depends(require_origin)])
    def confirm_interview(body: InterviewConfirmation, interview_id: str = Path(pattern=_RECORD_ID),
                          open_id: str = Depends(principal)):
        require_tables("面试记录")
        # 与阶段入口共用应聘锁，确认来访和改阶段不会在网站内交错覆盖判断依据。
        lock = runtime.redis.lock(f"{runtime.prefix}:web-stage:lock:{body.application_id}", timeout=90, blocking_timeout=0)
        pending_key = f"{runtime.prefix}:web-interview-confirmation:pending:{interview_id}"
        try:
            with lock:
                application = managed_application(body.application_id, open_id)
                if _stage(application)["stage"] != body.expected_stage:
                    raise HTTPException(409, "应聘阶段已变化，请刷新后操作")
                fields = load("面试记录", interview_id)
                if linked_id(fields, "关联应聘", "应聘记录") != body.application_id:
                    raise HTTPException(409, "面试关联的应聘记录已变化，请刷新后操作")
                current = fields.get("面试确认") or "未确认"
                pending = runtime.redis.get(pending_key)
                if pending:
                    if fields.get("面试确认") != json.loads(pending)["面试确认"]:
                        raise HTTPException(409, "上次面试确认尚未核实，请在飞书核对原记录")
                    runtime.redis.delete(pending_key)
                if current == body.confirmation:
                    return {"confirmation": current}
                # 已结束的应聘或非待进行面试不再接受参加答复，避免历史轮次被误改。
                if (fields.get("状态") != "已安排" or application.get("流程状态") == "已结束"
                        or application.get("阶段") not in _SCHEDULABLE_STAGES):
                    raise HTTPException(409, "该面试已不处于待进行状态，请核对当前应聘与面试安排")
                if current != body.expected_confirmation:
                    raise HTTPException(409, "面试确认已变化，请刷新后操作")
                definition = runtime._schema(tables["面试记录"], {"面试确认": 3})
                options = {item["name"] for item in definition["面试确认"]["property"]["options"]}
                if not set(_CONFIRMATIONS).issubset(options):
                    raise HTTPException(503, "飞书面试确认选项尚未配置完整")
                # 来访确认独立写入，不改变面试状态、面试结果及应聘阶段。
                updates = {"面试确认": body.confirmation}
                if not lock.reacquire() or not runtime.redis.set(
                    pending_key, json.dumps(updates, ensure_ascii=False), nx=True,
                ):
                    raise HTTPException(409, "面试确认正在更新，请刷新后查看")
                try:
                    client.update_record(tables["面试记录"], interview_id, updates)
                except FeishuError as exc:
                    if not exc.outcome_unknown:
                        runtime.redis.delete(pending_key)
                        raise
                observed = load("面试记录", interview_id)
                if (observed.get("面试确认") != body.confirmation
                        or linked_id(observed, "关联应聘", "应聘记录") != body.application_id):
                    raise HTTPException(409, "本次面试确认尚未核实，请在飞书核对原记录")
                runtime.redis.delete(pending_key)
                managed_application(body.application_id, open_id)
                return {"confirmation": body.confirmation}
        except LockError:
            raise HTTPException(409, "面试确认正在更新，请刷新后查看") from None

    @router.post("/mailboxes/{mailbox_id}/pull", dependencies=[Depends(require_origin)])
    def pull_mailbox(mailbox_id: str = Path(pattern=_RECORD_ID), open_id: str = Depends(principal)):
        fields = load("邮箱连接", mailbox_id)
        if not _owned_mailbox(fields, open_id):
            raise HTTPException(404, "该邮箱不在本人范围内")
        if not can_pull(mailbox_id, fields, open_id):
            raise HTTPException(503, "该邮箱的采集服务当前不可用")
        return pull(mailbox_id, open_id)

    @router.get("/mailbox-jobs/{job_id}")
    def mailbox_job(job_id: str, open_id: str = Depends(principal)):
        result = job(job_id, open_id)
        if not _owned_mailbox(load("邮箱连接", result["connection_id"]), open_id):
            raise HTTPException(404, "该采集任务不在本人范围内")
        return result

    return router
