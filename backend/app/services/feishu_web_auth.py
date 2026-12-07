"""飞书招聘网站的同源登录和会话。"""
from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from redis.exceptions import RedisError

from app.integrations.feishu import FeishuError
from app.services.feishu_login import FeishuLogin
from app.services.feishu_recruitment import RecruitmentError

_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _return_path(value: str) -> str:
    """登录后仅返回本站路径，群卡片中的候选人定位可跨扫码流程保留。"""
    if len(value) > 2048 or "\\" in value or any(ord(char) < 32 for char in value):
        return "/"
    if not value.startswith("/") or value.startswith("//"):
        return "/"
    return value


def create_web_auth(login: FeishuLogin, *, can_manage_llm: Callable[[str], bool] | None = None) -> tuple[
    APIRouter, Callable[[Request], str], Callable[[Request], None], Callable[[Request], str]
]:
    """挂载网页入口，并为业务路由提供成员身份及同源校验。"""
    router = APIRouter()
    callback_url = httpx.URL(login.redirect_uri)
    origin = f"{callback_url.scheme}://{callback_url.netloc.decode('ascii')}"
    secure = callback_url.scheme == "https"
    cookie_prefix = "__Host-" if secure else ""
    state_cookie = f"{cookie_prefix}feishu-recruitment-state"
    session_cookie = f"{cookie_prefix}feishu-recruitment-session"
    cookie_settings = {"path": "/", "secure": secure, "httponly": True, "samesite": "lax"}
    failure_url = "/login?feishu_error=1"
    login_errors = (RecruitmentError, FeishuError, httpx.HTTPError, RedisError)

    def require_origin(request: Request) -> None:
        # 写操作只接收注册回调来源发来的请求，不以代理或 Host 请求头为准。
        if request.headers.getlist("origin") != [origin]:
            raise HTTPException(403, "请求必须来自当前招聘网站")

    def read_identity(request: Request) -> dict[str, str]:
        try:
            return login.session_identity(request.cookies.get(session_cookie, ""))
        except RecruitmentError as exc:
            raise HTTPException(401, "飞书登录已失效或招聘成员未授权") from exc

    def principal(request: Request) -> str:
        return read_identity(request)["open_id"]

    def session_principal(request: Request) -> str:
        # 候选人详情把成员表和应聘记录并行实时核权，此处只领取已登录的本人标识。
        try:
            return login.session_open_id(request.cookies.get(session_cookie, ""))
        except RecruitmentError as exc:
            raise HTTPException(401, "飞书登录已失效或招聘成员未授权") from exc

    @router.get("/auth/start")
    def start(next: str = "/") -> RedirectResponse:
        try:
            pending = login.start(browser=True)
            # 目标跟随浏览器的一次性登录凭证存入服务端，回调不接收外部传入的跳转地址。
            login.redis.set(login._key("web-return", pending["login_secret"]), _return_path(next),
                            ex=pending["expires_in"])
        except login_errors:
            return RedirectResponse(failure_url, status_code=303, headers=_HEADERS)
        response = RedirectResponse(pending["authorization_url"], status_code=303, headers=_HEADERS)
        response.set_cookie(state_cookie, pending["login_secret"], **cookie_settings,
                            max_age=pending["expires_in"])
        return response

    @router.get("/auth/callback")
    def callback(request: Request, code: str = "", state: str = "", error: str = "") -> RedirectResponse:
        session = None
        browser_secret = request.cookies.get(state_cookie, "")
        try:
            saved_return = login.redis.getdel(login._key("web-return", browser_secret)) if browser_secret else None
        except login_errors:
            saved_return = None
        if isinstance(saved_return, bytes):
            saved_return = saved_return.decode()
        return_to = _return_path(saved_return) if isinstance(saved_return, str) else "/"
        if not error and code and state and browser_secret:
            try:
                session = login.web_callback(code, state, browser_secret)
            except login_errors:
                # 取消、过期和授权失败均回到登录页，避免将飞书返回的明细传给浏览器。
                pass
        failed_return = failure_url + "&" + urlencode({"next": return_to}) if return_to != "/" else failure_url
        response = RedirectResponse(return_to if session else failed_return, status_code=303, headers=_HEADERS)
        response.delete_cookie(state_cookie, **cookie_settings)
        if session:
            response.set_cookie(session_cookie, session, **cookie_settings, max_age=login.session_ttl)
        return response

    @router.get("/auth/me")
    def me(request: Request) -> JSONResponse:
        current = read_identity(request)
        profile = {"role": current["role"]}
        if can_manage_llm is not None:
            profile["can_manage_llm"] = can_manage_llm(current["open_id"])
        if "name" in current:
            profile["name"] = current["name"]
        return JSONResponse(profile, headers=_HEADERS)

    @router.post("/auth/logout", status_code=204, dependencies=[Depends(require_origin)])
    def logout(request: Request) -> Response:
        session = request.cookies.get(session_cookie)
        if session:
            try:
                login.logout(session)
            except RecruitmentError:
                pass  # 无效会话无法撤销，仍可清理浏览器 Cookie。
        response = Response(status_code=204, headers=_HEADERS)
        response.delete_cookie(session_cookie, **cookie_settings)
        response.delete_cookie(state_cookie, **cookie_settings)
        return response

    return router, principal, require_origin, session_principal
