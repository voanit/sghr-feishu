"""飞书协议定向验证：只走 MockTransport，不连接飞书、业务库或真实凭据。"""
from __future__ import annotations

import json
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from email.parser import BytesParser
from email.policy import default

import httpx
import pytest

from app.integrations.feishu import FeishuClient, FeishuError
from app.integrations.feishu import client as feishu_client

_AUTH_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
_TABLE_PATH = "/open-apis/bitable/v1/apps/base_test/tables/tbl_test"


def _token_response(token: str = "tenant-test-token", expire: int = 7200) -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "tenant_access_token": token, "expire": expire})


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "data": data})


def test_fields_and_search_follow_real_pagination_without_changing_person_ids() -> None:
    requests: list[httpx.Request] = []
    member = {"id": "ou_verified", "name": "已验证成员"}
    filter = {"conjunction": "and", "conditions": [{"field_name": "成员", "operator": "is", "value": ["ou_verified"]}]}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.scheme == "https" and request.url.host == "open.feishu.cn"
        if request.url.path == _AUTH_PATH:
            assert request.method == "POST"
            assert json.loads(request.content) == {"app_id": "cli_test", "app_secret": "secret-test"}
            assert "authorization" not in request.headers
            return _token_response()
        assert request.headers["authorization"] == "Bearer tenant-test-token"
        if request.url.path == f"{_TABLE_PATH}/fields":
            assert request.method == "GET"
            assert request.url.params["page_size"] == "100"
            assert "user_id_type" not in request.url.params
            if "page_token" not in request.url.params:
                return _ok({"items": [{"field_id": "fld_member", "field_name": "成员", "type": 11}], "has_more": True, "page_token": "fields-next"})
            assert request.url.params["page_token"] == "fields-next"
            return _ok({"items": [{"field_id": "fld_enabled", "field_name": "启用", "type": 7}], "has_more": False})
        assert request.url.path == f"{_TABLE_PATH}/records/search"
        assert request.method == "POST"
        assert request.url.params["user_id_type"] == "open_id"
        assert request.url.params["page_size"] == "2"
        assert json.loads(request.content) == {"filter": filter, "field_names": ["成员", "启用"]}
        if "page_token" not in request.url.params:
            return _ok({"items": [{"record_id": "rec_first", "fields": {"成员": [member], "启用": True}}], "has_more": True, "page_token": "records-next"})
        assert request.url.params["page_token"] == "records-next"
        return _ok({"items": [{"record_id": "rec_second", "fields": {"成员": [member], "启用": False}}], "has_more": False})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        assert [field["field_id"] for field in client.list_fields("tbl_test")] == ["fld_member", "fld_enabled"]
        records = client.search_records("tbl_test", filter, page_size=2, field_names=["成员", "启用"])
    assert [record["record_id"] for record in records] == ["rec_first", "rec_second"]
    assert records[0]["fields"]["成员"] == [member]
    assert len([request for request in requests if request.url.path == _AUTH_PATH]) == 1


def test_token_expiry_refreshes_once_for_concurrent_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(feishu_client.time, "monotonic", lambda: now[0])
    auth_requests: list[httpx.Request] = []
    gate = threading.Barrier(4)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            auth_requests.append(request)
            return _token_response(f"token-{len(auth_requests)}", expire=100)
        assert request.headers["authorization"] == f"Bearer token-{len(auth_requests)}"
        return _ok({"items": [], "has_more": False})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        client.list_fields("tbl_test")
        now[0] = 191.0

        def read() -> list[dict]:
            gate.wait(timeout=3)
            return client.list_fields("tbl_test")

        with ThreadPoolExecutor(max_workers=4) as executor:
            assert list(executor.map(lambda _: read(), range(4))) == [[], [], [], []]
    assert len(auth_requests) == 2


def test_record_mutations_readback_and_reply_use_official_payloads() -> None:
    requests: list[httpx.Request] = []
    fields = {"状态": "已完成", "执行人": [{"id": "ou_verified"}]}
    record = {"record_id": "rec_test", "fields": {**fields, "关联应聘": {"link_record_ids": ["rec_application"]}}}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == _AUTH_PATH:
            return _token_response()
        if request.url.path == "/open-apis/im/v1/messages/om_inbound/reply":
            assert request.method == "POST"
            body = json.loads(request.content)
            assert body == {"msg_type": "text", "content": json.dumps({"text": "招聘待办已完成"}, ensure_ascii=False), "uuid": "stable-event-id"}
            return _ok({"message_id": "om_reply", "parent_id": "om_inbound"})
        if request.url.path == f"{_TABLE_PATH}/records/batch_get":
            assert request.method == "POST" and not request.url.query
            assert json.loads(request.content) == {
                "record_ids": ["rec_test"], "user_id_type": "open_id", "automatic_fields": True,
            }
            return _ok({"records": [record], "absent_record_ids": [], "forbidden_record_ids": []})
        assert request.url.params["user_id_type"] == "open_id"
        if request.method in {"PUT", "POST"}:
            assert json.loads(request.content) == {"fields": fields}
        return _ok({"record": record})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        assert client.update_record("tbl_test", "rec_test", fields) == record
        assert client.get_record("tbl_test", "rec_test") == record
        assert client.create_record("tbl_test", fields) == record
        assert client.reply_message("om_inbound", "招聘待办已完成", uuid="stable-event-id")["message_id"] == "om_reply"
    assert [(request.method, request.url.path) for request in requests[1:4]] == [
        ("PUT", f"{_TABLE_PATH}/records/rec_test"),
        ("POST", f"{_TABLE_PATH}/records/batch_get"),
        ("POST", f"{_TABLE_PATH}/records"),
    ]


@pytest.mark.parametrize("field,code", [("absent_record_ids", 1254043), ("forbidden_record_ids", 1254302)])
def test_single_record_batch_read_preserves_missing_and_forbidden_errors(field, code):
    def handler(request):
        if request.url.path == _AUTH_PATH:
            return _token_response()
        return _ok({"records": [], field: ["rec_test"]})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            client.get_record("tbl_test", "rec_test")
    assert caught.value.code == code
    assert caught.value.outcome_unknown is False


@pytest.mark.parametrize("data", [
    {}, {"records": []}, {"records": None}, {"records": {}}, {"records": [None]},
    {"records": [{"record_id": "rec_other", "fields": {}}]},
    {"records": [{"record_id": "rec_test", "fields": None}]},
    {"records": [{"record_id": "rec_test", "fields": {}}] * 2},
    {"records": [{"record_id": "rec_test", "fields": {}}], "absent_record_ids": ["rec_test"]},
    {"records": [{"record_id": "rec_test", "fields": {}}], "forbidden_record_ids": ["rec_test"]},
    {"absent_record_ids": ["rec_test"], "forbidden_record_ids": ["rec_test"]},
    {"absent_record_ids": ["rec_test", "rec_test"]}, {"absent_record_ids": ["rec_other"]},
    {"forbidden_record_ids": "rec_test"}, {"forbidden_record_ids": [None]},
])
def test_single_record_batch_read_rejects_ambiguous_or_malformed_results(data):
    def handler(request):
        return _token_response() if request.url.path == _AUTH_PATH else _ok(data)

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError, match="响应格式错误") as caught:
            client.get_record("tbl_test", "rec_test")
    assert caught.value.code is None
    assert caught.value.outcome_unknown is False


def test_multi_record_batch_read_preserves_requested_order_and_skips_absent_or_forbidden():
    requested = []

    def handler(request):
        if request.url.path == _AUTH_PATH:
            return _token_response()
        assert request.method == "POST" and request.url.path == f"{_TABLE_PATH}/records/batch_get"
        assert not request.url.query
        body = json.loads(request.content)
        requested.append(body)
        return _ok({
            "records": [{"record_id": "rec_last", "fields": {"姓名": "后者"}},
                        {"record_id": "rec_first", "fields": {"执行人": [{"id": "ou_owner"}]}}],
            "absent_record_ids": ["rec_absent"], "forbidden_record_ids": ["rec_forbidden"],
        })

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        rows = client.get_records("tbl_test", ["rec_first", "rec_absent", "rec_first", "rec_forbidden", "rec_last"])
    assert [row["record_id"] for row in rows] == ["rec_first", "rec_last"]
    assert rows[0]["fields"]["执行人"] == [{"id": "ou_owner"}]
    assert requested == [{"record_ids": ["rec_first", "rec_absent", "rec_forbidden", "rec_last"],
                          "user_id_type": "open_id", "automatic_fields": True}]


def test_multi_record_batch_read_chunks_one_hundred_ids_and_returns_all_records():
    requested = []
    record_ids = [f"rec_{number}" for number in range(205)]

    def handler(request):
        if request.url.path == _AUTH_PATH:
            return _token_response()
        batch = json.loads(request.content)["record_ids"]
        requested.append(batch)
        return _ok({"records": [{"record_id": record_id, "fields": {}} for record_id in reversed(batch)]})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        rows = client.get_records("tbl_test", record_ids)
    assert list(map(len, requested)) == [100, 100, 5]
    assert [row["record_id"] for row in rows] == record_ids


@pytest.mark.parametrize("record_ids", [None, "rec_first", b"rec_first", {"rec_first": True},
                                        ["rec_first", None], ["rec_first", "rec/bad"]])
def test_multi_record_batch_read_validates_all_ids_before_request(record_ids):
    def handler(request):
        pytest.fail("无效 ID 不应发送请求")

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError):
            client.get_records("tbl_test", record_ids)


def test_empty_multi_record_batch_read_does_not_request():
    def handler(request):
        pytest.fail("空 ID 列表不应发送请求")

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        assert client.get_records("tbl_test", []) == []


@pytest.mark.parametrize("data", [
    {}, {"records": []}, {"records": None}, {"records": [None]},
    {"records": [{"record_id": "rec_first", "fields": {}}]},
    {"records": [{"record_id": "rec_first", "fields": None}], "absent_record_ids": ["rec_last"]},
    {"records": [{"record_id": "rec_first", "fields": {}}] * 2},
    {"records": [{"record_id": "rec_first", "fields": {}}], "absent_record_ids": ["rec_first", "rec_last"]},
    {"absent_record_ids": ["rec_first"], "forbidden_record_ids": ["rec_first", "rec_last"]},
    {"absent_record_ids": ["rec_first", "rec_unknown"]},
    {"forbidden_record_ids": "rec_first"}, {"forbidden_record_ids": [["rec_first"]]},
    {"records": [{"record_id": "rec_unknown", "fields": {}}], "absent_record_ids": ["rec_last"]},
])
def test_multi_record_batch_read_rejects_partial_or_ambiguous_results(data):
    def handler(request):
        return _token_response() if request.url.path == _AUTH_PATH else _ok(data)

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError, match="响应格式错误") as caught:
            client.get_records("tbl_test", ["rec_first", "rec_last"])
    assert caught.value.outcome_unknown is False


@pytest.mark.parametrize("failure", [False, True])
def test_slow_request_logs_only_fixed_metadata_without_request_or_response_secrets(monkeypatch, caplog, failure):
    now = [10.0]
    monkeypatch.setattr(feishu_client.time, "monotonic", lambda: now[0])
    secret = "private-candidate-and-api-secret"

    def handler(request):
        now[0] += 3
        if failure:
            raise httpx.ReadTimeout(secret, request=request)
        return httpx.Response(200, json={"code": 0, "data": {"record": {
            "record_id": "rec_private", "fields": {"private": secret}}}, "msg": secret})

    caplog.set_level("WARNING", logger="feishu_mailbox")
    with FeishuClient("cli_private", secret, "base_private", transport=httpx.MockTransport(handler)) as client:
        if failure:
            with pytest.raises(FeishuError):
                client._send("POST", "/private-url", action="创建飞书记录", token=secret,
                             body={"private": secret}, write=True)
        else:
            client._send("POST", "/private-url", action="创建飞书记录", token=secret,
                         body={"private": secret}, write=True)
    messages = [record.getMessage() for record in caplog.records if record.name == "feishu_mailbox"]
    assert len(messages) == 1
    assert "action=创建飞书记录 method=POST elapsed=3.000" in messages[0] and "write=True" in messages[0]
    assert f"status={None if failure else 200}" in messages[0]
    for forbidden in (secret, "Bearer", "private-url", "open.feishu.cn", "rec_private", "base_private"):
        assert forbidden not in messages[0]


def test_fast_request_does_not_emit_slow_warning(monkeypatch, caplog):
    monkeypatch.setattr(feishu_client.time, "monotonic", lambda: 10.0)
    caplog.set_level("WARNING", logger="feishu_mailbox")
    with FeishuClient("cli_test", "secret-test", "base_test",
                     transport=httpx.MockTransport(lambda _: _ok({"items": [], "has_more": False}))) as client:
        client._send("GET", "/private-url", action="读取飞书字段")
    assert not [record for record in caplog.records if record.name == "feishu_mailbox"]


@pytest.mark.parametrize("failure", ["http", "business", "json", "network", "data"])
def test_errors_never_echo_original_response_or_exception(failure: str) -> None:
    secret = "secret-test must not leak with candidate-private-text"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        if failure == "http":
            return httpx.Response(403, text=secret)
        if failure == "business":
            return httpx.Response(200, json={"code": 1254302, "msg": secret, "error": {"detail": secret}})
        if failure == "json":
            return httpx.Response(200, text=secret)
        if failure == "network":
            raise httpx.ReadTimeout(secret, request=request)
        return httpx.Response(200, json={"code": 0, "data": secret})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            client.get_record("tbl_test", "rec_test")
    displayed = str(caught.value) + repr(caught.value) + "".join(traceback.format_exception(caught.value))
    assert secret not in displayed
    assert "Bearer" not in displayed
    assert caught.value.__cause__ is None
    assert caught.value.outcome_unknown is False
    assert caught.value.code == (1254302 if failure == "business" else None)
    assert caught.value.http_status == (403 if failure == "http" else None)


@pytest.mark.parametrize("operation", ["update", "create", "reply", "upload", "send"])
@pytest.mark.parametrize("failure", ["timeout", "http", "json", "data", "record"])
def test_unknown_write_outcomes_are_never_retried(operation: str, failure: str) -> None:
    writes: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        writes.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("response lost", request=request)
        if failure == "http":
            return httpx.Response(503, text="private-response")
        if failure == "json":
            return httpx.Response(200, text="truncated-response")
        if failure == "data":
            return httpx.Response(200, json={"code": 0})
        return _ok({"record": None, "message_id": None})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            if operation == "update":
                client.update_record("tbl_test", "rec_test", {"状态": "已完成"})
            elif operation == "create":
                client.create_record("tbl_test", {"操作": "完成待办"})
            elif operation == "reply":
                client.reply_message("om_inbound", "处理完成", uuid="stable-event-id")
            elif operation == "upload":
                client.upload_bitable_file("resume.pdf", b"%PDF-test-resume")
            else:
                client.send_text_message("ou_verified", "发现新招聘来信", uuid="stable-mail-recipient-id")
    assert caught.value.outcome_unknown is True
    assert len(writes) == 1


def test_auth_failure_happens_before_write_and_is_not_an_unknown_outcome() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ConnectTimeout("do not expose the application secret", request=request)

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            client.update_record("tbl_test", "rec_test", {"状态": "已完成"})
    assert caught.value.outcome_unknown is False
    assert len(requests) == 1 and requests[0].url.path == _AUTH_PATH


def test_api_redirect_never_sends_token_to_another_domain() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == _AUTH_PATH:
            return _token_response()
        return httpx.Response(307, headers={"location": "https://other.example/collect"})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            client.get_record("tbl_test", "rec_test")
    assert caught.value.http_status == 307
    assert len(requests) == 2
    assert all(request.url.host == "open.feishu.cn" for request in requests)


@pytest.mark.parametrize("page_token", [None, "", "repeated"])
def test_broken_or_repeated_pagination_never_returns_partial_results(page_token: str | None) -> None:
    reads: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        reads.append(request)
        return _ok({"items": [{"record_id": "rec_partial", "fields": {}}], "has_more": True, "page_token": page_token})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError, match="分页游标无效"):
            client.search_records("tbl_test")
    assert len(reads) == (2 if page_token else 1)


@pytest.mark.parametrize("identifier", ["https://other.example/base", "../base_other", "base?override=1", "base/other", "", ".."])
def test_resource_identifiers_cannot_retarget_base_or_domain(identifier: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("非法资源标识不能发起网络请求")

    with pytest.raises(FeishuError, match="标识格式无效"):
        FeishuClient("cli_test", "secret-test", identifier, transport=httpx.MockTransport(handler))
    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError, match="标识格式无效"):
            client.list_fields(identifier)
        with pytest.raises(FeishuError, match="标识格式无效"):
            client.get_record("tbl_test", identifier)
        with pytest.raises(FeishuError, match="标识格式无效"):
            client.reply_message(identifier, "当前消息")


def test_upload_attaches_original_bytes_to_only_the_configured_base() -> None:
    requests: list[httpx.Request] = []
    original = b"%PDF-1.7\noriginal-resume\x00\xff\n"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == _AUTH_PATH:
            return _token_response()
        assert request.method == "POST"
        assert str(request.url) == "https://open.feishu.cn/open-apis/drive/v1/medias/upload_all"
        assert request.headers["authorization"] == "Bearer tenant-test-token"
        assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
        parsed = BytesParser(policy=default).parsebytes(
            f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
        )
        parts = {part.get_param("name", header="content-disposition"): part for part in parsed.iter_parts()}
        assert set(parts) == {"file_name", "parent_type", "parent_node", "size", "file"}
        assert parts["file_name"].get_payload(decode=True).decode() == "候选人简历.pdf"
        assert parts["parent_type"].get_payload(decode=True) == b"bitable_file"
        assert parts["parent_node"].get_payload(decode=True) == b"base_test"
        assert parts["size"].get_payload(decode=True) == str(len(original)).encode()
        assert parts["file"].get_payload(decode=True) == original
        assert parts["file"].get_content_type() == "application/octet-stream"
        return _ok({"file_token": "box_original_resume"})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        assert client.upload_bitable_file("候选人简历.pdf", original) == {"file_token": "box_original_resume"}
        assert client.upload_bitable_file("候选人简历.pdf", original)["file_token"] == "box_original_resume"
    assert len([request for request in requests if request.url.path == _AUTH_PATH]) == 1


def test_attachment_download_uses_verified_base_cell_for_advanced_permissions() -> None:
    original = b"%PDF-1.7\noriginal-resume\x00\xff\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        assert request.method == "GET"
        assert request.url.host == "open.feishu.cn"
        assert request.url.path == "/open-apis/drive/v1/medias/box_resume/download"
        assert json.loads(request.url.params["extra"]) == {"bitablePerm": {
            "tableId": "tbl_resume", "attachments": {"fld_resume": {"rec_resume": ["box_resume"]}},
        }}
        return httpx.Response(200, content=original, headers={"Content-Type": "application/pdf"})

    with FeishuClient("cli_test", "offline-fixture", "base_test", transport=httpx.MockTransport(handler)) as client:
        assert client.download_bitable_file("box_resume", table_id="tbl_resume",
                                            field_id="fld_resume", record_id="rec_resume") == original

    def missing_scope(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        return httpx.Response(400, json={"code": 99991672, "msg": "private diagnostic must stay hidden"})

    with FeishuClient("cli_test", "offline-fixture", "base_test", transport=httpx.MockTransport(missing_scope)) as client:
        with pytest.raises(FeishuError, match="下载云文档中的图片和附件") as caught:
            client.download_bitable_file("box_resume", table_id="tbl_resume",
                                         field_id="fld_resume", record_id="rec_resume")
        assert caught.value.code == 99991672
        assert "private diagnostic" not in str(caught.value)


def test_attachment_link_uses_selected_file_and_live_base_permission_context() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        assert request.url.path == "/open-apis/drive/v1/medias/batch_get_tmp_download_url"
        assert request.url.params.get_list("file_tokens") == ["box_resume"]
        assert json.loads(request.url.params["extra"]) == {"bitablePerm": {
            "tableId": "tbl_resume", "attachments": {"fld_resume": {"rec_resume": ["box_resume"]}},
        }}
        return _ok({"tmp_download_urls": [{"file_token": "box_resume", "tmp_download_url": "https://files.feishu.cn/selected.pdf"}]})

    with FeishuClient("cli_test", "offline-fixture", "base_test", transport=httpx.MockTransport(handler)) as client:
        assert client.bitable_attachment_url("box_resume", table_id="tbl_resume", field_id="fld_resume",
                                             record_id="rec_resume") == "https://files.feishu.cn/selected.pdf"


def test_send_text_targets_explicit_open_id_and_preserves_stable_uuid() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == _AUTH_PATH:
            return _token_response()
        assert request.method == "POST"
        assert request.url.host == "open.feishu.cn"
        assert request.url.path == "/open-apis/im/v1/messages"
        assert dict(request.url.params) == {"receive_id_type": "open_id"}
        assert request.headers["authorization"] == "Bearer tenant-test-token"
        assert json.loads(request.content) == {
            "receive_id": "ou_verified", "msg_type": "text",
            "content": json.dumps({"text": "发现新招聘来信\n请到 Base 查看简历"}, ensure_ascii=False),
            "uuid": "stable-mail-recipient-id",
        }
        return _ok({"message_id": "om_new_mail", "chat_id": "oc_private"})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        result = client.send_text_message("ou_verified", "发现新招聘来信\n请到 Base 查看简历", uuid="stable-mail-recipient-id")
    assert result == {"message_id": "om_new_mail", "chat_id": "oc_private"}
    assert len(requests) == 2


@pytest.mark.parametrize("file_name,data", [
    ("../resume.pdf", b"pdf"), ("/tmp/resume.pdf", b"pdf"), ("C:\\resume.pdf", b"pdf"),
    ("https://other.example/resume.pdf", b"pdf"), ("", b"pdf"), ("a" * 251, b"pdf"),
    ("resume\r\n.pdf", b"pdf"), ("resume.pdf", b""), ("resume.pdf", b"x" * (20 * 1024 * 1024 + 1)),
    ("resume.pdf", "/tmp/resume.pdf"),
])
def test_upload_rejects_paths_or_invalid_files_before_auth(file_name: str, data) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("非法附件不能发起网络请求")

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            client.upload_bitable_file(file_name, data)
    assert caught.value.outcome_unknown is False


def test_send_group_text_uses_chat_target_and_exact_mentions():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        assert dict(request.url.params) == {"receive_id_type": "chat_id"}
        payload = json.loads(request.content)
        assert payload["receive_id"] == "oc_recruitment" and payload["uuid"] == "source-event"
        assert json.loads(payload["content"])["text"] == (
            '<at user_id="ou_owner"></at> <at user_id="ou_fallback"></at>\n简历原件已保存')
        return _ok({"message_id": "om_group", "chat_id": "oc_recruitment"})
    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        result = client.send_group_text_message("oc_recruitment", "简历原件已保存",
                                                  ["ou_owner", "ou_fallback", "ou_owner"], "source-event")
    assert result["message_id"] == "om_group"


def test_send_group_card_keeps_interactive_payload_and_stable_uuid():
    card = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "简历附件"}]}}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        assert dict(request.url.params) == {"receive_id_type": "chat_id"}
        payload = json.loads(request.content)
        assert payload == {"receive_id": "oc_recruitment", "msg_type": "interactive",
                           "content": json.dumps(card, ensure_ascii=False), "uuid": "source-card-event"}
        return _ok({"message_id": "om_card", "chat_id": "oc_recruitment"})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        result = client.send_group_card_message("oc_recruitment", card, "source-card-event")
    assert result["message_id"] == "om_card"


@pytest.mark.parametrize("card", [{}, {"schema": "1.0", "body": {}},
                                   {"schema": "2.0", "body": {"text": "x" * (30 * 1024)}}])
def test_group_card_rejects_invalid_or_oversized_payload_before_auth(card):
    def handler(request):
        pytest.fail("无效卡片不能发起网络请求")
    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError):
            client.send_group_card_message("oc_recruitment", card, "source-card-event")


@pytest.mark.parametrize("chat,mentions", [("ou_user", ["ou_owner"]), ("oc_group", []),
                                           ("oc_group", ["all"]), ("oc_group", "ou_owner")])
def test_group_notification_rejects_invalid_target_before_auth(chat, mentions):
    def handler(request):
        pytest.fail("无效群目标不能发送网络请求")
    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError):
            client.send_group_text_message(chat, "简历已保存", mentions, "source-event")


@pytest.mark.parametrize("open_id,text,uuid", [
    ("candidate@example.com", "新招聘来信", "stable"), ("oc_group", "新招聘来信", "stable"),
    ("ou_", "新招聘来信", "stable"), ("ou_verified", "新招聘来信", ""),
    ("ou_verified", "新招聘来信", "x" * 51), ("ou_verified", "新招聘来信", None),
    ("ou_verified", "", "stable"), ("ou_verified", "x" * (150 * 1024), "stable"),
])
def test_send_requires_open_id_and_bounded_stable_uuid_before_auth(open_id, text, uuid) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("非法通知参数不能发起网络请求")

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            client.send_text_message(open_id, text, uuid=uuid)
    assert caught.value.outcome_unknown is False


@pytest.mark.parametrize("operation", ["upload", "send"])
@pytest.mark.parametrize("failure", ["business", "network", "redirect"])
def test_new_writes_keep_errors_safe_without_retries_or_redirects(operation, failure) -> None:
    secret = "secret-test attachment-bytes private-message-text"
    writes: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        writes.append(request)
        if failure == "network":
            raise httpx.ReadTimeout(secret, request=request)
        if failure == "redirect":
            return httpx.Response(307, headers={"location": "https://other.example/collect"}, text=secret)
        return httpx.Response(200, json={"code": 1061073, "msg": secret, "error": {"detail": secret}})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            if operation == "upload":
                client.upload_bitable_file("resume.pdf", secret.encode())
            else:
                client.send_text_message("ou_verified", secret, uuid="stable")
    assert len(writes) == 1
    assert writes[0].url.host == "open.feishu.cn"
    assert secret not in "".join(traceback.format_exception(caught.value))
    assert caught.value.outcome_unknown is (failure == "network")
    assert caught.value.code == (1061073 if failure == "business" else None)


@pytest.mark.parametrize("code", [1061001, 1061006, 1061045])
def test_upload_internal_timeout_or_error_keeps_unknown_outcome_without_retry(code) -> None:
    writes: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _AUTH_PATH:
            return _token_response()
        writes.append(request)
        return httpx.Response(200, json={"code": code, "msg": "internal service outcome"})

    with FeishuClient("cli_test", "secret-test", "base_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeishuError) as caught:
            client.upload_bitable_file("resume.pdf", b"original resume")
    assert caught.value.code == code
    assert caught.value.outcome_unknown is True
    assert len(writes) == 1
