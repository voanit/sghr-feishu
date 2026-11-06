"""企业微信内部招聘协作基础 API。

范围：
- 管理员维护租户级自建应用配置与内部面试群；
- 每个系统用户维护自己的企微成员账号绑定；
- 按岗位校验需求人是否已绑定企微成员；
- 查询不含敏感凭据的企微发送记录。

企业微信侧只包含内部面试官/需求人。候选人不作为企微联系人、群成员或日程
参与人，后续动作只携带候选人摘要和其关联简历。
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.domain.models import (
    Candidate,
    Job,
    JobOwner,
    JobOwnerLink,
    Resume,
    User,
    WeComIntegrationConfig,
    WeComInternalGroup,
    WeComSendRecord,
)
from app.infra.crypto import decrypt, encrypt
from app.infra.db import get_db
from app.infra.storage import ObjectNotFoundError, build_object_store
from app.integrations.wecom import (
    WeComAPIConfig,
    WeComError,
    send_webhook_file,
    send_webhook_markdown,
    test_api_connection,
    upload_webhook_file,
)
from app.services.audit import write_audit, write_audit_failure
from app.services.permissions import (
    PERM_MANAGE_SETTINGS,
    PERM_WRITE_RESUMES,
    ensure_can_see,
    get_org_scope,
    require_permission,
)

router = APIRouter(prefix="/wecom", tags=["wecom"])
logger = logging.getLogger(__name__)
_RESUME_SHARE_ACTION = "resume_share"
_MAX_WEBHOOK_FILE_BYTES = 20 * 1024 * 1024
_WECOM_USERID_RE = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _manage_settings(current: User = Depends(require_permission(PERM_MANAGE_SETTINGS))) -> User:
    return current


def _valid_webhook_url(value: str) -> str:
    """只允许企业微信官方群机器人地址，避免管理员测试接口成为 SSRF 入口。"""
    parsed = urlparse(value.strip())
    query = parse_qs(parsed.query)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "qyapi.weixin.qq.com"
        or parsed.path != "/cgi-bin/webhook/send"
        or not query.get("key")
    ):
        raise ValueError("必须填写企业微信官方群机器人 Webhook 地址")
    return value.strip()


class WeComConfigIn(BaseModel):
    corp_id: str = Field(..., min_length=1, max_length=128)
    agent_id: str = Field(..., min_length=1, max_length=64)
    secret: str | None = Field(None, max_length=512, description="更新时留空表示不变")
    is_enabled: bool = True

    @field_validator("corp_id", "agent_id")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value


class WeComConfigOut(BaseModel):
    id: str
    corp_id: str
    agent_id: str
    secret_set: bool
    is_enabled: bool
    last_tested_at: datetime | None
    last_status: str | None
    last_error: str | None


class TestResult(BaseModel):
    ok: bool
    message: str


class MyBindingIn(BaseModel):
    wecom_userid: str | None = Field(None, max_length=128)

    @field_validator("wecom_userid")
    @classmethod
    def _normalize_userid(cls, value: str | None) -> str | None:
        value = value.strip() if value else None
        return value or None


class MyBindingOut(BaseModel):
    user_id: str
    email: str
    wecom_userid: str | None
    is_bound: bool


class GroupCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    provider: str = Field("webhook", pattern="^(webhook|api_bot)$")
    webhook_url: str | None = Field(None, max_length=1024)
    description: str | None = Field(None, max_length=2000)
    is_enabled: bool = True

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("群名称不能为空")
        return value

    @field_validator("webhook_url")
    @classmethod
    def _check_webhook(cls, value: str | None) -> str | None:
        return _valid_webhook_url(value) if value else None

    @model_validator(mode="after")
    def _require_webhook(self) -> GroupCreateIn:
        if self.provider == "webhook" and not self.webhook_url:
            raise ValueError("Webhook 群必须填写群机器人地址")
        if self.provider == "api_bot":
            raise ValueError("API 机器人群将在自动发现功能中接入，当前请使用 Webhook")
        return self


class GroupUpdateIn(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=128)
    webhook_url: str | None = Field(None, max_length=1024, description="留空表示不变")
    description: str | None = Field(None, max_length=2000)
    is_enabled: bool | None = None

    @field_validator("name")
    @classmethod
    def _normalize_name(cls, value: str | None) -> str | None:
        value = value.strip() if value else None
        if not value:
            raise ValueError("群名称不能为空")
        return value

    @field_validator("webhook_url")
    @classmethod
    def _check_webhook(cls, value: str | None) -> str | None:
        return _valid_webhook_url(value) if value else None


class GroupOut(BaseModel):
    id: str
    name: str
    provider: str
    webhook_set: bool
    description: str | None
    is_enabled: bool
    last_tested_at: datetime | None
    last_status: str | None
    last_error: str | None
    created_at: datetime


class OwnerReadinessOut(BaseModel):
    id: str
    name: str
    is_wecom_bound: bool


class JobReadinessOut(BaseModel):
    job_id: str
    job_title: str
    current_user_bound: bool
    owners: list[OwnerReadinessOut]
    missing_owner_names: list[str]
    ready_for_calendar: bool


class SendRecordOut(BaseModel):
    id: str
    action: str
    status: str
    candidate_id: str | None
    resume_id: str | None
    job_id: str | None
    group_id: str | None
    payload_summary: dict | None
    error: str | None
    created_at: datetime


class ResumeShareIn(BaseModel):
    candidate_id: str = Field(..., min_length=1, max_length=36)
    resume_id: str = Field(..., min_length=1, max_length=36)
    group_id: str = Field(..., min_length=1, max_length=36)
    # 群发本身不依赖岗位需求人；只有需要定向提醒时才传 owner_ids。
    owner_ids: list[str] = Field(default_factory=list, max_length=100)
    note: str | None = Field(None, max_length=1000)
    idempotency_key: str = Field(..., min_length=8, max_length=128)

    @field_validator("owner_ids")
    @classmethod
    def _unique_owner_ids(cls, value: list[str]) -> list[str]:
        ids = [item.strip() for item in value if item.strip()]
        if len(ids) != len(set(ids)):
            raise ValueError("岗位需求人不能重复")
        return ids

    @field_validator("note")
    @classmethod
    def _strip_note(cls, value: str | None) -> str | None:
        note = (value or "").strip()
        return note or None

    @field_validator("idempotency_key")
    @classmethod
    def _strip_idempotency_key(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 8:
            raise ValueError("幂等键长度不能少于 8 个字符")
        return value


class ResumeShareStepOut(BaseModel):
    name: str
    status: str
    error: str | None = None


class ResumeShareOut(BaseModel):
    record_id: str
    status: str
    duplicate: bool
    message: str
    steps: list[ResumeShareStepOut]


def _config_out(row: WeComIntegrationConfig) -> WeComConfigOut:
    return WeComConfigOut(
        id=row.id,
        corp_id=row.corp_id,
        agent_id=row.agent_id,
        secret_set=bool(row.secret_encrypted),
        is_enabled=row.is_enabled,
        last_tested_at=row.last_tested_at,
        last_status=row.last_status,
        last_error=row.last_error,
    )


def _group_out(row: WeComInternalGroup) -> GroupOut:
    return GroupOut(
        id=row.id,
        name=row.name,
        provider=row.provider,
        webhook_set=bool(row.webhook_url_encrypted),
        description=row.description,
        is_enabled=row.is_enabled,
        last_tested_at=row.last_tested_at,
        last_status=row.last_status,
        last_error=row.last_error,
        created_at=row.created_at,
    )


def _markdown_text(value: object, *, fallback: str = "未填写") -> str:
    """转义候选人输入，阻止姓名、技能或文件名伪造 Markdown 与 ``<@all>``。"""
    text = str(value or "").strip() or fallback
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _resume_share_steps(row: WeComSendRecord) -> dict[str, dict[str, str | None]]:
    summary = row.payload_summary or {}
    raw = summary.get("steps") if isinstance(summary, dict) else None
    steps = raw if isinstance(raw, dict) else {}
    return {
        name: {
            "status": str((steps.get(name) or {}).get("status") or "pending"),
            "error": (steps.get(name) or {}).get("error"),
        }
        for name in ("card", "upload", "file")
    }


def _resume_share_out(
    row: WeComSendRecord,
    *,
    duplicate: bool,
    message: str,
) -> ResumeShareOut:
    steps = _resume_share_steps(row)
    return ResumeShareOut(
        record_id=row.id,
        status=row.status,
        duplicate=duplicate,
        message=message,
        steps=[
            ResumeShareStepOut(name=name, status=step["status"], error=step["error"])
            for name, step in steps.items()
        ],
    )


def _set_resume_share_step(
    row: WeComSendRecord,
    *,
    name: str,
    step_status: str,
    error: str | None = None,
) -> None:
    summary = dict(row.payload_summary or {})
    steps = _resume_share_steps(row)
    steps[name] = {"status": step_status, "error": error}
    summary["steps"] = steps
    row.payload_summary = summary
    row.updated_at = _utcnow_naive()


def _resume_share_markdown(
    *,
    candidate: Candidate,
    resume: Resume,
    job: Job,
    owners: list[JobOwner],
    note: str | None,
) -> str:
    skills = (resume.parsed_data or {}).get("skills") or []
    skill_text = "、".join(
        text for skill in skills[:8] if (text := _markdown_text(skill, fallback=""))
    )
    owner_names = "、".join(_markdown_text(owner.name) for owner in owners)
    mentions = " ".join(
        f"<@{owner.wecom_userid}>" for owner in owners if owner.wecom_userid
    )
    lines = [
        "**拾光HR · 候选人简历**",
        f"> 姓名：{_markdown_text(candidate.name)}",
        f"> 应聘岗位：{_markdown_text(job.title)}",
    ]
    # 可选简历信息只展示有内容的项，避免向企微群发送“未填写”占位。
    for label, value in (
        ("工作年限", _markdown_text(resume.work_years or candidate.work_years, fallback="")),
        ("城市", _markdown_text(resume.city or candidate.city, fallback="")),
        ("核心技能", skill_text),
    ):
        if value:
            lines.append(f"> {label}：{value}")
    lines.append(f"> 原简历：{_markdown_text(resume.file_name)}")
    if note:
        # HR 备注允许多行，每行继续使用引用格式，避免换行破坏群消息层级。
        note_lines = _markdown_text(note).splitlines()
        lines.append(f"> HR 备注：{note_lines[0]}")
        lines.extend(f"> {line}" for line in note_lines[1:])
    if owner_names:
        recipient_line = f"请岗位需求人查收并反馈：{owner_names}"
        if mentions:
            recipient_line += f" {mentions}"
        lines.extend(["", recipient_line])
    return "\n".join(lines)


@router.get("/config", response_model=WeComConfigOut | None)
def get_config(
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> WeComConfigOut | None:
    row = db.scalars(
        select(WeComIntegrationConfig).where(
            WeComIntegrationConfig.tenant_id == current.tenant_id
        )
    ).first()
    return _config_out(row) if row else None


@router.put("/config", response_model=WeComConfigOut)
def upsert_config(
    body: WeComConfigIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> WeComConfigOut:
    row = db.scalars(
        select(WeComIntegrationConfig).where(
            WeComIntegrationConfig.tenant_id == current.tenant_id
        )
    ).first()
    created = row is None
    if row is None:
        if not body.secret:
            raise HTTPException(400, "首次创建必须提供应用 Secret")
        row = WeComIntegrationConfig(
            tenant_id=current.tenant_id,
            corp_id=body.corp_id,
            agent_id=body.agent_id,
            secret_encrypted=encrypt(body.secret),
            is_enabled=body.is_enabled,
            created_by=current.id,
        )
        db.add(row)
    else:
        connection_changed = (
            row.corp_id != body.corp_id
            or row.agent_id != body.agent_id
            or bool(body.secret)
        )
        row.corp_id = body.corp_id
        row.agent_id = body.agent_id
        if body.secret:
            row.secret_encrypted = encrypt(body.secret)
        row.is_enabled = body.is_enabled
        if connection_changed:
            row.last_tested_at = None
            row.last_status = None
            row.last_error = None
        row.updated_at = _utcnow_naive()
    db.flush()
    write_audit(
        db,
        actor=current,
        entity_type="wecom_config",
        entity_id=row.id,
        action="create" if created else "update",
        detail={
            "corp_id": row.corp_id,
            "agent_id": row.agent_id,
            "is_enabled": row.is_enabled,
            "secret_updated": bool(body.secret),
        },
        request=request,
    )
    db.commit()
    db.refresh(row)
    return _config_out(row)


@router.delete("/config", status_code=status.HTTP_204_NO_CONTENT)
def delete_config(
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> None:
    row = db.scalars(
        select(WeComIntegrationConfig).where(
            WeComIntegrationConfig.tenant_id == current.tenant_id
        )
    ).first()
    if row is None:
        return
    row_id = row.id
    db.delete(row)
    write_audit(
        db,
        actor=current,
        entity_type="wecom_config",
        entity_id=row_id,
        action="delete",
        request=request,
    )
    db.commit()


@router.post("/config/test", response_model=TestResult)
def test_config(
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> TestResult:
    row = db.scalars(
        select(WeComIntegrationConfig).where(
            WeComIntegrationConfig.tenant_id == current.tenant_id
        )
    ).first()
    if row is None:
        raise HTTPException(404, "尚未配置企业微信应用")
    secret = decrypt(row.secret_encrypted)
    if secret is None:
        message = "无法解密应用 Secret，加密密钥可能已变更"
        ok = False
    else:
        try:
            ok, message = test_api_connection(
                WeComAPIConfig(corp_id=row.corp_id, agent_id=row.agent_id, secret=secret)
            )
        except WeComError as exc:
            ok, message = False, str(exc)
    row.last_tested_at = _utcnow_naive()
    row.last_status = "ok" if ok else "error"
    row.last_error = None if ok else message[:2000]
    if ok:
        write_audit(
            db,
            actor=current,
            entity_type="wecom_config",
            entity_id=row.id,
            action="test",
            detail={"agent_id": row.agent_id},
            request=request,
        )
    else:
        write_audit_failure(
            db,
            actor=current,
            entity_type="wecom_config",
            entity_id=row.id,
            action="test",
            error=message[:500],
            request=request,
        )
    db.commit()
    return TestResult(ok=ok, message=message)


@router.get("/me-binding", response_model=MyBindingOut)
def get_my_binding(current: User = Depends(get_current_user)) -> MyBindingOut:
    return MyBindingOut(
        user_id=current.id,
        email=current.email,
        wecom_userid=current.wecom_userid,
        is_bound=bool(current.wecom_userid),
    )


@router.put("/me-binding", response_model=MyBindingOut)
def update_my_binding(
    body: MyBindingIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> MyBindingOut:
    old_bound = bool(current.wecom_userid)
    current.wecom_userid = body.wecom_userid
    write_audit(
        db,
        actor=current,
        entity_type="user",
        entity_id=current.id,
        action="bind_wecom_user" if body.wecom_userid else "unbind_wecom_user",
        detail={"old_bound": old_bound, "new_bound": bool(body.wecom_userid)},
        request=request,
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "该企业微信成员账号已绑定其他系统用户") from exc
    db.refresh(current)
    return MyBindingOut(
        user_id=current.id,
        email=current.email,
        wecom_userid=current.wecom_userid,
        is_bound=bool(current.wecom_userid),
    )


@router.get("/groups", response_model=list[GroupOut])
def list_groups(
    enabled_only: bool = Query(False),
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
) -> list[GroupOut]:
    stmt = select(WeComInternalGroup).where(
        WeComInternalGroup.tenant_id == current.tenant_id
    )
    if enabled_only:
        stmt = stmt.where(WeComInternalGroup.is_enabled.is_(True))
    rows = db.scalars(stmt.order_by(WeComInternalGroup.created_at.asc())).all()
    return [_group_out(row) for row in rows]


@router.post("/groups", response_model=GroupOut, status_code=status.HTTP_201_CREATED)
def create_group(
    body: GroupCreateIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> GroupOut:
    row = WeComInternalGroup(
        tenant_id=current.tenant_id,
        name=body.name,
        provider=body.provider,
        webhook_url_encrypted=encrypt(body.webhook_url or "") or None,
        description=body.description.strip() if body.description else None,
        is_enabled=body.is_enabled,
        created_by=current.id,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "内部面试群名称已存在") from exc
    write_audit(
        db,
        actor=current,
        entity_type="wecom_group",
        entity_id=row.id,
        action="create",
        detail={"name": row.name, "provider": row.provider, "is_enabled": row.is_enabled},
        request=request,
    )
    db.commit()
    db.refresh(row)
    return _group_out(row)


@router.put("/groups/{group_id}", response_model=GroupOut)
def update_group(
    group_id: str,
    body: GroupUpdateIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> GroupOut:
    row = db.get(WeComInternalGroup, group_id)
    if row is None or row.tenant_id != current.tenant_id:
        raise HTTPException(404, "内部面试群不存在")
    payload = body.model_dump(exclude_unset=True)
    if "name" in payload:
        row.name = body.name or row.name
    if body.webhook_url:
        row.webhook_url_encrypted = encrypt(body.webhook_url)
        row.last_tested_at = None
        row.last_status = None
        row.last_error = None
    if "description" in payload:
        row.description = body.description.strip() if body.description else None
    if body.is_enabled is not None:
        row.is_enabled = body.is_enabled
    row.updated_at = _utcnow_naive()
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "内部面试群名称已存在") from exc
    write_audit(
        db,
        actor=current,
        entity_type="wecom_group",
        entity_id=row.id,
        action="update",
        detail={
            "name": row.name,
            "is_enabled": row.is_enabled,
            "webhook_updated": bool(body.webhook_url),
        },
        request=request,
    )
    db.commit()
    db.refresh(row)
    return _group_out(row)


@router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_group(
    group_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> None:
    row = db.get(WeComInternalGroup, group_id)
    if row is None or row.tenant_id != current.tenant_id:
        raise HTTPException(404, "内部面试群不存在")
    group_name = row.name
    db.delete(row)
    write_audit(
        db,
        actor=current,
        entity_type="wecom_group",
        entity_id=group_id,
        action="delete",
        detail={"name": group_name},
        request=request,
    )
    db.commit()


@router.post("/groups/{group_id}/test", response_model=TestResult)
def test_group(
    group_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> TestResult:
    row = db.get(WeComInternalGroup, group_id)
    if row is None or row.tenant_id != current.tenant_id:
        raise HTTPException(404, "内部面试群不存在")
    webhook_url = decrypt(row.webhook_url_encrypted or "")
    if row.provider != "webhook" or webhook_url is None:
        ok, message = False, "当前群没有可用的群机器人 Webhook"
    else:
        try:
            ok, message = send_webhook_markdown(
                webhook_url,
                f"**拾光HR 企业微信连通测试**\n> 内部面试群：{row.name}\n> 操作人：{current.email}",
            )
        except WeComError as exc:
            ok, message = False, str(exc)
    row.last_tested_at = _utcnow_naive()
    row.last_status = "ok" if ok else "error"
    row.last_error = None if ok else message[:2000]
    if ok:
        write_audit(
            db,
            actor=current,
            entity_type="wecom_group",
            entity_id=row.id,
            action="test",
            detail={"name": row.name},
            request=request,
        )
    else:
        write_audit_failure(
            db,
            actor=current,
            entity_type="wecom_group",
            entity_id=row.id,
            action="test",
            error=message[:500],
            detail={"name": row.name},
            request=request,
        )
    db.commit()
    return TestResult(ok=ok, message=message)


@router.get("/jobs/{job_id}/readiness", response_model=JobReadinessOut)
def get_job_readiness(
    job_id: str,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> JobReadinessOut:
    job = db.get(Job, job_id)
    if job is None or job.tenant_id != current.tenant_id:
        raise HTTPException(404, "岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)
    owners = db.scalars(
        select(JobOwner)
        .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
        .where(
            JobOwnerLink.job_id == job.id,
            JobOwner.tenant_id == current.tenant_id,
        )
        .order_by(JobOwner.created_at.asc())
    ).all()
    owner_views = [
        OwnerReadinessOut(id=owner.id, name=owner.name, is_wecom_bound=bool(owner.wecom_userid))
        for owner in owners
    ]
    missing = [owner.name for owner in owners if not owner.wecom_userid]
    return JobReadinessOut(
        job_id=job.id,
        job_title=job.title,
        current_user_bound=bool(current.wecom_userid),
        owners=owner_views,
        missing_owner_names=missing,
        ready_for_calendar=bool(owners) and not missing,
    )


@router.post("/resume-shares", response_model=ResumeShareOut)
async def share_resume_to_group(
    body: ResumeShareIn,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(require_permission(PERM_WRITE_RESUMES)),
) -> ResumeShareOut:
    """向内部群发送候选人摘要和原简历，失败重试时只补发未成功步骤。"""
    candidate = db.get(Candidate, body.candidate_id)
    if candidate is None or candidate.tenant_id != current.tenant_id:
        raise HTTPException(404, "候选人不存在")
    ensure_can_see(get_org_scope(db, current), candidate.org_unit_id)

    resume = db.get(Resume, body.resume_id)
    if (
        resume is None
        or resume.tenant_id != current.tenant_id
        or resume.candidate_id != candidate.id
    ):
        raise HTTPException(400, "所选简历不属于当前候选人")
    if not resume.applied_job_id:
        raise HTTPException(400, "所选简历尚未关联真实岗位，无法选择岗位需求人")
    if resume.file_size > _MAX_WEBHOOK_FILE_BYTES:
        raise HTTPException(413, "原简历文件超过企业微信群机器人 20 MB 限制")

    job = db.get(Job, resume.applied_job_id)
    if job is None or job.tenant_id != current.tenant_id:
        raise HTTPException(400, "所选简历关联的岗位不存在")
    ensure_can_see(get_org_scope(db, current), job.org_unit_id)

    group = db.get(WeComInternalGroup, body.group_id)
    if group is None or group.tenant_id != current.tenant_id:
        raise HTTPException(404, "内部面试群不存在")
    if not group.is_enabled:
        raise HTTPException(400, "内部面试群已停用")
    if group.provider != "webhook":
        raise HTTPException(400, "当前内部群暂不支持群发简历")
    webhook_url = decrypt(group.webhook_url_encrypted or "")
    if not webhook_url:
        raise HTTPException(400, "内部面试群未配置可用的机器人 Webhook")
    try:
        webhook_url = _valid_webhook_url(webhook_url)
    except ValueError as exc:
        raise HTTPException(400, "内部面试群机器人配置无效，请联系管理员") from exc

    owners = db.scalars(
        select(JobOwner)
        .join(JobOwnerLink, JobOwnerLink.owner_id == JobOwner.id)
        .where(
            JobOwnerLink.job_id == job.id,
            JobOwner.id.in_(body.owner_ids),
            JobOwner.tenant_id == current.tenant_id,
        )
        .order_by(JobOwner.created_at.asc())
    ).all()
    if len(owners) != len(body.owner_ids):
        raise HTTPException(400, "存在不属于该岗位或当前租户的需求人")
    # 需求人可以只维护姓名；有 UserID 时才执行企业微信 @，没有也不阻塞群发。
    invalid_owner_names = [
        owner.name
        for owner in owners
        if owner.wecom_userid
        and (
            not _WECOM_USERID_RE.fullmatch(owner.wecom_userid)
            or owner.wecom_userid.lower() == "all"
        )
    ]
    if invalid_owner_names:
        raise HTTPException(
            400,
            f"以下岗位需求人的企业微信账号格式无效：{'、'.join(invalid_owner_names)}",
        )

    record = db.scalars(
        select(WeComSendRecord).where(
            WeComSendRecord.tenant_id == current.tenant_id,
            WeComSendRecord.action == _RESUME_SHARE_ACTION,
            WeComSendRecord.idempotency_key == body.idempotency_key,
        )
    ).first()
    owner_ids = sorted(body.owner_ids)
    if record is not None:
        recorded_summary = record.payload_summary or {}
        recorded_owners = sorted(recorded_summary.get("owner_ids") or [])
        if (
            record.candidate_id != candidate.id
            or record.resume_id != resume.id
            or record.job_id != job.id
            or record.group_id != group.id
            or recorded_owners != owner_ids
            or recorded_summary.get("note") != body.note
        ):
            raise HTTPException(409, "幂等键已用于其他群发请求，请刷新后重试")
        if record.status == "success":
            return _resume_share_out(
                record,
                duplicate=True,
                message="该简历已发送成功，本次未重复发送",
            )
        if record.status == "processing" and record.updated_at > (
            _utcnow_naive() - timedelta(minutes=5)
        ):
            raise HTTPException(409, "该简历正在发送中，请勿重复提交")
        # 文件发送失败后重新上传临时素材，避免复用可能已失效的 media_id。
        steps = _resume_share_steps(record)
        if steps["file"]["status"] == "failed":
            _set_resume_share_step(record, name="upload", step_status="pending")
            _set_resume_share_step(record, name="file", step_status="pending")
            record.external_reference_encrypted = None
        record.status = "processing"
        record.error = None
        record.updated_at = _utcnow_naive()
        db.commit()
    else:
        record = WeComSendRecord(
            tenant_id=current.tenant_id,
            action=_RESUME_SHARE_ACTION,
            status="processing",
            idempotency_key=body.idempotency_key,
            candidate_id=candidate.id,
            resume_id=resume.id,
            job_id=job.id,
            group_id=group.id,
            payload_summary={
                "owner_ids": owner_ids,
                "note": body.note,
                "file_size": resume.file_size,
                "steps": {
                    "card": {"status": "pending", "error": None},
                    "upload": {"status": "pending", "error": None},
                    "file": {"status": "pending", "error": None},
                },
            },
            created_by=current.id,
        )
        db.add(record)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "该简历正在发送中，请勿重复提交") from exc
        db.refresh(record)

    def fail(step: str, message: str) -> ResumeShareOut:
        _set_resume_share_step(record, name=step, step_status="failed", error=message[:500])
        record.status = "failed"
        record.error = message[:2000]
        write_audit_failure(
            db,
            actor=current,
            entity_type="wecom_send_record",
            entity_id=record.id,
            action="resume_share",
            error=message[:500],
            detail={"failed_step": step},
            request=request,
        )
        db.commit()
        return _resume_share_out(record, duplicate=False, message=message)

    steps = _resume_share_steps(record)
    if steps["card"]["status"] != "success":
        try:
            await asyncio.to_thread(
                send_webhook_markdown,
                webhook_url,
                _resume_share_markdown(
                    candidate=candidate,
                    resume=resume,
                    job=job,
                    owners=owners,
                    note=body.note,
                ),
            )
        except WeComError as exc:
            return fail("card", str(exc))
        _set_resume_share_step(record, name="card", step_status="success")
        db.commit()

    steps = _resume_share_steps(record)
    media_id = decrypt(record.external_reference_encrypted or "")
    if steps["upload"]["status"] != "success" or not media_id:
        try:
            file_data = await build_object_store().get(resume.storage_key)
        except ObjectNotFoundError:
            return fail("upload", "原简历文件已被清理或丢失")
        except Exception:  # noqa: BLE001
            logger.exception("读取群发简历原文件失败 resume=%s", resume.id)
            return fail("upload", "读取原简历文件失败，请稍后重试")
        try:
            media_id = await asyncio.to_thread(
                upload_webhook_file,
                webhook_url,
                filename=resume.file_name,
                data=file_data,
                mime_type=resume.file_mime,
            )
        except WeComError as exc:
            return fail("upload", str(exc))
        record.external_reference_encrypted = encrypt(media_id)
        _set_resume_share_step(record, name="upload", step_status="success")
        db.commit()

    try:
        await asyncio.to_thread(send_webhook_file, webhook_url, media_id)
    except WeComError as exc:
        return fail("file", str(exc))
    _set_resume_share_step(record, name="file", step_status="success")
    record.status = "success"
    record.error = None
    write_audit(
        db,
        actor=current,
        entity_type="wecom_send_record",
        entity_id=record.id,
        action="resume_share",
        detail={
            "candidate_id": candidate.id,
            "resume_id": resume.id,
            "job_id": job.id,
            "group_id": group.id,
            "owner_count": len(owners),
            "has_note": bool(body.note),
        },
        request=request,
    )
    db.commit()
    return _resume_share_out(
        record,
        duplicate=False,
        message="候选人摘要和原简历已发送到企业微信群",
    )


@router.get("/send-records", response_model=list[SendRecordOut])
def list_send_records(
    action: str | None = Query(None, max_length=32),
    record_status: str | None = Query(None, alias="status", max_length=16),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    current: User = Depends(_manage_settings),
) -> list[SendRecordOut]:
    stmt = select(WeComSendRecord).where(
        WeComSendRecord.tenant_id == current.tenant_id
    )
    if action:
        stmt = stmt.where(WeComSendRecord.action == action)
    if record_status:
        stmt = stmt.where(WeComSendRecord.status == record_status)
    rows = db.scalars(stmt.order_by(WeComSendRecord.created_at.desc()).limit(limit)).all()
    return [
        SendRecordOut(
            id=row.id,
            action=row.action,
            status=row.status,
            candidate_id=row.candidate_id,
            resume_id=row.resume_id,
            job_id=row.job_id,
            group_id=row.group_id,
            payload_summary=row.payload_summary,
            error=row.error,
            created_at=row.created_at,
        )
        for row in rows
    ]
