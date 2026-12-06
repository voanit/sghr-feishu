import io
import zipfile
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.integrations.feishu import FeishuError
from app.services.feishu_attachment_preview import create_attachment_preview_router
from app.services.feishu_web_resumes import _attachment_name, _attachments


def preview_site(*, data=b"%PDF-1.7\nexample", name="张三.pdf", mime="application/pdf", denied=False, download_error=None):
    calls = []

    def principal(request: Request):
        if request.cookies.get("session") != "valid":
            raise HTTPException(401, "登录失效")
        return "ou_owner"

    def authorize_source(source_id, open_id, *, all_resumes):
        calls.append((source_id, open_id, all_resumes))
        if denied:
            raise HTTPException(404, "该投递不属于所选收件范围")
        return {}, "rec_resume", {"简历附件": [{"file_token": "asset1", "name": name, "type": mime}]}

    def download(token, **kwargs):
        calls.append((token, kwargs))
        if download_error:
            raise download_error
        return data

    runtime = SimpleNamespace(
        _member=lambda open_id: calls.append(("member", open_id)),
        _schema=lambda *_: {"简历附件": {"field_id": "fld_file"}},
        client=SimpleNamespace(download_bitable_file=download),
    )
    app = FastAPI()
    app.include_router(create_attachment_preview_router(runtime, principal=principal,
        authorize_source=authorize_source, tables={"简历版本": "tbl_resumes"},
        attachments=_attachments, attachment_name=_attachment_name), prefix="/api/feishu-recruitment")
    return TestClient(app, cookies={"session": "valid"}, follow_redirects=False), calls


def docx_bytes(text):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
    return stream.getvalue()


def test_session_expiry_returns_to_exact_preview_after_login():
    client, calls = preview_site()
    client.cookies.clear()
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0?scope=all")
    assert response.status_code == 303
    target = urlsplit(response.headers["location"])
    assert target.path == "/login"
    assert parse_qs(target.query)["next"] == ["/api/feishu-recruitment/resumes/rec_source/preview/0?scope=all"]
    assert "no-store" in response.headers["cache-control"]
    assert calls == []


def test_authorized_pdf_is_inline_and_downloads_only_scoped_current_attachment():
    client, calls = preview_site()
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0?scope=all")
    assert response.status_code == 200
    assert response.content.startswith(b"%PDF-")
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"].startswith("inline;")
    assert "filename*=UTF-8''" in response.headers["content-disposition"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in response.headers["cache-control"]
    assert calls == [("member", "ou_owner"), ("rec_source", "ou_owner", True),
                     ("asset1", {"table_id": "tbl_resumes", "field_id": "fld_file", "record_id": "rec_resume"})]
    assert b"asset1" not in response.content


@pytest.mark.parametrize("scope", ["mine", "all"])
def test_unauthorized_source_stops_before_attachment_download(scope):
    client, calls = preview_site(denied=True)
    response = client.get(f"/api/feishu-recruitment/resumes/rec_source/preview/0?scope={scope}")
    assert response.status_code == 404
    assert calls == [("member", "ou_owner"), ("rec_source", "ou_owner", scope == "all")]


def test_out_of_range_attachment_does_not_download():
    client, calls = preview_site()
    assert client.get("/api/feishu-recruitment/resumes/rec_source/preview/4").status_code == 404
    assert len(calls) == 2


def test_pdf_filename_with_other_bytes_is_never_rendered_as_pdf():
    client, _ = preview_site(data=b"<script>alert('x')</script>")
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0")
    assert response.status_code == 415
    assert "application/pdf" not in response.headers["content-type"]
    assert "文件内容与 PDF 格式不符" in response.text
    assert "<script>" not in response.text


def test_docx_renders_escaped_text_and_scoped_original_download_link():
    client, _ = preview_site(data=docx_bytes("张三 &lt;script&gt;alert(1)&lt;/script&gt;"), name="张三.docx",
                           mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0?scope=all")
    assert response.status_code == 200
    assert "张三 &lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<script>" not in response.text
    assert "正文预览" in response.text
    assert '/api/feishu-recruitment/resumes/rec_source/attachments/0?scope=all' in response.text
    assert response.headers["content-security-policy"].startswith("default-src 'none'")
    assert "asset1" not in response.text


def test_text_preview_decodes_existing_supported_chinese_encoding():
    client, _ = preview_site(data="张三\nJava 开发".encode("gb18030"), name="简历.txt", mime="text/plain")
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == "张三\nJava 开发"


@pytest.mark.parametrize("data", [b"invalid zip", docx_bytes("")])
def test_unreadable_docx_returns_an_actionable_page(data):
    client, _ = preview_site(data=data, name="简历.docx", mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0")
    assert response.status_code == 415
    assert "下载原件" in response.text
    assert "无法提取" in response.text


def test_attachment_access_error_is_readable_without_exposing_token():
    client, _ = preview_site(download_error=FeishuError("读取飞书简历附件失败，请核对飞书附件访问权限"))
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0")
    assert response.status_code == 502
    assert "读取飞书简历附件失败" in response.text
    assert "asset1" not in response.text


@pytest.mark.parametrize("path", ["rec_source/preview/-1", "invalid/preview/0", "rec_source/preview/0?scope=other"])
def test_invalid_preview_target_never_reads_attachment(path):
    client, calls = preview_site()
    assert client.get(f"/api/feishu-recruitment/resumes/{path}").status_code == 422
    assert calls == []


def test_docx_entity_definitions_are_not_resolved():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("word/document.xml", '<!DOCTYPE document [<!ENTITY value "injected">]>'
                         '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         '<w:body><w:p><w:r><w:t>&value;</w:t></w:r></w:p></w:body></w:document>')
    client, _ = preview_site(data=stream.getvalue(), name="简历.docx", mime="application/octet-stream")
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0")
    assert response.status_code == 415
    assert "injected" not in response.text
