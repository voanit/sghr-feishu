"""拾光HR个人工作台的 FastMCP 工具和 Streamable HTTP 应用。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

from fastapi import HTTPException
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app.domain.models import User
from app.infra.db import SessionLocal
from app.mcp.auth import get_current_mcp_principal
from app.services.interview_calendar import (
    ResolvedOwnerIdentity,
    get_calendar_task,
    list_calendar_tasks,
    list_workbench_tasks,
    prepare_calendar,
    record_calendar_result,
)
from app.services.permissions import PERM_VIEW_REPORTS, PERM_WRITE_RESUMES, has_permission
from app.services.recruitment_mcp import (
    confirm_interview_invite as confirm_interview_invite_data,
)
from app.services.recruitment_mcp import (
    confirm_interview_round_email_data,
)
from app.services.recruitment_mcp import (
    confirm_offer as confirm_offer_data,
)
from app.services.recruitment_mcp import (
    get_candidate_detail as get_candidate_detail_data,
)
from app.services.recruitment_mcp import (
    get_recruitment_overview as get_recruitment_overview_data,
)
from app.services.recruitment_mcp import (
    list_candidates as list_candidates_data,
)
from app.services.recruitment_mcp import (
    list_positions as list_positions_data,
)
from app.services.recruitment_mcp import (
    preview_interview_invite as preview_interview_invite_data,
)
from app.services.recruitment_mcp import (
    preview_interview_round_email_data,
)
from app.services.recruitment_mcp import (
    preview_offer as preview_offer_data,
)
from app.services.recruitment_mcp import (
    schedule_interview_round as schedule_interview_round_data,
)

WORKBENCH_HTML_PATH = Path(__file__).with_name("recruitment_workbench.html")
# 页面内容变化后生成新资源 URI，避免 MCP 宿主按旧 URI 复用缓存页面。
WORKBENCH_HTML = WORKBENCH_HTML_PATH.read_text(encoding="utf-8")
WORKBENCH_VERSION = sha256(WORKBENCH_HTML.encode("utf-8")).hexdigest()[:12]
WORKBENCH_URI = f"ui://freeaihr/recruitment-workbench/{WORKBENCH_VERSION}"
WORKBENCH_META = {"ui": {"resourceUri": WORKBENCH_URI}}
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)


class WorkbenchQuery(BaseModel):
    """页面只传筛选条件；身份始终来自宿主已有的 MCP 连接。"""

    model_config = ConfigDict(extra="forbid")
    scheduled_from: datetime | None = None
    scheduled_before: datetime | None = None
    status_filter: Literal["all", "pending", "attention", "success", "sending", "cancelled"] = "all"
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

mcp = FastMCP(
    "拾光HR个人工作台",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(
        # 私有化部署地址不固定，MCP 只依赖个人 Bearer 令牌鉴权，不限制 Host。
        enable_dns_rebinding_protection=False,
    ),
)


@contextmanager
def _principal_session() -> Iterator[tuple[Session, User]]:
    principal = get_current_mcp_principal()
    with SessionLocal() as db:
        current = db.get(User, principal.user_id)
        if (
            current is None
            or current.status != "active"
            or current.tenant_id != principal.tenant_id
        ):
            raise ToolError("当前 MCP 用户已失效")
        yield db, current


def _raise_tool_error(exc: HTTPException) -> None:
    # 只向 MCP 客户端返回业务摘要，不透出堆栈、密文或第三方原始响应。
    raise ToolError(str(exc.detail)) from None


def _require_read_permission(current: User) -> None:
    if not has_permission(current, PERM_VIEW_REPORTS):
        raise ToolError("权限不足")


@mcp.tool(meta=WORKBENCH_META, annotations=READ_ONLY)
def open_recruitment_workbench(
    period: Literal["all", "today"] = "all",
    status_filter: Literal["all", "pending", "attention", "success", "sending", "cancelled"] = "all",
) -> CallToolResult:
    """直接展开拾光招聘工作台固定页面，支持全部、今日及历史日期筛选；无需生成 HTML。"""
    with _principal_session() as (_db, current):
        if not has_permission(current, PERM_WRITE_RESUMES):
            raise ToolError("权限不足")
    return CallToolResult(
        content=[TextContent(type="text", text="拾光招聘工作台已打开，可在页面内筛选日期、翻页和刷新。")],
        structuredContent={"period": period, "status_filter": status_filter},
        _meta=WORKBENCH_META,
    )


@mcp.resource(
    WORKBENCH_URI,
    name="拾光招聘工作台",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": True, "csp": {
        "connectDomains": ["https://cdn.jsdelivr.net"],
        "resourceDomains": ["https://cdn.jsdelivr.net"],
    }}},
)
def recruitment_workbench_html() -> str:
    """只提供版本化固定页面，不把业务数据或个人凭据拼入 HTML。"""
    return WORKBENCH_HTML


@mcp.resource(
    "freeaihr://workbench/tasks/{query}",
    name="招聘排期分页数据",
    mime_type="application/json",
)
def recruitment_workbench_data(query: str) -> str:
    """只读资源直接供页面刷新；query 是 URL 编码 JSON，所有字段均显式校验。"""
    try:
        if len(query) > 4096:
            raise ToolError("工作台查询参数过长")
        try:
            params = WorkbenchQuery.model_validate_json(unquote(query))
        except ValidationError:
            raise ToolError("工作台查询参数无效") from None
        with _principal_session() as (db, current):
            return list_workbench_tasks(db, current, **params.model_dump()).model_dump_json()
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool(annotations=READ_ONLY)
def get_recruitment_overview(
    from_time: datetime | None = None,
    before_time: datetime | None = None,
) -> dict[str, Any]:
    """查询招聘总览；默认全历史，也可按带时区的起止时间统计。"""
    try:
        with _principal_session() as (db, current):
            _require_read_permission(current)
            return get_recruitment_overview_data(
                db,
                current,
                scheduled_from=from_time,
                scheduled_before=before_time,
            )
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool(annotations=READ_ONLY)
def list_candidates(
    keyword: str | None = None,
    job_id: str | None = None,
    recruitment_status: str | None = None,
    interview_status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """分页查询候选人，支持关键词、岗位、招聘状态和最近面试状态筛选。"""
    try:
        with _principal_session() as (db, current):
            _require_read_permission(current)
            return list_candidates_data(
                db,
                current,
                keyword=keyword,
                job_id=job_id,
                recruitment_status=recruitment_status,
                interview_status=interview_status,
                limit=limit,
                offset=offset,
            )
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool(annotations=READ_ONLY)
def get_candidate_detail(candidate_id: str) -> dict[str, Any]:
    """查询候选人完整档案、联系方式、简历、标签、应聘岗位和面试历史。"""
    try:
        with _principal_session() as (db, current):
            _require_read_permission(current)
            return get_candidate_detail_data(db, current, candidate_id)
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool(annotations=READ_ONLY)
def list_positions(
    status: Literal["open", "paused", "closed"] | None = None,
    keyword: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """分页查询岗位列表及招聘状态。"""
    try:
        with _principal_session() as (db, current):
            _require_read_permission(current)
            return list_positions_data(
                db,
                current,
                status=status,
                keyword=keyword,
                limit=limit,
                offset=offset,
            )
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool(annotations=READ_ONLY)
def preview_interview_invite(interview_id: str) -> dict[str, Any]:
    """生成面试邀请邮件预览，不提交真实邮件任务。"""
    try:
        with _principal_session() as (db, current):
            _require_read_permission(current)
            return preview_interview_invite_data(db, current, interview_id)
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def confirm_interview_invite(
    interview_id: str,
    confirmation: Literal["确认发送"],
) -> dict[str, Any]:
    """用户明确确认后提交面试邀请邮件；发送中的邮件不能重复提交。"""
    try:
        with _principal_session() as (db, current):
            if not has_permission(current, PERM_WRITE_RESUMES):
                raise ToolError("权限不足")
            return confirm_interview_invite_data(db, current, interview_id, confirmation)
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool(annotations=READ_ONLY)
def preview_interview_round_email(round_id: str) -> dict[str, Any]:
    """预览真人面试排期或取消邮件，不提交真实邮件任务。"""
    try:
        with _principal_session() as (db, current):
            _require_read_permission(current)
            return preview_interview_round_email_data(db, current, round_id)
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def confirm_interview_round_email(
    round_id: str,
    confirmation: Literal["确认发送"],
) -> dict[str, Any]:
    """用户明确确认后提交真人面试邮件；发送中不能重复提交。"""
    try:
        with _principal_session() as (db, current):
            if not has_permission(current, PERM_WRITE_RESUMES):
                raise ToolError("权限不足")
            return confirm_interview_round_email_data(db, current, round_id, confirmation)
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool(annotations=READ_ONLY)
def preview_offer(offer_id: str) -> dict[str, Any]:
    """生成 Offer 邮件、确认链接和 PDF 预览，不提交真实邮件任务。"""
    try:
        with _principal_session() as (db, current):
            _require_read_permission(current)
            return preview_offer_data(db, current, offer_id)
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def confirm_offer(
    offer_id: str,
    confirmation: Literal["确认发送"],
) -> dict[str, Any]:
    """用户明确确认后提交 Offer 邮件；已发送或发送中的邮件不能重复提交。"""
    try:
        with _principal_session() as (db, current):
            if not has_permission(current, PERM_WRITE_RESUMES):
                raise ToolError("权限不足")
            return confirm_offer_data(db, current, offer_id, confirmation)
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def schedule_interview_round(
    candidate_id: str,
    job_id: str,
    scheduled_at: datetime,
    scheduled_end_at: datetime,
    stage: Literal["initial", "second", "final"] = "initial",
    round_no: int = 1,
    interview_method: Literal["online", "offline"] | None = None,
    location: str | None = None,
    meeting_url: str | None = None,
    meeting_no: str | None = None,
    notify_email: str | None = None,
    group_id: str | None = None,
    notify_candidate_email: bool = False,
    notify_group: bool = False,
) -> dict[str, Any]:
    """按候选人和岗位创建或复用面试轮次,默认不发送外部通知。

    ``notify_candidate_email=True`` 只生成邮件草稿；必须先调用
    ``preview_interview_round_email``，再由用户明确确认后调用
    ``confirm_interview_round_email(confirmation="确认发送")``。
    未完成的同阶段轮次会复用或改期；已有成功日程、进行中或结果不确定的轮次会拒绝覆盖。
    成功返回后使用 ``round_id`` 调用日历准备和结果回写工具。
    """
    try:
        with _principal_session() as (db, current):
            if not has_permission(current, PERM_WRITE_RESUMES):
                raise ToolError("权限不足")
            return schedule_interview_round_data(
                db,
                current,
                candidate_id=candidate_id,
                job_id=job_id,
                stage=stage,
                round_no=round_no,
                scheduled_at=scheduled_at,
                scheduled_end_at=scheduled_end_at,
                interview_method=interview_method,
                location=location,
                meeting_url=meeting_url,
                meeting_no=meeting_no,
                notify_email=notify_email,
                group_id=group_id,
                notify_candidate_email=notify_candidate_email,
                notify_group=notify_group,
            )
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool(annotations=READ_ONLY)
def get_interview_calendar_task(round_id: str) -> dict:
    """按轮次 ID 精确重读当前用户有权查看的排期，供工作台创建日程前校验。"""
    try:
        with _principal_session() as (db, current):
            return get_calendar_task(db, current, round_id).model_dump(mode="json")
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def list_interview_calendar_tasks(
    statuses: list[str] | None = None,
    scheduled_from: datetime | None = None,
    scheduled_before: datetime | None = None,
    limit: int = 50,
) -> list[dict]:
    """列出当前 freeaihr 用户有权处理的面试日程任务。"""
    try:
        with _principal_session() as (db, current):
            return [
                item.model_dump(mode="json")
                for item in list_calendar_tasks(
                    db,
                    current,
                    statuses=statuses,
                    scheduled_from=scheduled_from,
                    scheduled_before=scheduled_before,
                    limit=limit,
                )
            ]
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def prepare_interview_calendar(round_id: str) -> dict:
    """重新校验真实排期数据并抢占一次日程创建操作。"""
    try:
        with _principal_session() as (db, current):
            return prepare_calendar(
                db,
                current,
                round_id=round_id,
            ).model_dump(mode="json")
    except HTTPException as exc:
        _raise_tool_error(exc)


@mcp.tool()
def record_interview_calendar_result(
    round_id: str,
    operation_id: str,
    result_status: Literal["success", "failed", "uncertain"],
    schedule_id: str | None = None,
    error_summary: str | None = None,
    resolved_owners: list[ResolvedOwnerIdentity] | None = None,
) -> dict:
    """回写当前操作的创建结果和已唯一确认的需求人企微账号。"""
    try:
        with _principal_session() as (db, current):
            return record_calendar_result(
                db,
                current,
                round_id=round_id,
                operation_id=operation_id,
                result_status=result_status,
                schedule_id=schedule_id,
                error_summary=error_summary,
                resolved_owners=resolved_owners or (),
            ).model_dump(mode="json")
    except HTTPException as exc:
        _raise_tool_error(exc)


mcp_http_app = mcp.streamable_http_app()
