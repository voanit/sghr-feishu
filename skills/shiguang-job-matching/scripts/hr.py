"""招聘技能标准库客户端；令牌只保存在本机受限文件，不打印到Agent会话。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
import time
import webbrowser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main():
    parser = argparse.ArgumentParser(description="拾光招聘技能客户端")
    parser.add_argument("command", choices=["login", "logout", "me", "tasks", "complete", "mailboxes", "pull", "job", "candidates", "positions", "templates", "overview", "calendar-preview", "calendar-confirm"])
    parser.add_argument("--base-url", default=os.environ.get("SHIGUANG_HR_API_URL"))
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--id")
    parser.add_argument("--result")
    parser.add_argument("--note")
    parser.add_argument("--request-id")
    args = parser.parse_args()
    if not args.base_url:
        parser.error("请配置 SHIGUANG_HR_API_URL 为企业招聘技能服务地址")
    base = args.base_url.rstrip("/")
    target = urlsplit(base)
    if (not target.hostname or target.username or target.query or target.fragment
            or not (target.scheme == "https" or (target.scheme == "http" and target.hostname in {"localhost", "127.0.0.1"}))):
        parser.error("服务地址须为HTTPS或本机回环地址")
    directory = Path(os.environ.get("SHIGUANG_HR_SESSION_DIR", Path.home() / ".config/shiguang-recruitment"))
    if directory.is_symlink():
        raise RuntimeError("会话目录不能为符号链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    session_path = directory / (hashlib.sha256(base.encode()).hexdigest()[:24] + ".json")
    opener = build_opener(ProxyHandler({}), NoRedirect())

    def call(method, path, body=None, authenticated=True):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            if session_path.is_symlink():
                raise RuntimeError("会话文件不能为符号链接")
            try:
                saved = json.loads(session_path.read_text())
            except (OSError, ValueError):
                raise RuntimeError("请先执行 login 进行本人飞书登录") from None
            headers["Authorization"] = f"Bearer {saved['access_token']}"
        request = Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                          headers=headers, method=method)
        try:
            with opener.open(request, timeout=35) as response:
                return json.load(response)
        except HTTPError as exc:
            raise RuntimeError(f"招聘服务返回HTTP {exc.code}；401请重新登录，403请核对本人授权，409请核对原记录") from None
        except (URLError, TimeoutError):
            raise RuntimeError("招聘服务连接未完成；写操作结果未知时请查询原任务，不要换编号重试") from None

    if args.command == "login":
        started = call("POST", "/auth/start", {}, False)
        print(json.dumps({"status": "waiting", "authorization_url": started["authorization_url"]}, ensure_ascii=False), flush=True)
        if not args.no_browser:
            webbrowser.open(started["authorization_url"])
        for _ in range(300):
            time.sleep(2)
            result = call("POST", "/auth/poll", {"login_secret": started["login_secret"]}, False)
            if result["status"] == "waiting":
                continue
            if result["status"] != "authorized":
                raise RuntimeError("飞书登录未完成或已过期，请重新执行login")
            descriptor = os.open(session_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w") as file:
                json.dump({"access_token": result["access_token"]}, file)
            session_path.chmod(0o600)
            print(json.dumps({"status": "authorized", "identity": result["identity"]}, ensure_ascii=False))
            return
        raise RuntimeError("等待飞书登录超时，请重新执行login")
    if args.command == "logout":
        result = call("POST", "/auth/logout", {})
        session_path.unlink(missing_ok=True)
    elif args.command == "complete":
        if not all([args.id, args.result, args.note]):
            parser.error("complete需要--id任务编号 --result处理结果 --note说明")
        request_id = args.request_id or secrets.token_hex(16)
        print(json.dumps({"request_id": request_id, "status": "submitting"}), flush=True)
        result = call("POST", "/v1/tasks/complete", {"number": args.id, "result": args.result,
                                                     "note": args.note, "request_id": request_id})
    elif args.command in {"pull", "job", "calendar-preview", "calendar-confirm"}:
        if not args.id:
            parser.error("该命令需要--id真实记录/操作编号")
        identifier = quote(args.id, safe="")
        if args.command == "pull":
            result = call("POST", f"/v1/mailboxes/{identifier}/pull", {})
        elif args.command == "job":
            result = call("GET", f"/v1/jobs/{identifier}")
        elif args.command == "calendar-preview":
            result = call("POST", f"/v1/interviews/{identifier}/calendar/preview", {})
        else:
            result = call("POST", "/v1/calendar/confirm", {"confirmation_id": args.id})
    else:
        result = call("GET", f"/v1/{args.command}")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, KeyboardInterrupt) as exc:
        print(str(exc) or "操作已中止", file=sys.stderr)
        raise SystemExit(1)
