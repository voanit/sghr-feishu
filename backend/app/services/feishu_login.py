"""招聘技能与网站共用的飞书授权和会话校验。"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from urllib.parse import urlencode, urlsplit

import httpx

from app.services.feishu_recruitment import RecruitmentError


class FeishuLogin:
    session_ttl = 8 * 60 * 60

    def __init__(self, runtime, *, app_secret: str, redirect_uri: str,
                 namespace: str = "login",
                 transport: httpx.BaseTransport | None = None) -> None:
        target = urlsplit(redirect_uri)
        if (not app_secret or not target.hostname or target.query or target.fragment
                or not (target.scheme == "https" or
                        (target.scheme == "http" and target.hostname in {"127.0.0.1", "localhost"}))):
            raise RecruitmentError("飞书登录回调需为受控 HTTPS 地址或本机回环地址")
        self.runtime, self.redis = runtime, runtime.redis
        self.app_secret, self.redirect_uri = app_secret, redirect_uri
        self.prefix = f"{runtime.prefix}:{namespace}"
        self.http = httpx.Client(timeout=15, transport=transport, follow_redirects=False, trust_env=False)

    def close(self) -> None:
        self.http.close()

    def _key(self, kind: str, value: str) -> str:
        if not isinstance(value, str) or not 20 <= len(value) <= 256:
            raise RecruitmentError("登录凭证无效或已过期")
        return f"{self.prefix}:{kind}:{hashlib.sha256(value.encode()).hexdigest()}"

    def start(self, *, browser: bool = False) -> dict:
        state, login_secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        pending = {"verifier": verifier}
        if browser:
            # 回调需同时持有飞书返回的 state 和发起登录的浏览器 Cookie，才能消费授权请求。
            state_key = self._key("web-state", f"{state}:{login_secret}")
        else:
            state_key = self._key("state", state)
            pending["login_key"] = self._key("poll", login_secret)
            self.redis.set(pending["login_key"], json.dumps({"status": "waiting"}), ex=600)
        self.redis.set(state_key, json.dumps(pending), ex=600)
        query = urlencode({"client_id": self.runtime.app_id, "response_type": "code",
                           "redirect_uri": self.redirect_uri, "scope": "auth:user.id:read", "state": state,
                           "code_challenge": challenge, "code_challenge_method": "S256"})
        return {"authorization_url": f"https://accounts.feishu.cn/open-apis/authen/v1/authorize?{query}",
                "login_secret": login_secret, "expires_in": 600}

    @staticmethod
    def _payload(response: httpx.Response) -> dict:
        if not response.is_success:
            raise RecruitmentError("飞书登录服务暂不可用，请重新登录")
        try:
            value = response.json()
        except ValueError:
            raise RecruitmentError("飞书登录响应无效") from None
        if not isinstance(value, dict) or value.get("code") != 0:
            raise RecruitmentError("飞书登录未获授权")
        return value

    def _consume_state(self, state_key: str) -> dict:
        # 原子领取待处理状态，避免重复回调触发第二次授权码交换。
        raw = self.redis.getdel(state_key)
        if raw is None:
            raise RecruitmentError("登录请求已过期或已使用，请重新登录")
        return json.loads(raw)

    def _exchange_identity(self, code: str, verifier: str) -> dict:
        if not isinstance(code, str) or not code or len(code) > 4096:
            raise RecruitmentError("飞书未返回有效授权码")
        payload = self._payload(self.http.post(
            "https://open.feishu.cn/open-apis/authen/v2/oauth/token",
            json={"grant_type": "authorization_code", "client_id": self.runtime.app_id,
                  "client_secret": self.app_secret, "code": code, "redirect_uri": self.redirect_uri,
                  "code_verifier": verifier},
        ))
        # 仅通过飞书本人凭证查验身份；站点和技能会话都由本服务生成。
        user_token = payload.get("access_token")
        if not isinstance(user_token, str) or not user_token:
            raise RecruitmentError("飞书未返回有效用户身份")
        identity = self._payload(self.http.get(
            "https://open.feishu.cn/open-apis/authen/v1/user_info",
            headers={"Authorization": f"Bearer {user_token}"},
        )).get("data")
        if (not isinstance(identity, dict) or identity.get("tenant_key") != self.runtime.tenant_key
                or not isinstance(identity.get("open_id"), str) or not identity["open_id"].startswith("ou_")):
            raise RecruitmentError("飞书身份不属于当前招聘企业")
        return identity

    def _new_session(self, open_id: str, *, name: str | None = None) -> str:
        session = secrets.token_urlsafe(40)
        data = {"open_id": open_id}
        if isinstance(name, str) and name.strip():
            data["name"] = name.strip()
        self.redis.set(self._key("session", session), json.dumps(data), ex=self.session_ttl)
        return session

    def callback(self, code: str, state: str) -> None:
        pending = self._consume_state(self._key("state", state))
        try:
            open_id = self._exchange_identity(code, pending["verifier"])["open_id"]
            member = self.runtime._member(open_id)
            session = self._new_session(open_id)
            result = {"status": "authorized", "access_token": session, "expires_in": self.session_ttl,
                      "identity": {"open_id": open_id, "tenant_key": self.runtime.tenant_key,
                                   "role": member["招聘角色"]}}
            self.redis.set(pending["login_key"], json.dumps(result, ensure_ascii=False), ex=120)
        except (RecruitmentError, httpx.HTTPError):
            self.redis.set(pending["login_key"], json.dumps({"status": "denied"}), ex=120)
            raise RecruitmentError("飞书登录未完成，请核对企业与招聘成员授权后重试") from None

    def web_callback(self, code: str, state: str, browser_secret: str) -> str:
        pending = self._consume_state(self._key("web-state", f"{state}:{browser_secret}"))
        identity = self._exchange_identity(code, pending["verifier"])
        open_id = identity["open_id"]
        self.runtime._member(open_id)
        return self._new_session(open_id, name=identity.get("name"))

    def poll(self, login_secret: str) -> dict:
        key = self._key("poll", login_secret)
        raw = self.redis.get(key)
        if raw is None:
            return {"status": "expired"}
        value = json.loads(raw)
        if value["status"] == "waiting":
            return value
        # 成功结果包含会话凭证，领取后删除，不能再次读取。
        claimed = self.redis.getdel(key)
        return json.loads(claimed) if claimed is not None else {"status": "expired"}

    def session_open_id(self, session: str) -> str:
        """只核对网站会话；业务入口仍须在返回数据前实时核验成员权限。"""
        raw = self.redis.get(self._key("session", session))
        if raw is None:
            raise RecruitmentError("登录已过期，请重新进行飞书登录")
        identity = json.loads(raw)
        if (not isinstance(identity, dict) or not isinstance(identity.get("open_id"), str)
                or not identity["open_id"].startswith("ou_")):
            raise RecruitmentError("登录凭证无效或已过期")
        return identity["open_id"]

    def session_identity(self, session: str) -> dict[str, str]:
        """实时核对成员状态与角色，账号停用后旧会话也不能访问。"""
        raw = self.redis.get(self._key("session", session))
        if raw is None:
            raise RecruitmentError("登录已过期，请重新进行飞书登录")
        identity = json.loads(raw)
        if (not isinstance(identity, dict) or not isinstance(identity.get("open_id"), str)
                or not identity["open_id"].startswith("ou_")):
            raise RecruitmentError("登录凭证无效或已过期")
        open_id = identity["open_id"]
        member = self.runtime._member(open_id)
        return {**identity, "role": member["招聘角色"]}

    def authenticate(self, session: str) -> str:
        return self.session_identity(session)["open_id"]

    def logout(self, session: str) -> None:
        self.redis.delete(self._key("session", session))
