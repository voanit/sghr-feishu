"""使用内存 Base、Redis 锁与模拟 HTTP 校验飞书版共享模型。"""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Lock
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.integrations.feishu import FeishuError
from app.services.feishu_llm import (
    SharedLLM,
    SharedLLMError,
    create_job_analyzer,
    create_llm_router,
)
from app.services.feishu_recruitment import RecruitmentError

ORIGIN = "https://hr.example.com"
URL = "/api/feishu-recruitment/llm/providers"
MODEL_KEY = "offline-fixture-api-value"
ENCRYPTION_KEY = Fernet.generate_key().decode()


class Base:
    def __init__(self):
        self.records = {}
        self.writes = 0
        self.write_timeout = False
        self.delay_visibility = False
        self.pending = None

    def search_records(self, table_id, filter=None, *, field_names):
        assert table_id == "tbl_config" and filter is None
        return [{"record_id": key, "fields": {name: fields[name] for name in field_names if name in fields}}
                for key, fields in self.records.items()]

    def create_record(self, table_id, fields):
        return self.update_record(table_id, f"rec_{len(self.records)}", fields)

    def delete_record(self, table_id, record_id):
        assert table_id == "tbl_config"
        self.writes += 1
        del self.records[record_id]

    def update_record(self, table_id, record_id, fields):
        assert table_id == "tbl_config"
        self.writes += 1
        if self.delay_visibility:
            self.pending = (record_id, dict(fields))
        else:
            self.records.setdefault(record_id, {}).update(fields)
        if self.write_timeout:
            raise FeishuError("网络异常", outcome_unknown=True)
        return {"record_id": record_id, "fields": deepcopy(self.records[record_id])}


class MemoryRedis:
    def __init__(self):
        self.data = {}
        self.locks = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, *, nx=False):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    def delete(self, key):
        self.data.pop(key, None)

    def lock(self, key, **kwargs):
        return self.locks.setdefault(key, Lease())


class Lease:
    def __init__(self):
        self.lock = Lock()

    def __enter__(self):
        self.lock.acquire()
        return self

    def __exit__(self, *args):
        self.lock.release()

    def reacquire(self):
        return self.lock.locked()


def site(handler, redis=None, base=None, *, encryption_key=ENCRYPTION_KEY):
    roles = {"ou_admin": "招聘管理员", "ou_other_admin": "招聘专员", "ou_user": "招聘专员",
             "ou_unlisted_admin": "招聘管理员"}

    def member(open_id):
        if open_id not in roles:
            raise RecruitmentError("招聘成员未启用")
        return {"招聘角色": roles[open_id]}

    runtime = SimpleNamespace(app_id="cli_test", tenant_key="test_tenant", _member=member,
                              redis=redis or MemoryRedis(), client=base or Base(), _schema=lambda *_: None)
    service = SharedLLM(runtime, table_id="tbl_config", encryption_key=encryption_key,
                        manager_open_ids={"ou_admin", "ou_other_admin"}, transport=httpx.MockTransport(handler))

    def principal(request: Request) -> str:
        return request.headers.get("x-test-member", "ou_admin")

    def require_origin(request: Request):
        if request.headers.get("origin") != ORIGIN:
            raise HTTPException(403)

    app = FastAPI()
    app.include_router(create_llm_router(service, principal, require_origin), prefix="/api/feishu-recruitment")
    return service, TestClient(app, headers={"Origin": ORIGIN}), roles


def test_shared_provider_is_encrypted_usable_by_other_members_and_preserves_key_on_edit():
    calls = []

    def provider(request):
        assert request.url == "https://api.openai.com/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {MODEL_KEY}"
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "模型已响应"}}]})

    service, client, roles = site(provider)
    body = {"name": "公司模型", "api_key": MODEL_KEY, "model": "openai/gpt-4o-mini"}
    created = client.post(URL, json=body)
    assert created.status_code == 201
    data = created.json()
    assert set(data) == {"id", "name", "base_url", "api_key_masked", "model", "is_active", "created_at", "updated_at"}
    assert MODEL_KEY not in created.text
    rows = service.runtime.client.records.values()
    assert len(rows) == 1
    fields = next(iter(rows))
    assert fields["配置名称"] == "公司模型" and fields["模型"] == "openai/gpt-4o-mini"
    assert fields["配置所有人"] == [{"id": "ou_admin"}]
    assert MODEL_KEY not in fields["API Key密文"]
    key_data = json.loads(Fernet(ENCRYPTION_KEY).decrypt(fields["API Key密文"].encode()))
    assert key_data["api_key"] == MODEL_KEY and key_data["provider_id"] == data["id"]
    assert not service.runtime.redis.data
    assert data["is_active"] is False

    path = f"{URL}/{data['id']}"
    assert client.get(URL, headers={"X-Test-Member": "ou_user"}).status_code == 403
    assert client.get(URL, headers={"X-Test-Member": "ou_unlisted_admin"}).status_code == 403
    assert client.post(f"{path}/activate", headers={"Origin": "https://other.example.com"}).status_code == 403
    assert client.post(f"{path}/activate", headers={"X-Test-Member": "ou_other_admin"}).json()["is_active"] is True
    changed = client.put(path, json={**body, "name": "招聘共用", "api_key": ""})
    assert changed.json()["name"] == "招聘共用"
    assert client.put(path, json={**body, "base_url": "https://models.example.com/v1", "api_key": ""}).status_code == 400

    messages = [{"role": "user", "content": "请返回 JSON"}]
    assert service.chat("ou_user", messages, json_mode=True) == "模型已响应"
    assert calls[-1]["model"] == "gpt-4o-mini"
    assert calls[-1]["messages"] == messages
    assert calls[-1]["response_format"] == {"type": "json_object"}
    assert client.post(f"{path}/test").json() == {"ok": True, "message": "连接成功", "sample": "模型已响应"}
    del roles["ou_user"]
    with pytest.raises(RecruitmentError):
        service.chat("ou_user", messages)
    assert len(calls) == 2


def test_job_analysis_uses_active_shared_model_and_limits_resume_text():
    calls = []

    def provider(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "job_id": "rec_android", "evidence": ["安卓开发"], "reason": "投递岗位明确",
        }, ensure_ascii=False)}}]})

    service, client, _ = site(provider)
    created = client.post(URL, json={"name": "归岗模型", "api_key": MODEL_KEY, "model": "test-model"}).json()
    client.post(f"{URL}/{created['id']}/activate")
    payload = {"filename": "安卓开发简历.pdf", "title": "安卓开发", "raw_text": "项目经历" * 6000,
               "jobs": [{"id": "rec_android", "name": "安卓开发", "category": "技术", "responsibilities": "安卓应用研发"}]}
    assert service.analyze_job("ou_user", payload)["job_id"] == "rec_android"
    assert calls[0]["response_format"] == {"type": "json_object"}
    sent = json.loads(calls[0]["messages"][1]["content"])
    assert len(sent["raw_text"]) == 18_000
    assert sent["jobs"] == payload["jobs"]


def test_job_analysis_can_propose_specific_missing_job():
    response = {
        "job_id": None,
        "new_job": {"name": "财务运营专员-资金方向", "category": ""},
        "evidence": ["财务运营专员(资金方向，秋招岗)"],
        "reason": "当前标准岗位清单缺少该具体职责",
    }

    def provider(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(
            response, ensure_ascii=False,
        )}}]})

    service, client, _ = site(provider)
    created = client.post(URL, json={"name": "归岗模型", "api_key": MODEL_KEY, "model": "test-model"}).json()
    client.post(f"{URL}/{created['id']}/activate")

    result = service.analyze_job("ou_user", {
        "filename": "【财务运营专员(资金方向，秋招岗)】张三.pdf",
        "title": "财务运营专员(资金方向，秋招岗)", "raw_text": "财务资金管理经验", "jobs": [],
    })

    assert result == response


def test_job_analysis_rejects_invalid_model_json():
    def provider(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "不是JSON"}}]})

    service, client, _ = site(provider)
    created = client.post(URL, json={"name": "归岗模型", "api_key": MODEL_KEY, "model": "test-model"}).json()
    client.post(f"{URL}/{created['id']}/activate")
    with pytest.raises(SharedLLMError, match="岗位分析未返回有效JSON"):
        service.analyze_job("ou_user", {"filename": "cv.pdf", "title": "", "raw_text": "", "jobs": []})


def test_provider_quota_error_is_reported_without_exposing_response():
    def provider(request):
        return httpx.Response(403, json={"error": {"code": "insufficient_user_quota", "message": MODEL_KEY}})

    service, client, _ = site(provider)
    created = client.post(URL, json={"name": "归岗模型", "api_key": MODEL_KEY, "model": "test-model"}).json()
    client.post(f"{URL}/{created['id']}/activate")
    result = client.post(f"{URL}/{created['id']}/test").json()
    assert result["ok"] is False and "额度不足" in result["message"]
    assert MODEL_KEY not in json.dumps(result)


def test_job_analyzer_closes_model_client_when_analysis_fails(monkeypatch):
    events = []

    class FailingLLM:
        def __init__(self, runtime, *, table_id, encryption_key):
            events.append(("init", runtime, table_id, encryption_key))

        def analyze_job(self, open_id, payload):
            events.append(("analyze", open_id, payload))
            raise SharedLLMError("模型账户额度不足")

        def close(self):
            events.append(("close",))

    monkeypatch.setattr("app.services.feishu_llm.SharedLLM", FailingLLM)
    runtime = SimpleNamespace()
    analyzer = create_job_analyzer(
        runtime, table_id="tbl_llm", owner_id="ou_owner",
        encryption_key_reader=lambda: "encrypted-key",
    )

    with pytest.raises(SharedLLMError, match="额度不足"):
        analyzer({"title": "模糊岗位"})

    assert events == [
        ("init", runtime, "tbl_llm", "encrypted-key"),
        ("analyze", "ou_owner", {"title": "模糊岗位"}),
        ("close",),
    ]


def test_concurrent_activation_leaves_one_shared_provider_and_preserves_inactive_entries():
    def provider(_request):
        pytest.fail("修改配置时不可请求供应商")

    first, client1, _ = site(provider)
    second, client2, _ = site(provider, first.runtime.redis, first.runtime.client)
    payload = {"name": "共享模型", "api_key": MODEL_KEY, "model": "provider/model"}
    entries = [client.post(URL, json=payload).json()["id"] for client in (client1, client2)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        actions = [pool.submit(service.activate, item) for service, item in zip((first, second), entries, strict=True)]
        for action in actions:
            action.result()

    providers = client2.get(URL).json()
    assert {item["id"] for item in providers} == set(entries)
    assert sum(item["is_active"] for item in providers) == 1
    active = next(item for item in providers if item["is_active"])
    assert client1.delete(f"{URL}/{active['id']}").status_code == 400
    assert len(first.runtime.client.records) == 3


def test_provider_errors_and_invalid_forms_do_not_expose_submitted_key():
    def provider(request):
        assert request.url == "https://models.example.com/v1/chat/completions"
        assert json.loads(request.content)["model"] == "my-namespace/model"
        return httpx.Response(401, json={"error": {"message": MODEL_KEY}})

    _, client, _ = site(provider)
    payload = {"name": "机构模型", "api_key": MODEL_KEY, "model": "my-namespace/model",
               "base_url": "https://models.example.com/v1/"}
    invalid = client.post(URL, json={**payload, "api_key": [MODEL_KEY]})
    assert invalid.status_code == 422 and MODEL_KEY not in invalid.text
    data = client.post(URL, json=payload).json()
    tested = client.post(f"{URL}/{data['id']}/test")
    assert tested.json()["ok"] is False
    assert MODEL_KEY not in tested.text


def test_migrated_rows_preserve_identity_and_unknown_create_never_repeats_write():
    def provider(_request):
        pytest.fail("迁移配置时不可请求供应商")

    service, client, _ = site(provider)
    base = service.runtime.client
    base.records["rec_migrated"] = {
        "旧配置编号": "old-provider-id", "配置名称": "旧模型", "接入地址": "https://models.example.com/v1",
        "模型": "custom/test", "创建时间": 1792000000000, "更新时间": 1793000000000,
        "原系统启用": True,
        "API Key密文": service._encode_key("old-provider-id", MODEL_KEY),
    }
    migrated = client.get(URL).json()
    assert migrated[0]["id"] == "old-provider-id" and migrated[0]["name"] == "旧模型"
    assert migrated[0]["is_active"] is False
    assert service.is_configured() is False
    assert client.post(f"{URL}/old-provider-id/activate").status_code == 200
    assert service.is_configured() is True
    prior_writes = base.writes
    base.write_timeout = base.delay_visibility = True
    for _ in range(2):
        result = client.post(URL, json={"name": "新模型", "api_key": MODEL_KEY, "model": "custom/new"})
        assert result.status_code == 409
    assert base.writes == prior_writes + 1
    record_id, fields = base.pending
    base.records[record_id] = fields
    recovered_id = fields["旧配置编号"]
    assert client.put(f"{URL}/{recovered_id}", json={"name": "新模型", "model": "custom/new"}).status_code == 200
    assert base.writes == prior_writes + 1
    assert len(client.get(URL).json()) == 2
    disabled, _, _ = site(provider, service.runtime.redis, base, encryption_key=None)
    assert disabled.is_configured() is False
    with pytest.raises(SharedLLMError, match="FEISHU_LLM_ENCRYPTION_KEY"):
        disabled.list_providers()
