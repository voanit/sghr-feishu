from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.services.feishu_attachment_preview import create_attachment_preview_router
from app.services.feishu_web_resumes import _attachment_name, _attachments


def preview_site(*, denied=False, has_attachment=True):
    calls = []

    def principal(request: Request):
        if request.cookies.get("session") != "valid":
            raise HTTPException(401, "登录失效")
        return "ou_owner"

    def authorize_source(source_id, open_id, *, all_resumes):
        calls.append((source_id, open_id, all_resumes))
        if denied:
            raise HTTPException(404, "该投递不属于所选收件范围")
        files = ([{"file_token": "asset1", "name": "张三.pdf", "type": "application/pdf"}]
                 if has_attachment else [])
        return {}, "rec_resume", {"简历附件": files}

    runtime = SimpleNamespace(
        base_url="https://team.feishu.cn/wiki/recruitment",
        _member=lambda open_id: calls.append(("member", open_id)),
    )
    app = FastAPI()
    app.include_router(create_attachment_preview_router(runtime, principal=principal,
        authorize_source=authorize_source, tables={"简历版本": "tbl_resumes"},
        attachments=_attachments, attachment_name=_attachment_name), prefix="/api/feishu-recruitment")
    return TestClient(app, cookies={"session": "valid"}, follow_redirects=False), calls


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


def test_authorized_old_preview_redirects_to_feishu_record_without_reading_attachment_bytes():
    client, calls = preview_site()
    response = client.get("/api/feishu-recruitment/resumes/rec_source/preview/0?scope=all")
    assert response.status_code == 303
    target = urlsplit(response.headers["location"])
    assert target.scheme == "https" and target.netloc == "team.feishu.cn"
    assert parse_qs(target.query) == {"table": ["tbl_resumes"], "record": ["rec_resume"]}
    assert "asset1" not in response.headers["location"]
    assert calls == [("member", "ou_owner"), ("rec_source", "ou_owner", True)]


@pytest.mark.parametrize("scope", ["mine", "all"])
def test_unauthorized_source_stops_before_feishu_redirect(scope):
    client, calls = preview_site(denied=True)
    response = client.get(f"/api/feishu-recruitment/resumes/rec_source/preview/0?scope={scope}")
    assert response.status_code == 404
    assert calls == [("member", "ou_owner"), ("rec_source", "ou_owner", scope == "all")]


def test_missing_attachment_does_not_redirect():
    client, calls = preview_site(has_attachment=False)
    assert client.get("/api/feishu-recruitment/resumes/rec_source/preview/0").status_code == 404
    assert calls == [("member", "ou_owner"), ("rec_source", "ou_owner", False)]


@pytest.mark.parametrize("path", ["rec_source/preview/-1", "invalid/preview/0", "rec_source/preview/0?scope=other"])
def test_invalid_preview_target_never_reads_resume(path):
    client, calls = preview_site()
    assert client.get(f"/api/feishu-recruitment/resumes/{path}").status_code == 422
    assert calls == []
