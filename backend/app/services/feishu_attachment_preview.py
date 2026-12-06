"""简历卡片的稳定预览入口，原件读取始终沿用来源邮箱和当前登录身份授权。"""
from __future__ import annotations

import html
import io
import zipfile
from collections.abc import Callable
from pathlib import PurePath
from typing import Literal
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from redis.exceptions import RedisError

from app.integrations.feishu import FeishuError
from app.services.feishu_recruitment import RecruitmentError
from app.services.resume_parser import _extract_docx, _extract_txt

_RECORD_ID = r"^rec[A-Za-z0-9_-]{1,100}$"
_MAX_DOCX_XML_BYTES = 20 * 1024 * 1024
_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "SAMEORIGIN"}


def _page(title: str, text: str, *, download_url: str = "", status: int = 200) -> HTMLResponse:
    download = (f'<a href="{html.escape(download_url, quote=True)}">下载原件</a>' if download_url else "")
    body = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{margin:0;background:#f5f6f8;color:#202328;font-family:system-ui,sans-serif}}
main{{max-width:860px;margin:32px auto;padding:28px;background:white;border-radius:16px}}
header{{display:flex;gap:20px;align-items:center;justify-content:space-between;flex-wrap:wrap}}
h1{{font-size:20px;overflow-wrap:anywhere}}a{{color:#2458c7}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:15px/1.8 system-ui,sans-serif}}
@media(max-width:600px){{main{{margin:0;padding:20px;border-radius:0}}}}</style></head>
<body><main><header><h1>{html.escape(title)}</h1>{download}</header><pre>{html.escape(text)}</pre></main></body></html>"""
    return HTMLResponse(body, status_code=status, headers={**_HEADERS, "Content-Security-Policy":
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"})


def _docx_text(data: bytes) -> str:
    # 复用采集时的正文提取前，限制压缩包实际展开量并拒绝外部实体定义。
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            parts = [item for item in archive.infolist() if item.filename == "word/document.xml"
                     or item.filename.startswith(("word/header", "word/footer")) and item.filename.endswith(".xml")]
            if not any(item.filename == "word/document.xml" for item in parts):
                return ""
            if sum(item.file_size for item in parts) > _MAX_DOCX_XML_BYTES:
                return ""
            for part in parts:
                xml = archive.read(part).upper()
                if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
                    return ""
        return _extract_docx(data)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError, RuntimeError):
        return ""


def create_attachment_preview_router(runtime, *, principal: Callable, authorize_source: Callable,
                                     tables: dict[str, str], attachments: Callable,
                                     attachment_name: Callable) -> APIRouter:
    """由主简历路由注入授权与附件索引规则，避免预览和下载选择到不同附件。"""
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
            file = files[index]
            name = attachment_name(file, resume)
            field = runtime._schema(tables["简历版本"], {"简历附件": 17})["简历附件"]["field_id"]
            data = runtime.client.download_bitable_file(file["file_token"], table_id=tables["简历版本"],
                                                       field_id=field, record_id=resume_id)
        except HTTPException as exc:
            return _page("简历暂时无法预览", str(exc.detail), status=exc.status_code)
        except FeishuError as exc:
            return _page("简历暂时无法预览", str(exc), status=502)
        except RecruitmentError as exc:
            return _page("简历暂时无法预览", str(exc), status=403)
        except RedisError:
            return _page("简历暂时无法预览", "招聘授权服务暂不可用，请稍后刷新。", status=503)

        disposition = f"inline; filename=\"resume\"; filename*=UTF-8''{quote(name, safe='')}"
        headers = {**_HEADERS, "Content-Disposition": disposition}
        download_url = f"/api/feishu-recruitment/resumes/{source_id}/attachments/{index}?{urlencode({'scope': scope})}"
        extension = PurePath(name).suffix.lower()
        # PDF 以真实文件头确认类型，避免伪装文件以内嵌内容执行。
        if data.startswith(b"%PDF-"):
            return Response(data, media_type="application/pdf", headers=headers)
        if extension == ".pdf" or file.get("type") == "application/pdf":
            return _page(name, "文件内容与 PDF 格式不符，请下载原件核对。", download_url=download_url, status=415)
        if extension == ".txt" or file.get("type") == "text/plain":
            return Response(_extract_txt(data), media_type="text/plain", headers=headers)
        if extension == ".docx":
            text = _docx_text(data)
            if text.strip():
                return _page(f"{name} · 正文预览", text, download_url=download_url)
            return _page(name, "无法提取这份 Word 简历的正文，请下载原件查看。", download_url=download_url, status=415)
        return _page(name, "这份附件格式暂不支持在线预览，请下载原件查看。", download_url=download_url, status=415)

    return router
