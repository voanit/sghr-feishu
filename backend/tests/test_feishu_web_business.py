"""用内存模拟飞书 Search、GET 和部分更新。"""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.integrations.feishu import FeishuError
from app.services.feishu_web_business import RecruitmentBusiness, create_business_router
from app.services.feishu_web_mailboxes import MailboxService, create_mailbox_router

ORIGIN = "https://hr.example.com"


class Base:
    rows = {
        "tbl_demands": {
            "rec_mine": {"需求编号": "A", "部门": "研发", "计划人数": 2, "城市": "北京", "状态": "进行中",
                         "关联岗位": {"link_record_ids": ["rec_dev"]}, "简历审核人": [{"id": "ou_recruiter"}],
                         "招聘负责人": [{"id": "ou_lead", "name": "招聘负责人甲"}]},
            "rec_others": {"需求编号": "B", "计划人数": 8, "关联岗位": {"link_record_ids": ["rec_secret"]},
                           "需求人": [{"id": "ou_other"}]},
        },
        "tbl_jobs": {"rec_dev": {"标准名称": "开发", "岗位编号": "P1", "岗位类别": "技术"},
                     "rec_secret": {"标准名称": "另一岗位"}},
        "tbl_applications": {
            "rec_app_one": {"招聘需求": {"link_record_ids": ["rec_mine", "rec_mine", "rec_others"]}},
            "rec_app_two": {"招聘需求": {"link_record_ids": ["rec_others"]}},
            "rec_in_reserve": {},
        },
        "tbl_templates": {
            "rec_offer": {"模板名称": "入职通知", "用途编码": "offer", "版本": [{"type": "text", "text": "1"}],
                          "发布状态": "迁入待核对", "正文纯文本": "原正文", "正文HTML": "<b>原正文</b>",
                          "实际发送主题": "主题", "可发送": True},
            "rec_published": {"模板名称": "发布快照", "用途编码": "offer", "版本": "2", "发布状态": "已发布",
                              "发布时间": 1, "可发送": True},
        },
    }
    enum_options = {"状态": ("草稿", "进行中", "暂停"), "用工类型": ("社招",),
                    "发布状态": ("迁入待核对", "草稿", "已发布", "停用")}

    def __init__(self):
        self.records = deepcopy(self.rows)
        self.writes = []
        self.write_response_lost = False
        self.record_override = None

    def search_records(self, table, filter=None, *, field_names):
        return [{"record_id": key, "fields": {name: value for name, value in fields.items() if name in field_names}}
                for key, fields in self.records[table].items()]

    def get_record(self, table, key):
        return {"record_id": self.record_override or key, "fields": deepcopy(self.records[table][key])}

    def update_record(self, table, key, fields):
        self.writes.append((table, key, fields))
        self.records[table][key].update(fields)
        if self.write_response_lost:
            raise FeishuError("网络异常", outcome_unknown=True)

    def schema(self, _table, required):
        return {name: {"property": {"options": [{"name": item} for item in self.enum_options.get(name, ())]}}
                for name in required}


def site(*, with_applications=True):
    base = Base()
    roles = {"ou_admin": "招聘管理员", "ou_lead": "招聘负责人", "ou_recruiter": "招聘专员", "ou_viewer": "管理层查看"}
    def member(open_id):
        return {"招聘角色": roles[open_id]}

    lock = SimpleNamespace(reacquire=lambda: True)
    runtime = SimpleNamespace(client=base, _schema=base.schema, _member=member, prefix="demo",
                              redis=SimpleNamespace(lock=lambda *args, **kwargs: nullcontext(lock)))
    tables = {"招聘需求": "tbl_demands", "岗位库": "tbl_jobs", "邮件模板": "tbl_templates"}
    if with_applications:
        tables["应聘记录"] = "tbl_applications"
    service = RecruitmentBusiness(runtime, tables=tables)

    def principal(request: Request):
        return request.headers.get("x-test-actor", "ou_admin")

    def require_origin(request: Request):
        if request.headers.get("origin") != ORIGIN:
            raise HTTPException(403)

    app = FastAPI()
    app.include_router(create_business_router(service, principal, require_origin))
    return TestClient(app, headers={"Origin": ORIGIN}), base


def test_demand_limits_participants_and_verifies_precise_write_after_unknown_response():
    client, base = site()
    recruiter = {"x-test-actor": "ou_recruiter"}
    mine = client.get("/demands", headers=recruiter).json()
    assert [item["record_id"] for item in mine["items"]] == ["rec_mine"]
    assert mine["items"][0]["fields"]["招聘负责人"] == [{"id": "ou_lead", "name": "招聘负责人甲"}]
    assert mine["application_counts"] == {"rec_mine": 1}
    assert mine["positions"] == [{"record_id": "rec_dev", "fields": {"标准名称": "开发", "岗位编号": "P1", "岗位类别": "技术"}}]
    assert mine["options"] == {"状态": ["草稿", "进行中", "暂停"], "用工类型": ["社招"]}
    assert mine["can_edit"] is False
    base.records["tbl_demands"]["rec_empty"] = {"需求编号": "C"}
    assert client.get("/demands").json()["application_counts"] == {"rec_mine": 1, "rec_others": 2, "rec_empty": 0}
    assert client.patch("/demands/rec_mine", json={"planned_count": 0}, headers=recruiter).status_code == 403
    assert client.patch("/demands/rec_mine", json={"planned_count": True}).status_code == 422
    assert client.patch("/demands/rec_mine", json={"status": "新枚举"}).status_code == 422
    assert client.patch("/demands/rec_mine", json={"planned_count": 0}, headers={"Origin": "https://example.com"}).status_code == 403
    base.write_response_lost = True
    changed = client.patch("/demands/rec_mine", json={"planned_count": 0, "city": ""}, headers={"x-test-actor": "ou_lead"})
    assert changed.status_code == 200
    assert changed.json()["fields"]["计划人数"] == 0
    assert base.writes == [("tbl_demands", "rec_mine", {"计划人数": 0, "城市": ""})]


def test_demand_requires_application_table_only_when_visible_demands_exist():
    client, _ = site(with_applications=False)
    response = client.get("/demands")
    assert response.status_code == 503 and "应聘记录" in response.json()["detail"]
    empty = client.get("/demands", headers={"x-test-actor": "ou_viewer"})
    assert empty.status_code == 200
    assert empty.json()["items"] == [] and empty.json()["application_counts"] == {}


def test_template_preserves_history_and_disables_sending_after_a_body_edit():
    client, base = site()
    assert client.get("/templates", headers={"x-test-actor": "ou_viewer"}).status_code == 403
    reader = {"x-test-actor": "ou_recruiter"}
    items = client.get("/templates", headers=reader).json()
    assert items["can_edit"] is False
    assert items["items"][0]["fields"]["正文HTML"] == "<b>原正文</b>"
    assert client.patch("/templates/rec_offer", json={"body": "新正文"}, headers=reader).status_code == 403
    assert client.patch("/templates/rec_offer", json={"body": "新正文", "expected_version": "0"}).status_code == 409
    assert client.patch("/templates/rec_published", json={"body": "不能覆盖"}).status_code == 409
    assert base.writes == []

    saved = client.patch("/templates/rec_offer", json={"body": "新正文", "expected_version": "1"})
    assert saved.status_code == 200
    assert saved.json()["fields"]["发布状态"] == "迁入待核对"
    assert saved.json()["fields"]["可发送"] is False
    updates = base.writes[-1][2]
    assert updates["正文HTML"] == ""
    assert len(updates["内容SHA256"]) == 64
    assert client.patch("/templates/rec_published", json={"status": "停用"}).status_code == 200
    assert client.patch("/templates/rec_published", json={"body": "仍不能覆盖"}).status_code == 409


def mailbox_site(tmp_path, monkeypatch, *, role="招聘管理员"):
    import json

    from app.services import feishu_web_mailboxes

    base = Base()
    base.records["tbl_mailboxes"] = {
        "rec_my_mail": {"用途": "收件", "邮箱地址": "mine@example.com", "飞书所有人": [{"id": "ou_admin", "name": "本人"}]},
        "rec_other_mail": {"用途": "收件", "邮箱地址": "private@example.com", "飞书所有人": [{"id": "ou_other", "name": "其他同事"}],
                           "连接状态": "他人的测试状态", "IMAP授权码密文": "他人的密文"},
        "rec_shared_mail": {"用途": "收件", "邮箱地址": "shared@example.com", "飞书所有人": [{"id": "ou_admin"}, {"id": "ou_other"}]},
    }
    base.records["tbl_members"] = {
        "member_me": {"企业标识": "tenant", "应用内用户标识": "ou_admin", "招聘角色": role, "启用": True,
                      "飞书人员": [{"id": "ou_admin", "name": "本人"}]},
        "member_other": {"企业标识": "tenant", "应用内用户标识": "ou_other", "招聘角色": "招聘专员", "启用": True,
                         "飞书人员": [{"id": "ou_other", "name": "其他同事"}]},
    }
    def create_record(table, fields):
        record_id = "rec_created_mail_" + str(len(base.records[table]))
        base.records[table][record_id] = deepcopy(fields)
        base.writes.append((table, record_id, deepcopy(fields)))
        return base.get_record(table, record_id)
    base.create_record = create_record
    state = {}
    lock = SimpleNamespace(reacquire=lambda: True)
    def set_value(key, value, **kwargs):
        if kwargs.get("nx") and key in state:
            return False
        state[key] = value
        return True
    runtime = SimpleNamespace(client=base, app_id="cli_test", prefix="mailbox_test", members_table="tbl_members",
        tenant_key="tenant", base_url="https://team.feishu.cn/base/test", _member=lambda _open_id: {"招聘角色": role},
        _schema=lambda *_: {name: {"type": 1} for name in feishu_web_mailboxes._SMTP_FIELDS},
        redis=SimpleNamespace(lock=lambda *args, **kwargs: nullcontext(lock), get=state.get,
                              set=set_value, delete=lambda key: state.pop(key, None)))
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps({"daily_views": [
        {"name": "邮箱配置", "table_name": "邮箱连接", "view_id": "vew_mail"},
        {"name": "简历收件箱", "table_name": "投递来源", "view_id": "vew_inbox"},
    ]}))
    service = MailboxService(runtime, tables={"邮箱连接": "tbl_mailboxes", "投递来源": "tbl_sources"},
        env={"FEISHU_REDIS_URL": "redis://localhost:6379/3", "FEISHU_MAILBOX_CONFIG_DIR": str(tmp_path / "boxes"),
             "FEISHU_TABLE_SCHEMA_PATH": str(schema), "FEISHU_LLM_ENCRYPTION_KEY": Fernet.generate_key().decode()},
        worker=SimpleNamespace(), connections={})
    app = FastAPI()
    app.include_router(create_mailbox_router(service, lambda: "ou_admin", lambda: None))
    calls = []
    monkeypatch.setattr(feishu_web_mailboxes, "test_connection", lambda **kwargs: calls.append(kwargs) or (True, "ok"))
    return TestClient(app), base, service, calls


@pytest.mark.parametrize("role", ["招聘管理员", "面试官", "管理层查看"])
def test_mailbox_member_sees_only_own_configuration_and_cannot_read_or_test_others(tmp_path, monkeypatch, role):
    client, base, _service, calls = mailbox_site(tmp_path, monkeypatch, role=role)
    result = client.get("/mailboxes")
    assert result.status_code == 200
    data = result.json()
    assert [item["id"] for item in data["items"]] == ["rec_my_mail"]
    assert data["members"] == [{"id": "ou_admin", "name": "本人"}]
    assert data["can_manage_all"] is False and data["feishu_url"] == ""
    assert "private@example.com" not in result.text and "他人的" not in result.text
    assert client.get("/mailboxes/rec_my_mail").status_code == 200
    assert client.get("/mailboxes/rec_other_mail").status_code == 404
    assert client.get("/mailboxes/rec_shared_mail").status_code == 404
    assert client.post("/mailboxes/rec_other_mail/test").status_code == 404
    assert calls == [] and base.writes == []
    settings = client.get("/settings/feishu").json()
    assert [view["table_name"] for view in settings["views"]] == ["投递来源"]
    assert [table["name"] for table in settings["tables"]] == ["投递来源"]


@pytest.mark.parametrize("role", ["招聘管理员", "面试官", "管理层查看"])
def test_mailbox_owner_is_locked_to_session_for_create_save_and_duplicate_address(tmp_path, monkeypatch, role):
    client, base, service, calls = mailbox_site(tmp_path, monkeypatch, role=role)
    body = {"email": "second@example.com", "imap_host": "imap.example.com", "sync_start_date": "2026-11-01",
            "password": "fixture-client-authorization", "automatic": True}
    assert client.post("/mailboxes", json={**body, "owner_open_id": "ou_other"}).status_code == 403
    assert client.put("/mailboxes/rec_other_mail", json={**body, "email": "private@example.com"}).status_code == 404
    assert client.post("/mailboxes", json={**body, "email": "private@example.com"}).status_code == 404
    assert not base.writes
    created = client.post("/mailboxes", json=body)
    assert created.status_code == 201
    item = created.json()
    record_id = item["id"]
    assert [person["id"] for person in item["owners"]] == ["ou_admin"]
    assert service._config(record_id)["owner_open_id"] == "ou_admin"
    assert "fixture-client-authorization" not in created.text
    changed = client.put(f"/mailboxes/{record_id}", json={**body, "imap_host": "new-imap.example.com"})
    assert changed.status_code == 200 and changed.json()["imap_host"] == "new-imap.example.com"
    assert client.post(f"/mailboxes/{record_id}/test").json()["ok"]
    assert len(calls) == 1 and calls[0]["host"] == "new-imap.example.com"
    third = client.post("/mailboxes", json={**body, "email": "third@example.com"})
    assert third.status_code == 201
    assert len(client.get("/mailboxes").json()["items"]) == 3


def smtp_body(**changes):
    return {"smtp_host": "smtp.example.com", "smtp_port": 465, "encryption": "ssl",
            "username": "smtp-login", "from_email": "mine@example.com", "from_name": "招聘团队",
            "password": "smtp-test-authorization", **changes}


@pytest.mark.parametrize("encryption,port,use_tls", [("ssl", 465, False), ("starttls", 587, True)])
def test_smtp_owner_save_encrypts_credentials_and_test_only_logs_in(tmp_path, monkeypatch, encryption, port, use_tls):
    from app.services import feishu_web_mailboxes

    client, base, service, _ = mailbox_site(tmp_path, monkeypatch)
    url = "/mailboxes/rec_my_mail/smtp"
    calls = []
    monkeypatch.setattr(feishu_web_mailboxes, "test_smtp_connection", lambda config: calls.append(config) or (True, "ok"))
    initial = client.get(url)
    assert initial.status_code == 200 and not initial.json()["credentials_configured"]
    base.records["tbl_mailboxes"]["rec_my_mail"]["IMAP授权码密文"] = "existing-imap-secret"
    saved = client.put(url, json=smtp_body(encryption=encryption, smtp_port=port))
    assert saved.status_code == 200 and saved.json()["credentials_configured"]
    assert saved.headers["cache-control"] == "no-store"
    fields = base.records["tbl_mailboxes"]["rec_my_mail"]
    encrypted = fields["SMTP授权码密文"]
    assert fields["SMTP加密方式"] == ("STARTTLS" if use_tls else "隐式TLS")
    assert encrypted != "smtp-test-authorization" and "smtp-test-authorization" not in saved.text
    assert fields["IMAP授权码密文"] == "existing-imap-secret"
    assert "SMTP授权码密文" not in saved.text
    assert client.post(url + "/test").json()["ok"] and len(calls) == 1
    config = calls[0]
    assert config.host == "smtp.example.com" and config.port == port and config.use_tls is use_tls
    assert config.password == "smtp-test-authorization" and config.from_email == "mine@example.com"
    assert config.username == "smtp-login" and config.from_name == "招聘团队"
    assert not service.connections


def test_smtp_displays_existing_implicit_tls_configuration_without_credentials(tmp_path, monkeypatch):
    client, base, _service, _ = mailbox_site(tmp_path, monkeypatch)
    base.records["tbl_mailboxes"]["rec_my_mail"].update({"SMTP主机": "smtp.example.com", "SMTP端口": "465",
        "SMTP加密方式": "隐式TLS", "SMTP登录账号": "existing-login", "发件名称": "现有发件名称"})
    response = client.get("/mailboxes/rec_my_mail/smtp")
    assert response.status_code == 200
    assert response.json()["encryption"] == "ssl" and response.json()["username"] == "existing-login"
    assert response.json()["credentials_configured"] is False


def test_smtp_password_preservation_rejects_target_changes_and_sender_impersonation(tmp_path, monkeypatch):
    client, base, service, _ = mailbox_site(tmp_path, monkeypatch)
    url = "/mailboxes/rec_my_mail/smtp"
    assert client.put(url, json=smtp_body()).status_code == 200
    assert client.put(url, json=smtp_body(password="", from_name="拾光招聘")).status_code == 200
    assert service.smtp_config("ou_admin", "rec_my_mail").password == "smtp-test-authorization"
    before = len(base.writes)
    for changed in ({"smtp_host": "other.example.com"}, {"smtp_port": 587}, {"encryption": "starttls"}, {"username": "other-login"}):
        assert client.put(url, json=smtp_body(password="", **changed)).status_code == 400
    assert client.put(url, json=smtp_body(from_email="other@example.com")).status_code == 400
    assert len(base.writes) == before
    fields = base.records["tbl_mailboxes"]["rec_my_mail"]
    fields["SMTP主机"] = "changed.example.com"
    response = client.get(url)
    assert not response.json()["credentials_configured"] and response.json()["configuration_error"]
    with pytest.raises(HTTPException) as caught:
        service.smtp_config("ou_admin", "rec_my_mail")
    assert caught.value.status_code == 409


@pytest.mark.parametrize("role", ["招聘管理员", "面试官", "管理层查看"])
def test_smtp_requires_unique_mailbox_owner_and_never_exposes_secret(tmp_path, monkeypatch, role):
    client, base, service, _ = mailbox_site(tmp_path, monkeypatch, role=role)
    for record in ("rec_other_mail", "rec_shared_mail"):
        url = f"/mailboxes/{record}/smtp"
        assert client.get(url).status_code == 404
        assert client.put(url, json=smtp_body()).status_code == 404
        assert client.post(url + "/test").status_code == 404
    assert not base.writes
    service.runtime._schema = lambda *_: {"SMTP主机": {"type": 1}}
    missing = client.put("/mailboxes/rec_my_mail/smtp", json=smtp_body())
    assert missing.status_code == 503 and "SMTP授权码密文" in missing.json()["detail"]
    assert "smtp-test-authorization" not in missing.text and not base.writes


def test_smtp_save_confirms_unknown_response_and_validation_does_not_echo_password(tmp_path, monkeypatch):
    client, base, _service, _ = mailbox_site(tmp_path, monkeypatch)
    url = "/mailboxes/rec_my_mail/smtp"
    invalid = client.put(url, json=smtp_body(encryption="plaintext"))
    assert invalid.status_code == 422 and "smtp-test-authorization" not in invalid.text
    assert not base.writes
    base.write_response_lost = True
    saved = client.put(url, json=smtp_body())
    assert saved.status_code == 200 and saved.json()["credentials_configured"]


def test_smtp_ciphertext_is_bound_to_connection_and_current_owner(tmp_path, monkeypatch):
    client, base, service, _ = mailbox_site(tmp_path, monkeypatch)
    assert client.put("/mailboxes/rec_my_mail/smtp", json=smtp_body()).status_code == 200
    original = base.records["tbl_mailboxes"]["rec_my_mail"]
    base.records["tbl_mailboxes"]["rec_copy_mail"] = {**deepcopy(original), "邮箱地址": "copy@example.com"}
    copied = client.get("/mailboxes/rec_copy_mail/smtp").json()
    assert not copied["credentials_configured"] and copied["configuration_error"]
    original["飞书所有人"] = [{"id": "ou_new_owner"}]
    with pytest.raises(HTTPException) as caught:
        service.smtp_config("ou_new_owner", "rec_my_mail")
    assert caught.value.status_code == 409


def test_smtp_connection_failure_returns_fixed_message_without_server_response(tmp_path, monkeypatch):
    from app.services import feishu_web_mailboxes

    client, _base, _service, _ = mailbox_site(tmp_path, monkeypatch)
    url = "/mailboxes/rec_my_mail/smtp"
    assert client.put(url, json=smtp_body()).status_code == 200
    monkeypatch.setattr(feishu_web_mailboxes, "test_smtp_connection", lambda _: (False, "server echoed smtp-test-authorization"))
    result = client.post(url + "/test")
    assert result.status_code == 200 and result.json()["ok"] is False
    assert "smtp-test-authorization" not in result.text and "server echoed" not in result.text
