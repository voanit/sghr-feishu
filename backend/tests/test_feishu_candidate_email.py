"""候选人邮件使用内存飞书与 SMTP 替身，验证真实预览和永久发送回执。"""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.integrations.email.smtp_sender import SMTPConfig
from app.integrations.feishu import FeishuError
from app.services.feishu_candidate_email import CandidateEmailPreview, CandidateEmails


class Redis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, **_kwargs):
        self.values[key] = value
        return True

    def delete(self, key):
        self.values.pop(key, None)

    def lock(self, *_args, **_kwargs):
        class Lock:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def reacquire(self):
                return True
        return Lock()


class Client:
    def __init__(self):
        allowed = ["candidate_name", "job_title", "start_time", "sender_name", "contact_name", "contact_phone", "salary", "start_date_cn"]
        self.rows = {
            "邮件模板": {
                "rec_template": {"模板名称": "初试邀请", "用途编码": "interview_schedule_initial", "版本": "1",
                    "发布状态": "已发布", "可发送": True, "实际发送主题": "面试邀请 {{candidate_name}}",
                    "正文纯文本": [{"type": "text", "text": "{{candidate_name}} {{job_title}} {{start_time}} "},
                                  {"type": "url", "text": "https://example.com", "link": "https://example.com"},
                                  {"type": "text", "text": " 联系{{contact_name}} {{contact_phone}}"}],
                    "正文HTML": "<p>{{candidate_name}} {{contact_name}}</p>",
                    "允许变量": json.dumps(allowed), "必填变量": '["contact_phone"]'},
                "rec_offer": {"模板名称": "实习Offer", "用途编码": "offer_intern", "版本": "2",
                    "发布状态": "已发布", "可发送": True, "实际发送主题": "Offer {{candidate_name}}",
                    "正文纯文本": "{{candidate_name}} {{job_title}} 薪资{{salary}} 入职{{start_date_cn}}",
                    "正文HTML": "", "允许变量": json.dumps(allowed), "必填变量": ""},
            }, "操作任务与发送记录": {}, "应聘记录": {}, "邮箱连接": {},
        }
        self.creates, self.updates, self.downloads = [], [], []
        self.create_error, self.persist_failed_create, self.finish_error = None, False, False
        self.file = b"offer-attachment"

    def search_records(self, table, filter=None, **_kwargs):
        rows = [{"record_id": key, "fields": deepcopy(fields)} for key, fields in self.rows[table].items()]
        if filter:
            number = filter["conditions"][0]["value"][0]
            rows = [row for row in rows if row["fields"].get("操作编号") == number]
        return rows

    def get_record(self, table, record_id):
        return {"record_id": record_id, "fields": deepcopy(self.rows[table][record_id])}

    def create_record(self, table, fields):
        self.creates.append((table, deepcopy(fields)))
        record_id = f"rec_log_{len(self.creates)}"
        if self.create_error is None or self.persist_failed_create:
            self.rows[table][record_id] = deepcopy(fields)
        if self.create_error:
            raise self.create_error
        return self.get_record(table, record_id)

    def update_record(self, table, record_id, fields):
        self.updates.append((table, record_id, deepcopy(fields)))
        if self.finish_error:
            raise FeishuError("write failed", outcome_unknown=True)
        self.rows[table][record_id].update(fields)
        return self.get_record(table, record_id)

    def download_bitable_file(self, token, **kwargs):
        self.downloads.append((token, kwargs))
        return self.file


@pytest.fixture
def service():
    client, redis = Client(), Redis()
    context = {"id": "rec_app", "stage": "待联系", "phase": "进行中", "can_manage": True,
        "candidate": {"name": "测试候选人", "email": "candidate@example.com", "phone": "13800000000"},
        "position_title": "AI全栈研发", "owners": [{"id": "ou_hr", "name": "招聘负责人"}],
        "interviews": [{"id": "rec_interview", "start_at": 1796608800000, "end_at": 1796612400000,
            "method": "线上", "location": "https://meeting.example.com/real", "status": "已安排",
            "confirmation": "未确认", "round_name": "初试"}]}
    enabled = {"ou_hr", "ou_other"}
    config = [SMTPConfig("smtp.example.com", 465, False, "hr@example.com", "not-output", "hr@example.com", "HR")]

    def authorize(app_id, open_id):
        if app_id != "rec_app" or open_id not in enabled:
            raise HTTPException(403, "unauthorized")

    def read(app_id, open_id):
        authorize(app_id, open_id)
        return deepcopy(context)

    def smtp(open_id, box):
        if open_id not in enabled or box != "rec_mailbox":
            raise HTTPException(404, "not owned")
        return config[0]

    mailboxes = SimpleNamespace(list=lambda _id: {"items": [{"id": "rec_mailbox", "email": "hr@example.com"}]},
                               get_smtp=lambda *_: {"credentials_configured": True}, smtp_config=smtp)
    runtime = SimpleNamespace(client=client, redis=redis, prefix="test",
        _schema=lambda table, _types: {"通用附件": {"field_id": "fld_attachment"},
                                     "Offer附件": {"field_id": "fld_offer"}, "状态": {"property": {
            "options": [{"name": name} for name in ["执行中", "成功", "结果待核对"]]}}})
    sends = []

    def sender(cfg, **kwargs):
        sends.append((cfg, kwargs))

    result = CandidateEmails(runtime, tables={name: name for name in client.rows}, mailboxes=mailboxes,
                             context=read, authorize=authorize, sender=sender)
    result.fixture = SimpleNamespace(client=client, redis=redis, context=context, enabled=enabled,
                                     config=config, sends=sends, mailboxes=mailboxes)
    return result


def interview(variables=None):
    return CandidateEmailPreview(kind="interview", expected_stage="待联系", mailbox_id="rec_mailbox",
        template_id="rec_template", interview_id="rec_interview",
        variables=variables if variables is not None else {"contact_name": "HR <本人>", "contact_phone": "13800000000"})


def preview(service, body=None, open_id="ou_hr"):
    return service.preview(open_id, "rec_app", body or interview())


def test_options_use_only_published_templates_and_list_manual_variables(service):
    options = service.options("ou_hr", "rec_app")
    assert options["available"] and options["candidate"]["email"] == "candidate@example.com"
    first = next(item for item in options["templates"] if item["id"] == "rec_template")
    assert first["kind"] == "interview" and first["required_variables"] == ["contact_name", "contact_phone"]
    service.fixture.client.rows["邮件模板"]["rec_template"]["可发送"] = False
    assert [item["id"] for item in service.options("ou_hr", "rec_app")["templates"]] == ["rec_offer"]


def test_preview_renders_real_context_and_escapes_html_values(service):
    result = preview(service)
    assert result["subject"] == "面试邀请 测试候选人"
    assert "AI全栈研发" in result["body"] and "https://example.com" in result["body"]
    assert "HR <本人>" in result["body"] and "HR &lt;本人&gt;" in result["html"]
    assert result["recipient"] == {"email": "candidate@example.com", "name": "测试候选人"}
    assert not service.fixture.sends and not service.fixture.client.creates
    assert "not-output" not in json.dumps(service.fixture.redis.values)


@pytest.mark.parametrize("changes,status", [
    ({"candidate": {"name": "人", "email": "bad", "phone": ""}}, 422),
    ({"stage": "不合适"}, 409), ({"phase": "已结束"}, 409),
])
def test_preview_rejects_invalid_current_candidate_state(service, changes, status):
    service.fixture.context.update(changes)
    with pytest.raises(HTTPException) as caught:
        preview(service)
    assert caught.value.status_code == status and not service.fixture.sends


@pytest.mark.parametrize("variables", [
    {"candidate_name": "冒名", "contact_phone": "1"}, {"contact_phone": "1"},
    {"contact_name": "HR", "contact_phone": "1", "undeclared": "bad"},
])
def test_manual_variables_cannot_override_context_or_omit_required(service, variables):
    with pytest.raises(HTTPException) as caught:
        preview(service, interview(variables))
    assert caught.value.status_code == 422


def test_offer_uses_selected_feishu_template_and_required_values(service):
    service.fixture.context["offer_attachments"] = [{"file_token": "offer_specific", "name": "聘用通知书.pdf", "type": "application/pdf"}]
    body = CandidateEmailPreview(kind="offer", expected_stage="待联系", mailbox_id="rec_mailbox",
        template_id="rec_offer", variables={"salary": "300", "start_date_cn": "2026年12月10日"})
    result = preview(service, body)
    assert result["kind"] == "offer" and "300" in result["body"] and "2026年12月10日" in result["body"]
    assert result["attachments"] == [{"name": "聘用通知书.pdf"}]
    assert service.fixture.client.downloads[-1] == ("offer_specific", {"table_id": "应聘记录", "field_id": "fld_offer", "record_id": "rec_app"})


def test_send_logs_before_smtp_and_reuses_permanent_receipt(service):
    confirmation = preview(service)["confirmation_id"]
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": "sent"}
    assert len(service.fixture.sends) == len(service.fixture.client.creates) == 1
    log = next(iter(service.fixture.client.rows["操作任务与发送记录"].values()))
    assert log["状态"] == "成功" and log["收件人"] == "candidate@example.com"
    assert log["关联应聘"] == ["rec_app"] and log["模板版本"] == ["rec_template"]
    assert log["外部结果标识"] == "SMTP服务器已接受"
    assert service.send("ou_hr", "rec_app", preview(service)["confirmation_id"]) == {"status": "sent"}
    assert len(service.fixture.sends) == 1


def test_other_hr_same_business_preview_does_not_send_twice(service):
    first = preview(service)["confirmation_id"]
    service.send("ou_hr", "rec_app", first)
    second = preview(service, open_id="ou_other")["confirmation_id"]
    assert second != first and service.send("ou_other", "rec_app", second) == {"status": "sent"}
    assert len(service.fixture.sends) == 1


@pytest.mark.parametrize("mutate", [
    lambda f: f.context["candidate"].update(email="changed@example.com"),
    lambda f: f.context["interviews"][0].update(location="会议室"),
    lambda f: f.client.rows["邮件模板"]["rec_template"].update(正文纯文本="已更新 {{candidate_name}}"),
    lambda f: f.config.__setitem__(0, f.config[0]._replace(host="new.smtp.example.com")),
])
def test_send_rechecks_recipient_schedule_template_and_smtp_target(service, mutate):
    confirmation = preview(service)["confirmation_id"]
    mutate(service.fixture)
    with pytest.raises(HTTPException) as caught:
        service.send("ou_hr", "rec_app", confirmation)
    assert caught.value.status_code == 409 and not service.fixture.sends


def test_expired_preview_cannot_send_but_completed_receipt_still_reads(service):
    confirmation = preview(service)["confirmation_id"]
    key = f"{service.prefix}:preview:{confirmation}"
    value = json.loads(service.fixture.redis.values[key])
    value["expires_at"] = 0
    service.fixture.redis.values[key] = json.dumps(value)
    with pytest.raises(HTTPException):
        service.send("ou_hr", "rec_app", confirmation)
    value["expires_at"] = 10**20
    service.fixture.redis.values[key] = json.dumps(value)
    service.send("ou_hr", "rec_app", confirmation)
    value["expires_at"] = 0
    service.fixture.redis.values[key] = json.dumps(value)
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": "sent"}


def test_smtp_unknown_is_isolated_after_repreview(service):
    def uncertain(*args, **kwargs):
        service.fixture.sends.append((args, kwargs))
        raise TimeoutError("lost after DATA")
    service.sender = uncertain
    confirmation = preview(service)["confirmation_id"]
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": "unknown"}
    assert service.send("ou_hr", "rec_app", preview(service)["confirmation_id"]) == {"status": "unknown"}
    assert len(service.fixture.sends) == 1
    log = next(iter(service.fixture.client.rows["操作任务与发送记录"].values()))
    assert log["状态"] == "结果待核对" and log["失败数量"] == 0 and log["成功数量"] == 0


def test_revoked_user_cannot_read_prior_send_result(service):
    confirmation = preview(service)["confirmation_id"]
    service.send("ou_hr", "rec_app", confirmation)
    service.fixture.enabled.remove("ou_hr")
    with pytest.raises(HTTPException) as caught:
        service.send("ou_hr", "rec_app", confirmation)
    assert caught.value.status_code == 403 and len(service.fixture.sends) == 1


def test_attachment_cell_and_changed_bytes_reject(service):
    service.fixture.client.rows["邮件模板"]["rec_template"]["通用附件"] = [
        {"name": "面试说明.pdf", "file_token": "file_token", "type": "application/pdf"}]
    confirmation = preview(service)["confirmation_id"]
    assert service.fixture.client.downloads == [("file_token", {"table_id": "邮件模板", "field_id": "fld_attachment", "record_id": "rec_template"})]
    service.fixture.client.file = b"changed-content"
    with pytest.raises(HTTPException) as caught:
        service.send("ou_hr", "rec_app", confirmation)
    assert caught.value.status_code == 409 and not service.fixture.sends


def test_create_unknown_persisted_log_is_readback_before_first_smtp(service):
    confirmation = preview(service)["confirmation_id"]
    client = service.fixture.client
    client.create_error, client.persist_failed_create = FeishuError("timeout", outcome_unknown=True), True
    with pytest.raises(FeishuError):
        service.send("ou_hr", "rec_app", confirmation)
    assert not service.fixture.sends
    client.create_error = None
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": "sent"}
    assert len(client.creates) == len(service.fixture.sends) == 1


def test_create_unknown_absent_log_is_not_recreated_or_sent(service):
    confirmation = preview(service)["confirmation_id"]
    client = service.fixture.client
    client.create_error = FeishuError("timeout", outcome_unknown=True)
    with pytest.raises(FeishuError):
        service.send("ou_hr", "rec_app", confirmation)
    client.create_error = None
    with pytest.raises(HTTPException) as caught:
        service.send("ou_hr", "rec_app", confirmation)
    assert caught.value.status_code == 409 and len(client.creates) == 1 and not service.fixture.sends


def test_log_update_failure_does_not_trigger_second_smtp(service):
    confirmation = preview(service)["confirmation_id"]
    service.fixture.client.finish_error = True
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": "sent"}
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": "sent"}
    assert len(service.fixture.sends) == 1
    service.fixture.client.finish_error = False
    service.send("ou_hr", "rec_app", confirmation)
    assert next(iter(service.fixture.client.rows["操作任务与发送记录"].values()))["状态"] == "成功"


def test_success_releases_pending_so_new_content_can_be_sent(service):
    first = preview(service)["confirmation_id"]
    assert service.send("ou_hr", "rec_app", first) == {"status": "sent"}
    assert not any(":pending:" in key for key in service.fixture.redis.values)
    second = preview(service, interview({"contact_name": "另一位HR", "contact_phone": "13900000000"}))["confirmation_id"]
    assert second != first and service.send("ou_hr", "rec_app", second) == {"status": "sent"}
    assert len(service.fixture.sends) == 2


@pytest.mark.parametrize("status,expected", [("成功", "sent"), ("执行中", "unknown")])
def test_existing_log_without_redis_receipt_never_resends(service, status, expected):
    confirmation = preview(service)["confirmation_id"]
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": "sent"}
    log = next(iter(service.fixture.client.rows["操作任务与发送记录"].values()))
    log["状态"] = status
    service.fixture.redis.values = {key: value for key, value in service.fixture.redis.values.items()
                                    if ":receipt:" not in key and ":pending:" not in key}
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": expected}
    assert len(service.fixture.sends) == len(service.fixture.client.creates) == 1
    if expected == "unknown":
        changed = preview(service, interview({"contact_name": "另一个HR", "contact_phone": "13900000000"}))["confirmation_id"]
        with pytest.raises(HTTPException, match="结果待核对"):
            service.send("ou_hr", "rec_app", changed)


@pytest.mark.parametrize("kind,template", [("offer", "rec_offer"), ("onboarding", "rec_offer")])
def test_non_interview_kind_rejects_arbitrary_interview_id(service, kind, template):
    body = CandidateEmailPreview(kind=kind, expected_stage="待联系", mailbox_id="rec_mailbox",
        template_id=template, interview_id="rec_other", variables={})
    with pytest.raises(HTTPException, match="无需关联面试轮次"):
        preview(service, body)
    assert not service.fixture.sends


@pytest.mark.parametrize("method,purpose,location,meeting_url", [
    ("线下", "interview_schedule_initial", "办公室", False),
    ("线上", "interview_schedule_offline", "https://meeting.example.com", False),
    ("线上", "interview_schedule_initial", "还没创建会议", True),
])
def test_interview_template_requires_matching_method_and_real_online_link(service, method, purpose, location, meeting_url):
    service.fixture.context["interviews"][0].update(method=method, location=location)
    template = service.fixture.client.rows["邮件模板"]["rec_template"]
    template["用途编码"] = purpose
    if meeting_url:
        template["正文纯文本"] = "{{candidate_name}} {{meeting_url}}"
        template["允许变量"] = json.dumps(["candidate_name", "meeting_url", "contact_phone", "contact_name"])
    with pytest.raises(HTTPException) as caught:
        preview(service)
    assert caught.value.status_code == 422 and not service.fixture.sends


def test_required_automatic_variable_needs_real_content(service):
    template = service.fixture.client.rows["邮件模板"]["rec_template"]
    template["允许变量"] = json.dumps(["candidate_name", "job_title", "start_time", "contact_name", "contact_phone", "company_name"])
    template["必填变量"] = '["company_name"]'
    with pytest.raises(HTTPException, match="必填变量"):
        preview(service)


def test_offer_requires_current_candidate_specific_attachment(service):
    body = CandidateEmailPreview(kind="offer", expected_stage="待联系", mailbox_id="rec_mailbox",
        template_id="rec_offer", variables={"salary": "300", "start_date_cn": "2026年12月10日"})
    with pytest.raises(HTTPException, match="专属 Offer"):
        preview(service, body)
    assert not service.fixture.sends


def test_unknown_cannot_be_bypassed_by_changed_content_or_another_hr(service):
    def uncertain(*_args, **_kwargs):
        service.fixture.sends.append(True)
        raise TimeoutError("uncertain")
    service.sender = uncertain
    first = preview(service)["confirmation_id"]
    assert service.send("ou_hr", "rec_app", first) == {"status": "unknown"}
    second = preview(service, interview({"contact_name": "另一位HR", "contact_phone": "13900000000"}),
                     open_id="ou_other")["confirmation_id"]
    assert second != first
    with pytest.raises(HTTPException, match="结果待核对"):
        service.send("ou_other", "rec_app", second)
    assert len(service.fixture.sends) == 1


def test_sending_checkpoint_recovers_unknown_without_smtp(service):
    confirmation = preview(service)["confirmation_id"]
    value = json.loads(service.fixture.redis.values[f"{service.prefix}:preview:{confirmation}"])
    service.fixture.redis.set(f'{service.prefix}:receipt:{value["event_id"]}', json.dumps({"status": "sending"}))
    assert service.send("ou_hr", "rec_app", confirmation) == {"status": "unknown"}
    assert not service.fixture.sends


@pytest.mark.parametrize("field,value", [
    ("允许变量", '["candidate_name"]'), ("允许变量", "not-json"),
    ("正文纯文本", "{{unclosed}} {{contact_name.bad}}"),
    ("正文纯文本", [{"type": "unknown", "text": "unsafe"}]),
])
def test_template_rejects_undeclared_malformed_or_unobserved_fields(service, field, value):
    service.fixture.client.rows["邮件模板"]["rec_template"][field] = value
    with pytest.raises(HTTPException) as caught:
        preview(service)
    assert caught.value.status_code == 422


def test_template_attachment_size_limit_prevents_send(service):
    service.fixture.client.rows["邮件模板"]["rec_template"]["通用附件"] = [
        {"name": "large.pdf", "file_token": "large_token"}]
    service.fixture.client.file = b"x" * (20 * 1024 * 1024 + 1)
    with pytest.raises(HTTPException, match="20 MiB"):
        preview(service)
    assert not service.fixture.sends


def test_options_without_mailbox_service_reports_configuration_gap(service):
    service.mailboxes = None
    options = service.options("ou_hr", "rec_app")
    assert options["available"] is False and options["mailboxes"] == []
    with pytest.raises(HTTPException) as caught:
        preview(service)
    assert caught.value.status_code == 503
