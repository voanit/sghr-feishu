"""兼容旧简历预览链接，核权后直接打开飞书中的简历版本记录。"""
from __future__ import annotations

from collections.abc import Callable
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import RedirectResponse
from redis.exceptions import RedisError

_RECORD_ID = r"^rec[A-Za-z0-9_-]{1,100}$"
_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "SAMEORIGIN"}


def create_attachment_preview_router(runtime, *, principal: Callable, authorize_source: Callable,
                                     tables: dict[str, str], attachments: Callable,
                                     attachment_name: Callable) -> APIRouter:
    """旧消息仍逐次核对来源权限，但不再由招聘服务器读取简历附件。"""
    router = APIRouter()

    @router.get("/resumes/{source_id}/preview/{index}")
    def preview(request: Request, source_id: str = Path(pattern=_RECORD_ID), index: int = Path(ge=0),
                scope: Literal["mine", "all"] = "mine"):
        try:
            open_id = principal(request)
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
            # 登录后回到同一来源、附件下标与范围，消息链接不包含飞书素材 token。
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/login?{urlencode({'next': target})}", status_code=303, headers=_HEADERS)

        try:
            runtime._member(open_id)
            _, resume_id, resume = authorize_source(source_id, open_id, all_resumes=scope == "all")
            files = attachments(resume)
            if index >= len(files):
                raise HTTPException(404, "飞书上没有这份简历附件")
            attachment_name(files[index], resume)
        except RedisError:
            raise HTTPException(503, "招聘授权服务暂不可用，请稍后刷新。") from None

        target = f"{runtime.base_url}?{urlencode({'table': tables['简历版本'], 'record': resume_id})}"
        return RedirectResponse(target, status_code=303, headers=_HEADERS)

    return router
