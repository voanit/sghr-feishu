"""标准库技能客户端的离线会话边界，不启动浏览器或真实HTTP服务。"""
import importlib.util
import json
import sys
from pathlib import Path

SCRIPT = Path(__file__).parents[2] / "skills/shiguang-recruitment/scripts/hr.py"


def module():
    spec = importlib.util.spec_from_file_location("recruitment_skill_client_test", SCRIPT)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        import io
        return io.StringIO(json.dumps(self.payload))

    def __exit__(self, *args):
        pass


def test_offline_login_saves_private_session_and_never_prints_token(tmp_path, monkeypatch, capsys):
    client = module()
    requests = []
    responses = [
        {"authorization_url": "https://accounts.feishu.cn/authorize?state=public-state", "login_secret": "private-poll-secret"},
        {"status": "authorized", "access_token": "private-session-token", "identity": {"role": "招聘专员"}},
    ]

    class Opener:
        def open(self, request, **kwargs):
            requests.append(request)
            return Response(responses.pop(0))

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    monkeypatch.setattr(client.webbrowser, "open", lambda _: (_ for _ in ()).throw(AssertionError("browser opened")))
    monkeypatch.setenv("SHIGUANG_HR_SESSION_DIR", str(tmp_path / "session"))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "login", "--base-url", "https://hr.example.com", "--no-browser"])
    client.main()
    text = capsys.readouterr().out
    assert "private-session-token" not in text and "private-poll-secret" not in text
    path = next((tmp_path / "session").glob("*.json"))
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["access_token"] == "private-session-token"
    assert requests[1].full_url == "https://hr.example.com/auth/poll"
    assert "Authorization" not in requests[1].headers
