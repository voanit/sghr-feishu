"""候选人管理中的集训营设置，按原简历记录标识与网站应聘精确对应。"""
from __future__ import annotations

import json
from urllib.parse import urlencode

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from redis.exceptions import LockError

from app.integrations.feishu import FeishuError
from app.integrations.feishu.client import bitable_links
from app.services.feishu_recruitment import RecruitmentError, _condition, _plain

_ATTENDANCE = ("待确认", "参加", "不参加")
_CAMP_FIELDS = ["原简历记录ID", "原应聘记录ID", "是否参加集训营", "参加时间", "不参加原因"]


class TrainingCampChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    candidate_id: str = Field(pattern=r"^rec[A-Za-z0-9_-]{1,100}$")
    attendance: str = Field(max_length=20)
    expected_attendance: str = Field(max_length=20)
    starts_at: StrictInt | None = Field(default=None, gt=0)
    expected_starts_at: StrictInt | None = Field(default=None, gt=0)
    decline_reason: str = Field(default="", max_length=1000)
    expected_decline_reason: str = Field(default="", max_length=1000)


class TrainingCamp:
    def __init__(self, runtime, *, tables):
        self.runtime = runtime
        self.client = runtime.client
        self.tables = tables
        self.table = tables.get("候选人管理")

    def _schema(self) -> dict:
        return self.runtime._schema(self.table, {
            "原简历记录ID": 1, "原应聘记录ID": 1, "是否参加集训营": 3,
            "参加时间": 5, "不参加原因": 1,
        })

    def _find(self, resume_id: str) -> dict | None:
        rows = self.client.search_records(self.table, {
            "conjunction": "and", "conditions": [_condition("原简历记录ID", "is", [resume_id])],
        }, field_names=_CAMP_FIELDS)
        matches = [row for row in rows if _plain(row["fields"].get("原简历记录ID")) == resume_id]
        if len(matches) > 1:
            raise HTTPException(409, "该简历对应多条候选人管理记录，请在飞书核对原简历记录ID")
        return matches[0] if matches else None

    def _resume_id(self, application: dict) -> str | None:
        try:
            ids = bitable_links(application.get("当前简历"), target_table_id=self.tables["简历版本"])
        except ValueError:
            raise HTTPException(409, "应聘的当前简历关联格式无效，请在飞书核对") from None
        return ids[0] if len(ids) == 1 else None

    def _context(self, row: dict) -> dict:
        fields = row["fields"]
        return {
            "available": True, "candidate_id": row["record_id"],
            "attendance": fields.get("是否参加集训营") or "待确认",
            "starts_at": fields.get("参加时间"), "decline_reason": _plain(fields.get("不参加原因")),
            "options": list(_ATTENDANCE),
            "record_url": f"{self.runtime.base_url}?{urlencode({'table': self.table, 'record': row['record_id']})}",
        }

    def context(self, application_id: str, application: dict) -> dict:
        if not self.table:
            return {"available": False, "reason": "候选人管理尚未接通"}
        resume_id = self._resume_id(application)
        if not resume_id:
            return {"available": False, "reason": "该应聘尚未关联唯一简历"}
        row = self._find(resume_id)
        if row is None:
            return {"available": False, "reason": "该简历尚未同步到候选人管理，请稍后刷新"}
        # 同一份简历可以投递多个岗位，已核权应聘的当前简历才是定位依据。
        # 原应聘记录ID保留首次建档来源，不能限制后续投递的集训营跟进。
        return self._context(row)

    def change(self, application_id: str, application: dict, body: TrainingCampChange) -> dict:
        if not self.table:
            raise HTTPException(503, "候选人管理尚未接通")
        if body.attendance not in _ATTENDANCE or body.expected_attendance not in _ATTENDANCE:
            raise HTTPException(422, "集训营参加状态须为待确认、参加或不参加")
        current = self.context(application_id, application)
        if not current["available"]:
            raise HTTPException(409, current["reason"])
        if current["candidate_id"] != body.candidate_id:
            raise HTTPException(409, "应聘关联的简历已变化，请刷新后设置集训营")
        definitions = self._schema()
        options = {item["name"] for item in definitions["是否参加集训营"]["property"]["options"]}
        if body.attendance not in options:
            raise HTTPException(503, "飞书集训营参加选项尚未配置完整")
        updates = {
            "是否参加集训营": body.attendance,
            "参加时间": body.starts_at if body.attendance == "参加" else None,
            "不参加原因": body.decline_reason if body.attendance == "不参加" else "",
        }
        expected = (body.expected_attendance, body.expected_starts_at, body.expected_decline_reason)
        desired = (updates["是否参加集训营"], updates["参加时间"], updates["不参加原因"])
        pending_key = f"{self.runtime.prefix}:training-camp:pending:{body.candidate_id}"
        pending = self.runtime.redis.get(pending_key)
        if pending:
            previous = json.loads(pending)
            if (current["attendance"], current["starts_at"], current["decline_reason"]) != tuple(previous):
                raise HTTPException(409, "上次集训营设置尚未核实，请先在飞书核对候选人记录")
            self.runtime.redis.delete(pending_key)
        observed = (current["attendance"], current["starts_at"], current["decline_reason"])
        if observed == desired:
            return current
        if observed != expected:
            raise HTTPException(409, "集训营设置已被修改，请刷新后核对")
        # 与面试阶段无关，只改当前简历对应候选人的三个集训营字段。
        if not self.runtime.redis.set(pending_key, json.dumps(desired, ensure_ascii=False), nx=True):
            raise HTTPException(409, "该候选人的集训营设置正在更新")
        try:
            self.client.update_record(self.table, body.candidate_id, updates)
        except FeishuError as exc:
            if not exc.outcome_unknown:
                self.runtime.redis.delete(pending_key)
                raise
        result = self.context(application_id, application)
        if not result["available"] or (result["attendance"], result["starts_at"], result["decline_reason"]) != desired:
            raise HTTPException(409, "本次集训营设置尚未核实，请在飞书核对后刷新")
        self.runtime.redis.delete(pending_key)
        return result

    def sync_stage(self, application: dict) -> None:
        """网站跟进后的招聘状态同步到当前简历，保持候选人名单展示一致。"""
        if not self.table:
            return
        resume_id = self._resume_id(application)
        row = self._find(resume_id) if resume_id else None
        if row is None:
            return
        stage = application.get("阶段") or "待联系"
        status = "已沟通" if stage == "已联系" else stage
        current = self.client.get_record(self.table, row["record_id"])["fields"]
        if current.get("招聘状态") == status:
            return
        try:
            self.client.update_record(self.table, row["record_id"], {"招聘状态": status})
        except FeishuError as exc:
            if not exc.outcome_unknown:
                raise
        observed = self.client.get_record(self.table, row["record_id"])["fields"]
        if observed.get("招聘状态") != status:
            raise HTTPException(409, "应聘阶段已保存，候选人名单状态尚未核实，请重试核对")

    def sync_source(self, source_id: str) -> dict | None:
        """已有原件的来源补入候选人表，复用同一 Base 的 file_token，附件字节无需中转。"""
        if not self.table:
            return None
        source = self.client.get_record(self.tables["投递来源"], source_id)["fields"]
        resume_ids = bitable_links(source.get("关联简历"), target_table_id=self.tables["简历版本"])
        if len(resume_ids) != 1:
            return None
        resume_id = resume_ids[0]
        pending_key = f"{self.runtime.prefix}:candidate-roster:create:{resume_id}"
        lock = self.runtime.redis.lock(f"{self.runtime.prefix}:candidate-roster:{resume_id}", timeout=120, blocking_timeout=2)
        try:
            with lock:
                existing = self._find(resume_id)
                if existing:
                    self.runtime.redis.delete(pending_key)
                    return existing
                self._schema()
                resume = self.client.get_record(self.tables["简历版本"], resume_id)["fields"]
                files = resume.get("简历附件") or []
                if not files:
                    return None
                applications = bitable_links(source.get("关联应聘"), target_table_id=self.tables["应聘记录"])
                application_id = applications[0] if len(applications) == 1 else None
                application = (self.client.get_record(self.tables["应聘记录"], application_id)["fields"]
                               if application_id else {})
                candidate_ids = bitable_links(resume.get("关联候选人"), target_table_id=self.tables["候选人"])
                candidate = (self.client.get_record(self.tables["候选人"], candidate_ids[0])["fields"]
                             if len(candidate_ids) == 1 else {})
                mailbox_ids = bitable_links(source.get("邮箱连接"), target_table_id=self.tables["邮箱连接"])
                mailbox = (self.client.get_record(self.tables["邮箱连接"], mailbox_ids[0])["fields"]
                           if len(mailbox_ids) == 1 else {})
                job_ids = bitable_links(application.get("岗位"), target_table_id=self.tables["岗位库"])
                position = (self.client.get_record(self.tables["岗位库"], job_ids[0])["fields"]
                            if len(job_ids) == 1 else {})
                fields = {
                    "姓名": _plain(candidate.get("姓名")), "邮箱": _plain(candidate.get("邮箱")),
                    "手机号": _plain(candidate.get("手机号")), "原始文件名": _plain(resume.get("原始文件名")),
                    "原简历记录ID": resume_id, "原应聘记录ID": application_id or "",
                    "简历附件": [{"file_token": file["file_token"]} for file in files],
                    "来源渠道": _plain(source.get("渠道")), "原始职位名": _plain(source.get("原始职位名")),
                    "收件邮箱": _plain(mailbox.get("邮箱地址")),
                    "来源人": [{"id": person["id"]} for person in mailbox.get("飞书所有人") or []],
                    "接收时间": source.get("接收时间"), "招聘岗位": _plain(position.get("标准名称")),
                    "招聘负责人": [{"id": person["id"]} for person in application.get("招聘负责人") or []],
                    "协作人": [{"id": person["id"]} for person in application.get("协作人") or []],
                    "可访问人员": [{"id": person["id"]} for person in resume.get("可访问人员") or []],
                    "是否参加集训营": "待确认",
                    "招聘状态": "已沟通" if application.get("阶段") == "已联系" else application.get("阶段") or "待联系",
                }
                category = _plain(position.get("岗位类别"))
                if category:
                    fields["招聘方向"] = category
                if self.runtime.redis.get(pending_key):
                    raise RecruitmentError("候选人建档结果尚未核实，请核对原简历记录ID后继续")
                if not self.runtime.redis.set(pending_key, "pending", nx=True):
                    raise RecruitmentError("候选人正在同步，请稍后重试")
                try:
                    result = self.client.create_record(self.table, fields)
                except FeishuError as exc:
                    if not exc.outcome_unknown:
                        self.runtime.redis.delete(pending_key)
                        raise
                    result = self._find(resume_id)
                    if result is None:
                        raise RecruitmentError("候选人建档结果尚未核实，请稍后刷新") from None
                self.runtime.redis.delete(pending_key)
                return result
        except LockError:
            raise RecruitmentError("候选人正在同步，请稍后重试") from None
