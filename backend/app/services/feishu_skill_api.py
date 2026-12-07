"""招聘技能共享HTTP入口；身份取登录会话，不接受客户端自报 open_id。"""
from __future__ import annotations

import json
import secrets
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError
from redis.exceptions import RedisError

from app.integrations.feishu import FeishuError
from app.services.feishu_llm import create_llm_router
from app.services.feishu_recruitment import (
    HR_ROLES,
    RecruitmentError,
    _plain,
    mailbox_scope,
    person_ids,
    recruitment_read_scope,
)
from app.services.feishu_web_auth import create_web_auth
from app.services.feishu_web_business import RecruitmentBusiness, create_business_router
from app.services.feishu_web_mailboxes import create_mailbox_router
from app.services.feishu_web_resumes import create_web_resume_router

_QUEUE_PULL = """
local existing = redis.call('GET', KEYS[1])
if existing then return existing end
redis.call('SET', KEYS[2], ARGV[2])
redis.call('SET', KEYS[1], ARGV[1])
return ARGV[1]
"""


class CompleteTask(BaseModel):
    number: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    result: str = Field(min_length=1, max_length=100, pattern=r"^\S+$")
    note: str = Field(min_length=1, max_length=2000)
    request_id: str = Field(min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")


class CalendarConfirmation(BaseModel):
    confirmation_id: str = Field(min_length=16, max_length=200)


def create_skill_app(runtime, *, login, tables: dict, mailbox_connections: list[dict],
                     calendar=None, web_login=None, llm=None, mailbox_settings=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app):
        if mailbox_settings is not None and mailbox_settings.embedded:
            mailbox_settings.start()
        try:
            yield
        finally:
            if mailbox_settings is not None and mailbox_settings.embedded:
                mailbox_settings.close()

    app = FastAPI(title="拾光招聘技能服务", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def read_request_scope(request: Request, call_next):
        if request.method == "GET" and request.url.path.startswith("/api/feishu-recruitment/"):
            with recruitment_read_scope():
                return await call_next(request)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/feishu-recruitment/"):
            # 请求可能已部分写回后返回待核对，前后均切换快照版本，确保下一次页面重新读取。
            key = f"shiguang-hr:feishu:{runtime.app_id}:web-read-generation"
            runtime.redis.set(key, secrets.token_hex(16))
            try:
                return await call_next(request)
            finally:
                runtime.redis.set(key, secrets.token_hex(16))
        return await call_next(request)

    connections = {item["connection_id"]: item for item in mailbox_connections}
    if len(connections) != len(mailbox_connections):
        raise RecruitmentError("招聘邮箱连接清单重复")
    if mailbox_settings is not None:
        mailbox_settings.connections = connections

    @app.exception_handler(RecruitmentError)
    async def recruitment_error(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(FeishuError)
    async def feishu_error(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.exception_handler(RedisError)
    async def redis_error(_request, _exc):
        return JSONResponse({"detail": "招聘执行状态暂不可用，本次未确认完成"}, status_code=503)

    def token(request: Request) -> str:
        if login is None:
            raise HTTPException(404, "未配置技能客户端登录")
        value = request.headers.get("Authorization", "").split()
        if len(value) != 2 or value[0].lower() != "bearer":
            raise HTTPException(401, "请先进行飞书登录")
        return value[1]

    def principal(session: str = Depends(token)) -> str:
        try:
            return login.authenticate(session)
        except RecruitmentError:
            raise HTTPException(401, "登录已过期或招聘成员未启用，请重新登录") from None

    def mailbox(open_id: str, connection_id: str) -> dict:
        configured = connections.get(connection_id)
        if configured is None or "邮箱连接" not in tables:
            raise HTTPException(404, "该招聘邮箱尚未接通执行器")
        member = runtime._member(open_id)
        fields = runtime.client.get_record(tables["邮箱连接"], connection_id)["fields"]
        owners = person_ids(fields.get("飞书所有人"))
        allowed = owners | person_ids(fields.get("允许代理人员"))
        # 已启用成员可拉取本人邮箱，代理仍需 HR 角色及明确委托。
        if (open_id not in allowed or (open_id not in owners and member["招聘角色"] not in HR_ROLES)
                or owners != {configured["owner_open_id"]}
                or fields.get("用途") != "收件" or fields.get("迁入启用") is not True
                or _plain(fields.get("归属确认状态")) != "已确认"):
            raise HTTPException(403, "该招聘邮箱未启用或不在本人授权范围")
        return fields

    def visible_rows(open_id: str, table: str, fields: list[str]) -> list[dict]:
        if table not in tables:
            raise HTTPException(503, "该业务表尚未接通")
        rows = runtime.client.search_records(tables[table], {
            "conjunction": "and", "conditions": [
                {"field_name": "可访问人员", "operator": "contains", "value": [open_id]},
            ],
        }, field_names=fields)
        # 查询过滤不能替代业务授权；输出前再次核对真实人员字段。
        return [row for row in rows if open_id in person_ids(row["fields"].get("可访问人员"))]

    @app.get("/health")
    def health():
        return {"status": "ready", "service": "shiguang-recruitment-skills"}

    @app.post("/auth/start")
    def login_start():
        if login is None:
            raise HTTPException(404, "未配置技能客户端登录")
        return login.start()

    @app.post("/auth/poll")
    def login_poll(body: dict):
        if login is None:
            raise HTTPException(404, "未配置技能客户端登录")
        return login.poll(body.get("login_secret", ""))

    @app.get("/auth/callback", response_class=HTMLResponse)
    def login_callback(code: str = "", state: str = ""):
        if login is None:
            raise HTTPException(404, "未配置技能客户端登录")
        try:
            login.callback(code, state)
            text = "飞书登录成功，可以关闭本页并回到招聘技能。"
        except RecruitmentError:
            text = "飞书登录未完成，请回到招聘技能重新登录并核对企业授权。"
        return HTMLResponse(f"<!doctype html><html lang=zh-CN><meta charset=utf-8><title>招聘登录</title><p>{text}</p></html>",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.post("/auth/logout")
    def logout(session: str = Depends(token), _open_id: str = Depends(principal)):
        login.logout(session)
        return {"status": "logged_out"}

    @app.get("/v1/me")
    def me(open_id: str = Depends(principal)):
        member = runtime._member(open_id)
        return {"open_id": open_id, "app_id": runtime.app_id, "role": member["招聘角色"],
                "capabilities": {"tasks": True, "resume_intake": bool(connections),
                                 "wecom_calendar": calendar is not None, "offer_send": False}}

    @app.get("/v1/tasks")
    def tasks(open_id: str = Depends(principal)):
        return {"text": runtime.command(open_id, "我的待办", f"query-{secrets.token_hex(16)}")}

    @app.post("/v1/tasks/complete")
    def complete(body: CompleteTask, open_id: str = Depends(principal)):
        text = runtime.command(open_id, f"完成待办 {body.number} {body.result} {body.note}", body.request_id)
        return {"text": text}

    @app.get("/v1/mailboxes")
    def mailboxes(open_id: str = Depends(principal)):
        rows = []
        for connection_id in connections:
            try:
                fields = mailbox(open_id, connection_id)
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
                continue
            rows.append({"connection_id": connection_id, "email": _plain(fields.get("邮箱地址")),
                         "scope": "已授权BOSS招聘来信", "incremental": True})
        return {"items": rows}

    @app.post("/v1/mailboxes/{connection_id}/pull")
    def pull(connection_id: str, open_id: str = Depends(principal)):
        mailbox(open_id, connection_id)
        scope = mailbox_scope(runtime.app_id, connection_id)
        job_id = secrets.token_hex(16)
        state = {"state": "queued", "connection_id": connection_id, "open_id": open_id, "created_at": int(time.time())}
        # 状态与触发标记原子写入；和定时采集共用一个串行执行器。
        actual = runtime.redis.eval(_QUEUE_PULL, 2, f"{scope}:poll-request",
                                    f"feishu:mailbox:job:{job_id}", job_id, json.dumps(state))
        if isinstance(actual, bytes):
            actual = actual.decode()
        observed = runtime.redis.get(f"feishu:mailbox:job:{actual}")
        if observed is None:
            raise RecruitmentError("原采集任务凭证缺失，请管理员核对请求标记；本次未重复入队")
        return {"job_id": actual, "state": json.loads(observed)["state"], "reused": actual != job_id}

    @app.get("/v1/jobs/{job_id}")
    def job(job_id: str, open_id: str = Depends(principal)):
        if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            raise HTTPException(404, "采集任务不存在")
        raw = runtime.redis.get(f"feishu:mailbox:job:{job_id}")
        if raw is None:
            raise HTTPException(404, "采集任务不存在或记录已过期")
        value = json.loads(raw)
        mailbox(open_id, value["connection_id"])
        return {"job_id": job_id, **{k: value[k] for k in ("state", "connection_id", "created_at", "updated_at", "error") if k in value}}

    @app.get("/v1/candidates")
    def candidates(open_id: str = Depends(principal)):
        rows = visible_rows(open_id, "候选人", ["候选人编号", "姓名", "城市", "技能", "状态", "可访问人员"])
        return {"items": rows}

    @app.get("/v1/positions")
    def positions(open_id: str = Depends(principal)):
        if runtime._member(open_id)["招聘角色"] not in HR_ROLES:
            raise HTTPException(403, "当前角色不能维护岗位")
        return {"items": runtime.client.search_records(tables["岗位库"], field_names=[
            "岗位编号", "标准名称", "岗位职责", "状态", "核实状态", "负责人"])}

    @app.get("/v1/templates")
    def templates(open_id: str = Depends(principal)):
        if runtime._member(open_id)["招聘角色"] not in {"招聘专员", "招聘负责人", "招聘管理员"}:
            raise HTTPException(403, "当前角色不能读取招聘邮件模板")
        return {"items": runtime.client.search_records(tables["邮件模板"], {
            "conjunction": "and", "conditions": [{"field_name": "发布状态", "operator": "is", "value": ["已发布"]}],
        }, field_names=["模板名称", "用途编码", "版本", "实际发送主题", "正文纯文本", "允许变量", "必填变量", "可发送"])}

    @app.get("/v1/overview")
    def overview(open_id: str = Depends(principal)):
        candidates = visible_rows(open_id, "候选人", ["候选人编号", "可访问人员"])
        applications = visible_rows(open_id, "应聘记录", ["应聘编号", "阶段", "流程状态", "可访问人员"])
        counts = {}
        for row in applications:
            stage = row["fields"].get("阶段", "未设置")
            counts[stage] = counts.get(stage, 0) + 1
        return {"scope": "当前用户获授权的记录", "candidates": len(candidates), "applications": len(applications), "stages": counts}

    def calendar_service():
        if calendar is None:
            raise HTTPException(503, "企微日程尚未配置人员映射和应用授权")
        return calendar

    @app.post("/v1/interviews/{interview_id}/calendar/preview")
    def calendar_preview(interview_id: str, open_id: str = Depends(principal)):
        return calendar_service().prepare(open_id, interview_id)

    @app.post("/v1/calendar/confirm")
    def calendar_confirm(body: CalendarConfirmation, open_id: str = Depends(principal)):
        return calendar_service().confirm(open_id, body.confirmation_id)

    def bot_command(open_id: str, text: str) -> str | None:
        """仅供已验证入站身份调用；与HTTP入口共用授权及执行函数。"""
        words = text.split()
        if not words:
            return None
        try:
            if text == "招聘邮箱":
                result = mailboxes(open_id)
            elif text == "拉取简历":
                available = mailboxes(open_id)["items"]
                result = {"jobs": [pull(item["connection_id"], open_id) for item in available]}
            elif len(words) == 2 and words[0] == "拉取简历":
                result = pull(words[1], open_id)
            elif len(words) == 2 and words[0] == "采集进度":
                result = job(words[1], open_id)
            elif len(words) == 2 and words[0] == "预览企微日程":
                result = calendar_preview(words[1], open_id)
            elif len(words) == 2 and words[0] == "确认企微日程":
                result = calendar_confirm(CalendarConfirmation(confirmation_id=words[1]), open_id)
            elif text == "招聘汇总":
                result = overview(open_id)
            elif text == "技能帮助":
                return ("招聘邮箱：查看本人已接通的招聘邮箱\n拉取简历：采集本人全部已授权招聘连接\n"
                        "拉取简历 连接ID：采集指定连接\n采集进度 任务ID：查看执行状态\n"
                        "预览企微日程 面试记录ID：预览时间和人员\n确认企微日程 确认ID：确认刚才预览的日程\n"
                        "招聘汇总：查看本人授权记录统计。采集入队不等于完成。")
            else:
                return None
        except HTTPException as exc:
            raise RecruitmentError(str(exc.detail)) from None
        except ValidationError:
            raise RecruitmentError("技能操作参数不完整，请发送“技能帮助”查看格式") from None
        return json.dumps(result, ensure_ascii=False)

    if web_login is not None:
        # 网页和技能共用应用、邮箱清单与采集队列，浏览器使用独立的同源登录会话。
        auth, web_principal, require_origin, web_session_principal = create_web_auth(
            web_login, can_manage_llm=llm.can_manage if llm is not None else None,
        )
        prefix = "/api/feishu-recruitment"
        app.include_router(auth, prefix=prefix)
        app.include_router(create_web_resume_router(
            runtime, tables=tables, principal=web_principal, require_origin=require_origin,
            connections=connections, pull=pull, job=job,
            notification_chat_id=mailbox_settings.env.get("FEISHU_MAILBOX_NOTIFY_CHAT_ID", "") if mailbox_settings else "",
            notification_default_owner=mailbox_settings.env.get("FEISHU_MAILBOX_DEFAULT_OWNER_OPEN_ID", "") if mailbox_settings else "",
            mailbox_settings=mailbox_settings,
            session_principal=web_session_principal,
        ), prefix=prefix)
        app.include_router(create_business_router(
            RecruitmentBusiness(runtime, tables=tables), web_principal, require_origin,
        ), prefix=prefix)
        if llm is not None:
            app.include_router(create_llm_router(llm, web_principal, require_origin), prefix=prefix)
        if mailbox_settings is not None:
            app.include_router(create_mailbox_router(mailbox_settings, web_principal, require_origin), prefix=prefix)
    app.state.llm = llm
    app.state.mailbox_settings = mailbox_settings
    app.state.bot_command = bot_command
    return app
