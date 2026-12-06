"""独立技能HTTP入口以伪造身份服务验证越权与入队，所有I/O离线。"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.integrations.feishu import FeishuError
from app.services.feishu_recruitment import RecruitmentError
from app.services.feishu_skill_api import create_skill_app


class Redis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, nx=False, **kwargs):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    def eval(self, script, count, marker, statekey, jobid, state):
        if marker in self.values:
            return self.values[marker]
        self.values[marker], self.values[statekey] = jobid, state
        return jobid


class Client:
    def __init__(self):
        self.connection = {"用途": "收件", "迁入启用": True, "归属确认状态": "已确认",
                           "飞书所有人": [{"id": "ou_owner"}], "允许代理人员": [], "邮箱地址": "hr@example.com"}

    def get_record(self, table, record_id):
        return {"record_id": record_id, "fields": self.connection}


class Login:
    def authenticate(self, token):
        if token not in {"owner-token", "other-token"}:
            raise RecruitmentError("未登录")
        return "ou_owner" if token == "owner-token" else "ou_other"


def app():
    runtime = SimpleNamespace(redis=Redis(), client=Client(), app_id="cli_test",
                              _member=lambda _: {"招聘角色": "招聘专员"})
    return TestClient(create_skill_app(runtime, login=Login(), tables={"邮箱连接": "tbl_mail"},
                      mailbox_connections=[{"connection_id": "rec_mail", "owner_open_id": "ou_owner"}], calendar=None)), runtime


@pytest.mark.parametrize("role", ["招聘专员", "面试官", "管理层查看"])
def test_mailbox_queue_requires_login_and_owner_and_is_idempotent(role):
    client, runtime = app()
    runtime._member = lambda _: {"招聘角色": role}
    assert client.post("/v1/mailboxes/rec_mail/pull").status_code == 401
    assert client.post("/v1/mailboxes/rec_mail/pull", headers={"Authorization": "Bearer other-token"}).status_code == 403
    headers = {"Authorization": "Bearer owner-token"}
    assert client.get("/v1/mailboxes", headers=headers).json()["items"][0]["connection_id"] == "rec_mail"
    first = client.post("/v1/mailboxes/rec_mail/pull", headers=headers).json()
    again = client.post("/v1/mailboxes/rec_mail/pull", headers=headers).json()
    assert first["job_id"] == again["job_id"]
    assert first["state"] == "queued"
    assert client.get(f"/v1/jobs/{first['job_id']}", headers={"Authorization": "Bearer other-token"}).status_code == 403
    assert client.get(f"/v1/jobs/{first['job_id']}", headers=headers).json()["state"] == "queued"
    runtime.client.connection["迁入启用"] = False
    assert client.get(f"/v1/jobs/{first['job_id']}", headers=headers).status_code == 403


def test_calendar_disabled_is_reported_not_faked():
    client, _ = app()
    response = client.post("/v1/interviews/rec_1/calendar/preview", headers={"Authorization": "Bearer owner-token"})
    assert response.status_code == 503


@pytest.mark.parametrize("role,allowed", [("招聘专员", True), ("面试官", False), ("管理层查看", False)])
def test_current_delegate_can_observe_shared_mailbox_job_without_impersonating_owner(role, allowed):
    client, runtime = app()
    runtime._member = lambda open_id: {"招聘角色": role if open_id == "ou_other" else "招聘专员"}
    owner = {"Authorization": "Bearer owner-token"}
    delegate = {"Authorization": "Bearer other-token"}
    runtime.client.connection["允许代理人员"] = [{"id": "ou_other"}]
    first = client.post("/v1/mailboxes/rec_mail/pull", headers=owner).json()
    response = client.post("/v1/mailboxes/rec_mail/pull", headers=delegate)
    if not allowed:
        assert response.status_code == 403
        assert client.get(f"/v1/jobs/{first['job_id']}", headers=delegate).status_code == 403
        return
    second = response.json()
    assert first["job_id"] == second["job_id"]
    response = client.get(f"/v1/jobs/{first['job_id']}", headers=delegate)
    assert response.status_code == 200
    assert "open_id" not in response.json()


def test_repeated_pull_reports_actual_running_state():
    client, runtime = app()
    headers = {"Authorization": "Bearer owner-token"}
    first = client.post("/v1/mailboxes/rec_mail/pull", headers=headers).json()
    import json
    key = f"feishu:mailbox:job:{first['job_id']}"
    state = json.loads(runtime.redis.get(key))
    runtime.redis.set(key, json.dumps({**state, "state": "running"}))
    second = client.post("/v1/mailboxes/rec_mail/pull", headers=headers).json()
    assert second["state"] == "running"
    assert second["job_id"] == first["job_id"]


def test_bot_entry_uses_same_mailbox_permission_and_job_state():
    client, runtime = app()
    dispatch = client.app.state.bot_command
    result = dispatch("ou_owner", "招聘邮箱")
    assert "rec_mail" in result
    assert dispatch("ou_other", "招聘邮箱") == '{"items": []}'
    result = dispatch("ou_owner", "拉取简历")
    assert '"state": "queued"' in result
    assert dispatch("ou_owner", "不是技能命令") is None


def test_candidate_results_recheck_real_access_people_after_base_filter():
    client, runtime = app()
    runtime.client.search_records = lambda *args, **kwargs: [
        {"record_id": "rec_allowed", "fields": {"姓名": "可见", "可访问人员": [{"id": "ou_owner"}]}},
        {"record_id": "rec_other", "fields": {"姓名": "不可见", "可访问人员": [{"id": "ou_other"}]}},
    ]
    # 以同一服务工厂补齐候选人表；模拟Base返回不满足过滤的记录。
    test = TestClient(create_skill_app(runtime, login=Login(), tables={"候选人": "tbl_candidates"}, mailbox_connections=[], calendar=None))
    response = test.get("/v1/candidates", headers={"Authorization": "Bearer owner-token"})
    assert [row["record_id"] for row in response.json()["items"]] == ["rec_allowed"]


@pytest.mark.parametrize("outcome,status", [("success", 200), ("rejected", 502), ("unknown", 502)])
def test_web_mutation_invalidates_read_generation_before_and_after_outcome(outcome, status):
    client, runtime = app()
    key = f"shiguang-hr:feishu:{runtime.app_id}:web-read-generation"
    runtime.redis.set(key, "previous-generation")
    during = []

    @client.app.post("/api/feishu-recruitment/test-mutation")
    def mutate():
        during.append(runtime.redis.get(key))
        if outcome != "success":
            raise FeishuError("模拟写入结果", outcome_unknown=outcome == "unknown")
        return {"ok": True}

    response = client.post("/api/feishu-recruitment/test-mutation")

    assert response.status_code == status
    assert len(during) == 1 and during[0] != "previous-generation"
    assert runtime.redis.get(key) not in {"previous-generation", during[0]}
