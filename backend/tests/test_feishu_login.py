"""飞书登录只使用伪造传输和内存状态，不连接外部身份服务。"""
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.services.feishu_login import FeishuLogin
from app.services.feishu_recruitment import RecruitmentError
from app.services.feishu_web_auth import create_web_auth


class Store:
    def __init__(self):
        self.values = {}

    def set(self, key, value, **kwargs):
        self.values[key] = value
        return True

    def get(self, key):
        return self.values.get(key)

    def getdel(self, key):
        return self.values.pop(key, None)

    def delete(self, key):
        self.values.pop(key, None)


class Runtime:
    app_id = "cli_test"
    tenant_key = "tenant_test"
    prefix = "hr_test"

    def __init__(self):
        self.redis = Store()
        self.enabled = True

    def _member(self, open_id):
        if not self.enabled or open_id != "ou_verified":
            raise RecruitmentError("成员未启用")
        return {"招聘角色": "招聘专员", "启用": True}


def login(runtime, tenant="tenant_test", *, redirect_uri="https://hr.example.com/auth/callback", **kwargs):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/open-apis/authen/v2/oauth/token":
            body = json.loads(request.content)
            assert body["client_id"] == "cli_test"
            assert body["grant_type"] == "authorization_code"
            assert body["redirect_uri"] == redirect_uri
            assert len(body["code_verifier"]) >= 43
            return httpx.Response(200, json={"code": 0, "access_token": "user-token"})
        assert request.url.path == "/open-apis/authen/v1/user_info"
        assert request.headers["Authorization"] == "Bearer user-token"
        return httpx.Response(200, json={"code": 0, "data": {
            "open_id": "ou_verified", "tenant_key": tenant, "name": "测试成员",
        }})

    return FeishuLogin(runtime, app_secret="secret-test", redirect_uri=redirect_uri,
                       transport=httpx.MockTransport(handler), **kwargs), requests


def test_login_uses_pkce_one_time_state_and_poll_then_rechecks_member():
    runtime = Runtime()
    service, requests = login(runtime)
    start = service.start()
    params = parse_qs(urlsplit(start["authorization_url"]).query)
    assert params["code_challenge_method"] == ["S256"]
    assert "secret-test" not in start["authorization_url"]
    assert service.poll(start["login_secret"]) == {"status": "waiting"}
    service.callback("verified-code", params["state"][0])
    verifier = json.loads(requests[0].content)["code_verifier"]
    import base64
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert params["code_challenge"] == [expected]
    result = service.poll(start["login_secret"])
    assert result["status"] == "authorized"
    assert service.authenticate(result["access_token"]) == "ou_verified"
    with pytest.raises(RecruitmentError):
        service.callback("verified-code", params["state"][0])
    assert len(requests) == 2
    runtime.enabled = False
    with pytest.raises(RecruitmentError):
        service.authenticate(result["access_token"])
    assert service.poll(start["login_secret"]) == {"status": "expired"}


def test_foreign_tenant_never_receives_session():
    runtime = Runtime()
    service, _ = login(runtime, tenant="another-tenant")
    start = service.start()
    state = parse_qs(urlsplit(start["authorization_url"]).query)["state"][0]
    with pytest.raises(RecruitmentError):
        service.callback("code", state)
    assert service.poll(start["login_secret"])["status"] == "denied"
    assert not any(":session:" in key for key in runtime.redis.values)


@pytest.mark.parametrize("destination", ["/", "/applications?application_id=rec_candidate",
                                        "https://external.example/", "//external.example/", "/\\external.example/", "/\nexternal"])
def test_web_login_binds_callback_to_browser_and_rechecks_member_until_logout(destination):
    runtime = Runtime()
    origin = "https://hr.example.com"
    prefix = "/api/feishu-recruitment"
    callback = f"{prefix}/auth/callback"
    service, requests = login(runtime, redirect_uri=f"{origin}:443{callback}", namespace="web")
    router, _, _, session_principal = create_web_auth(
        service, can_manage_llm=lambda open_id: open_id == "ou_verified")
    app = FastAPI()
    app.include_router(router, prefix=prefix)

    @app.get("/session-only")
    def session_only(open_id: str = Depends(session_principal)):
        return {"open_id": open_id}

    with TestClient(app, base_url=origin, follow_redirects=False) as browser:
        me = f"{prefix}/auth/me"
        logout = f"{prefix}/auth/logout"
        assert browser.get(me).status_code == 401
        start = browser.get(f"{prefix}/auth/start", params={"next": destination})
        authorization = urlsplit(start.headers["Location"])
        assert authorization.hostname == "accounts.feishu.cn"
        state = parse_qs(authorization.query)["state"][0]
        params = {"code": "verified-code", "state": state}

        with TestClient(app, base_url=origin, follow_redirects=False) as other_browser:
            assert other_browser.get(callback, params=params).headers["Location"] == "/login?feishu_error=1"
        assert not requests

        response = browser.get(callback, params=params)
        assert response.status_code == 303
        expected = destination if destination.startswith("/applications?") else "/"
        assert response.headers["Location"] == expected
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        live_cookie, = response.cookies.jar
        assert live_cookie.expires and live_cookie.expires > 0
        session = next(cookie for cookie in response.headers.get_list("Set-Cookie")
                       if cookie.startswith(f"{live_cookie.name}="))
        attrs = set(session.lower().split("; ")[1:])
        assert {"httponly", "samesite=lax", "secure"} <= attrs
        assert browser.get(me).json() == {"role": "招聘专员", "name": "测试成员", "can_manage_llm": True}
        skill_login, _ = login(runtime)
        with pytest.raises(RecruitmentError):
            skill_login.authenticate(live_cookie.value)
        assert browser.get(callback, params=params).headers["Location"] == "/login?feishu_error=1"
        assert len(requests) == 2
        browser.cookies.set("__Host-feishu-recruitment-state", "invalid")
        assert browser.get(callback, params=params).headers["Location"] == "/login?feishu_error=1"

        assert browser.post(logout, headers={"Origin": "https://other.example.com"}).status_code == 403
        assert browser.get(me).status_code == 200
        runtime.enabled = False
        assert browser.get(me).status_code == 401
        # 候选人详情只在入口领取会话身份，随后与应聘记录并行实时核验成员权限。
        assert browser.get("/session-only").json() == {"open_id": "ou_verified"}
        runtime.enabled = True
        assert browser.post(logout, headers={"Origin": origin}).status_code == 204
        assert not any(":session:" in key for key in runtime.redis.values)
        assert browser.get(me).status_code == 401
