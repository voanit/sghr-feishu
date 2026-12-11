import json
import threading
from contextvars import ContextVar
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.integrations.feishu import FeishuError
from app.services.feishu_login import FeishuLogin
from app.services.feishu_recruitment import RecruitmentError, mailbox_scope
from app.services.feishu_skill_api import create_skill_app
from app.services.feishu_training_camp import TrainingCamp
from app.services.feishu_web_resumes import create_web_resume_router


class Base:
    relations = {"邮箱连接": "邮箱连接", "关联简历": "简历版本", "关联应聘": "应聘记录", "关联候选人": "候选人"}

    def __init__(self):
        me = [{"id": "ou_mine"}]
        mailbox = {"用途": "收件", "迁入启用": True, "归属确认状态": "已确认"}
        self.tables = {
            "邮箱连接": {
                "rec_mine": {**mailbox, "飞书所有人": me, "邮箱地址": "mine@example.com"},
                "rec_other": {**mailbox, "飞书所有人": [{"id": "ou_other"}], "邮箱地址": "other@example.com"},
            },
            "投递来源": {
                "rec_source": {"邮箱连接": ["rec_mine"], "关联简历": ["rec_resume"], "关联应聘": ["rec_app"]},
                # 简历/应聘可以服务多个来源，来源邮箱仍须分别核权。
                "rec_other_source": {"邮箱连接": ["rec_other"], "关联简历": ["rec_resume"], "关联应聘": ["rec_app"]},
            },
            "简历版本": {"rec_resume": {"可访问人员": me, "关联候选人": ["rec_candidate"],
                "姓名": {"type": 1, "value": [{"type": "text", "text": "测试候选人"}]},
                "原始文件名": "resume.pdf", "简历附件": [{"name": "resume.pdf", "file_token": "asset1", "type": "application/pdf"}]}},
            "应聘记录": {"rec_app": {"可访问人员": me, "阶段": "待联系", "流程状态": "进行中"}},
            "候选人": {"rec_candidate": {"可访问人员": me, "姓名": "测试候选人"}},
        }
        self.writes = []
        self.downloads = []
        self.source_filters = []
        self.searched_tables = []
        self.creates = []
        self.create_error = None
        self.persist_failed_create = False
        self.update_error = None
        self.persist_failed_update = False
        self.batch_reads = []

    def search_records(self, table, filter=None, page_size=100, *, field_names):
        self.searched_tables.append(table)
        if table == "投递来源":
            self.source_filters.append(filter)
        records = []
        for key, fields in self.tables[table].items():
            fields = deepcopy(fields)
            for name in self.relations.keys() & fields.keys():
                fields[name] = {"link_record_ids": fields[name]}
            records.append({"record_id": key, "fields": fields})
        return records

    def get_record(self, table, key):
        fields = deepcopy(self.tables[table][key])
        for name in self.relations.keys() & fields.keys():
            fields[name] = [{"type": "text", "table_id": self.relations[name], "record_ids": fields[name]}]
        return {"record_id": key, "fields": fields}

    def get_records(self, table, record_ids):
        self.batch_reads.append((table, list(record_ids)))
        return [self.get_record(table, record_id) for record_id in dict.fromkeys(record_ids)
                if record_id in self.tables[table]]

    def update_record(self, table, key, fields):
        self.writes.append((table, key))
        if self.update_error and not self.persist_failed_update:
            raise self.update_error
        self.tables[table][key].update(fields)
        if self.update_error:
            raise self.update_error
        return self.get_record(table, key)

    def create_record(self, table, fields):
        self.creates.append((table, deepcopy(fields)))
        key = f"rec_created_{len(self.creates)}"
        if not self.create_error or self.persist_failed_create:
            self.tables[table][key] = deepcopy(fields)
        if self.create_error:
            raise self.create_error
        return self.get_record(table, key)

    def download_bitable_file(self, file_token, *, table_id, field_id, record_id):
        self.downloads.append((file_token, table_id, field_id, record_id))
        return b"%PDF-1.4\nexample"

    def bitable_attachment_url(self, file_token, *, table_id, field_id, record_id):
        self.downloads.append((file_token, table_id, field_id, record_id))
        return f"https://attachments.feishu.cn/{file_token}"


def site(base=None, *, notification_chat_id="", role="招聘专员"):
    base = Base() if base is None else base
    pending = {}

    class Lock:
        def reacquire(self):
            return True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def set_pending(key, value, nx=False, ex=None):
        if nx and key in pending:
            return False
        pending[key] = value
        return True

    redis = SimpleNamespace(lock=lambda *args, **kwargs: Lock(), get=pending.get,
                            set=set_pending,
                            delete=lambda key: pending.pop(key, None))
    runtime = SimpleNamespace(client=base, redis=redis, prefix="test", base_url="https://team.feishu.cn/wiki/recruitment",
                              tenant_key="tenant", members_table="招聘成员与权限",
                              _member=lambda *_: {"招聘角色": role},
                              _schema=lambda *args: {"简历附件": {"field_id": "fld_file"},
                                                    "阶段": {"property": {"options": [{"name": "待联系"}, {"name": "已联系"}, {"name": "待面试"}]}},
                                                    "面试确认": {"property": {"options": [{"name": "未确认"}, {"name": "确认参加"}, {"name": "不参加"}]}},
                                                    "关联应聘": {"property": {"table_id": "应聘记录"}},
                                                    "面试方式": {"property": {"options": [{"name": "线上"}, {"name": "线下"}, {"name": "电话"}]}},
                                                    "状态": {"property": {"options": [{"name": "已安排"}]}},
                                                    "结果": {"property": {"options": [{"name": "待反馈"}]}},
                                                    "日程状态": {"property": {"options": [{"name": "未创建"}]}}})

    def principal(request: Request):
        if not request.cookies.get("session"):
            raise HTTPException(401)
        return "ou_mine"

    def require_origin(request: Request):
        if request.headers.get("origin") != "https://hr.example.com":
            raise HTTPException(403)

    app = FastAPI()

    @app.exception_handler(FeishuError)
    async def feishu_error(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    app.include_router(create_web_resume_router(runtime, tables={key: key for key in base.tables},
        principal=principal, require_origin=require_origin, connections={}, pull=None, job=None,
        notification_chat_id=notification_chat_id))
    app.state.pending = pending
    app.state.runtime = runtime
    return TestClient(app, cookies={"session": "fake"}, headers={"Origin": "https://hr.example.com"}, follow_redirects=False), base


def test_my_mailbox_controls_list_and_feishu_record_link_even_for_shared_resume():
    client, base = site()
    response = client.get("/resumes")
    assert response.status_code == 200
    data = response.json()
    assert [item["source_id"] for item in data["items"]] == ["rec_source"]

    assert [box["email"] for box in data["mailboxes"]] == ["mine@example.com"]
    assert base.source_filters == [{"conjunction": "or", "conditions": [
        {"field_name": "邮箱连接", "operator": "contains", "value": ["rec_mine"]},
    ]}]
    assert data["items"][0]["candidate_name"] == "测试候选人"
    assert all(table != "候选人" for table, _ in base.batch_reads)
    assert "file_token" not in response.text
    assert client.get("/resumes/rec_other_source/attachments/0").status_code == 404
    assert base.downloads == []
    attachment = client.get("/resumes/rec_source/attachments/0")
    feishu_url = f"https://team.feishu.cn/wiki/recruitment?{urlencode({'table': '简历版本', 'record': 'rec_resume'})}"
    assert attachment.status_code == 303
    assert attachment.headers["location"] == feishu_url
    assert data["items"][0]["attachments"] == [{"name": "resume.pdf", "url": feishu_url}]
    assert base.downloads == []
    base.tables["简历版本"]["rec_resume"]["可访问人员"] = []
    assert client.get("/resumes/rec_source/attachments/0").status_code == 303
    assert client.get("/resumes").json()["total"] == 1


def test_resume_snapshot_rechecks_member_and_manual_refresh_reads_live_data():
    client, base = site()
    checks = []
    client.app.state.runtime._member = lambda user: checks.append(user) or {"招聘角色": "招聘专员"}
    assert client.get("/resumes").json()["total"] == 1
    reads = len(base.batch_reads)
    base.tables["投递来源"]["rec_new_source"] = deepcopy(base.tables["投递来源"]["rec_source"])
    assert client.get("/resumes").json()["total"] == 1
    assert len(base.batch_reads) == reads
    assert checks == ["ou_mine", "ou_mine"]
    assert client.get("/resumes?fresh=true").json()["total"] == 2
    assert len(base.batch_reads) > reads
    client.app.state.runtime._member = lambda _: (_ for _ in ()).throw(HTTPException(403, "成员已停用"))
    assert client.get("/resumes").status_code == 403


def test_resume_snapshot_generation_change_invalidates_cached_rows():
    client, base = site()
    assert client.get("/resumes").json()["total"] == 1
    base.tables["投递来源"]["rec_new_source"] = deepcopy(base.tables["投递来源"]["rec_source"])
    client.app.state.pending["test:web-read-generation"] = "new-intake"
    assert client.get("/resumes").json()["total"] == 2

@pytest.mark.parametrize("formula", [None, {"type": 1, "value": []}])
def test_resume_list_empty_name_formula_is_blank_without_candidate_lookup(formula):
    client, base = site()
    base.tables["简历版本"]["rec_resume"]["姓名"] = formula
    assert client.get("/resumes").json()["items"][0]["candidate_name"] == ""
    assert all(table != "候选人" for table, _ in base.batch_reads)


@pytest.mark.parametrize("formula", [
    "候选人", {"type": True, "value": []}, {"type": 2, "value": []}, {"type": 1, "value": None},
    {"type": 1, "value": [{"type": "url", "text": "候选人"}]},
    {"type": 1, "value": [{"type": "text"}]}, {"type": 1, "value": [{"type": "text", "text": 123}]},
])
def test_resume_list_rejects_unobserved_name_formula_shapes(formula):
    client, base = site()
    base.tables["简历版本"]["rec_resume"]["姓名"] = formula
    with pytest.raises(RecruitmentError, match="招聘表文本字段格式不符"):
        client.get("/resumes")
    assert all(table != "候选人" for table, _ in base.batch_reads)


def test_resume_uses_verified_standard_position_and_filters_category_before_paging():
    base = Base()
    base.relations = {**base.relations, "岗位": "岗位库"}
    base.tables["岗位库"] = {
        "rec_android": {"标准名称": "安卓开发", "岗位类别": "技术", "状态": "启用", "核实状态": "已核实"},
        "rec_raw": {"标准名称": "高级Android开发工程师", "岗位类别": "技术", "状态": "启用",
                    "核实状态": "自动创建／待核实"},
    }
    source = base.tables["投递来源"]["rec_source"]
    source["原始职位名"] = "高级Android开发工程师"
    application = base.tables["应聘记录"]["rec_app"]
    application["岗位"] = ["rec_android"]
    client, _ = site(base)
    item = client.get("/resumes?category=技术").json()["items"][0]
    assert item["position_title"] == "安卓开发"
    assert item["position_category"] == "技术"
    assert item["original_position_title"] == "高级Android开发工程师"
    assert client.get("/resumes?q=安卓").json()["total"] == 1
    assert client.get("/resumes?q=高级Android").json()["total"] == 1
    assert client.get("/resumes?category=教研").json()["total"] == 0
    application["岗位"] = ["rec_raw"]
    unresolved = client.get("/resumes").json()["items"][0]
    assert unresolved["position_title"] == unresolved["position_category"] == ""
    assert unresolved["original_position_title"] == "高级Android开发工程师"
    assert client.get("/resumes?category=技术&fresh=true").json()["total"] == 0
    base.tables["岗位库"]["rec_android"]["归并目标"] = ["rec_raw"]
    application["岗位"] = ["rec_android"]
    assert client.get("/resumes").json()["items"][0]["position_title"] == ""


@pytest.mark.parametrize("role", ["招聘专员", "面试官", "管理层查看"])
def test_my_resumes_aggregate_linked_inboxes_independently_of_intake_settings(role):
    client, base = site(role=role)
    mailboxes = base.tables["邮箱连接"]
    # 展示只按收件用途和飞书人员关联，迁入开关、归属确认仅影响重新收件。
    mailboxes["rec_mine"]["迁入启用"] = False
    mailboxes["rec_second"] = {**mailboxes["rec_mine"], "邮箱地址": "second@example.com", "迁入启用": True,
                               "归属确认状态": "待确认", "飞书所有人": [{"id": "ou_other"}, {"id": "ou_mine"}]}
    mailboxes["rec_sender"] = {**mailboxes["rec_mine"], "邮箱地址": "sender@example.com", "用途": "发件"}
    sources = base.tables["投递来源"]
    sources["rec_second_source"] = {**sources["rec_source"], "邮箱连接": ["rec_second"]}
    sources["rec_sender_source"] = {**sources["rec_source"], "邮箱连接": ["rec_sender"]}

    response = client.get("/resumes")
    assert response.status_code == 200
    data = response.json()
    assert data["mailboxes"] == [
        {"id": "rec_mine", "email": "mine@example.com", "can_pull": False,
         "owners": [{"id": "ou_mine", "name": ""}]},
        {"id": "rec_second", "email": "second@example.com", "can_pull": False,
         "owners": [{"id": "ou_other", "name": ""}, {"id": "ou_mine", "name": ""}]},
    ]
    assert data["total"] == len(data["items"]) == 2
    assert {(item["source_id"], item["mailbox_id"]) for item in data["items"]} == {
        ("rec_source", "rec_mine"), ("rec_second_source", "rec_second"),
    }
    assert base.source_filters == [{"conjunction": "or", "conditions": [
        {"field_name": "邮箱连接", "operator": "contains", "value": ["rec_mine"]},
        {"field_name": "邮箱连接", "operator": "contains", "value": ["rec_second"]},
    ]}]

    filtered = client.get("/resumes", params={"mailbox_id": "rec_second"}).json()
    assert filtered["total"] == 1
    assert [item["source_id"] for item in filtered["items"]] == ["rec_second_source"]
    assert filtered["mailboxes"] == data["mailboxes"]
    assert client.get("/resumes/rec_source/attachments/0").status_code == 303
    assert client.get("/resumes/rec_second_source/attachments/0").status_code == 303
    assert client.get("/resumes/rec_sender_source/attachments/0").status_code == 404

    base.tables["简历版本"]["rec_resume"]["可访问人员"] = []
    all_resumes = client.get("/resumes?scope=all").json()
    assert all_resumes["total"] == 3
    assert {box["id"] for box in all_resumes["mailboxes"]} == {"rec_mine", "rec_second", "rec_other"}
    assert client.get("/resumes/rec_other_source/attachments/0?scope=all").status_code == 303
    assert client.get("/resumes/rec_sender_source/attachments/0?scope=all").status_code == 404
    # 查看全部不会授予他人邮箱的采集或阶段修改权限。
    response = client.patch("/resumes/rec_other_source/stage", json={"stage": "已联系", "expected_stage": "待联系"})
    assert response.status_code == (404 if role == "招聘专员" else 403)


def test_stage_update_checks_mailbox_record_access_and_previous_stage():
    client, base = site()
    body = {"stage": "已联系", "expected_stage": "待联系"}
    assert client.patch("/resumes/rec_other_source/stage", json=body).status_code == 404
    assert client.patch("/resumes/rec_source/stage", json=body,
                        headers={"Origin": "https://other.example.com"}).status_code == 403
    assert client.patch("/resumes/rec_source/stage", json={**body, "expected_stage": "暂缓"}).status_code == 409
    applications = base.tables["应聘记录"]
    applications["rec_same_stage"] = deepcopy(applications["rec_app"])
    source = base.tables["投递来源"]["rec_source"]
    source["关联应聘"] = ["rec_same_stage"]
    expected = {**body, "expected_application_id": "rec_app"}
    assert client.patch("/resumes/rec_source/stage", json=expected).status_code == 409
    assert not base.writes
    source["关联应聘"] = ["rec_app"]
    assert client.patch("/resumes/rec_source/stage", json=expected).json() == {"stage": "已联系", "phase": "进行中"}
    assert client.patch("/resumes/rec_source/stage", json=body).json() == {"stage": "已联系", "phase": "进行中"}
    assert base.writes == [("应聘记录", "rec_app")]
    base.tables["应聘记录"]["rec_app"]["可访问人员"] = []
    assert client.patch("/resumes/rec_source/stage", json=body).status_code == 404


def test_resume_list_keeps_sources_without_readable_resume_versions():
    client, base = site()
    sources = base.tables["投递来源"]
    sources["rec_pending"] = {"邮箱连接": ["rec_mine"], "处理状态": "待处理"}
    sources["rec_missing"] = {**sources["rec_source"], "关联简历": ["rec_unreadable"], "处理状态": "失败待重试"}

    data = client.get("/resumes").json()
    items = {item["source_id"]: item for item in data["items"]}
    assert data["total"] == 3
    assert items["rec_pending"]["source_status"] == "待处理"
    assert "application" not in items["rec_pending"]
    assert items["rec_missing"]["application"] == {"id": "rec_app", "stage": "待联系", "phase": "进行中"}
    for source_id in ("rec_pending", "rec_missing"):
        item = items[source_id]
        assert item["filename"] == item["candidate_name"] == item["parse_status"] == ""
        assert item["attachments"] == []
        assert not item["can_update_stage"]
    assert client.get("/resumes/rec_pending/attachments/0").status_code == 404
    assert client.patch("/resumes/rec_pending/stage", json={"stage": "已联系", "expected_stage": "待联系"}).status_code == 404
    base.tables["投递来源"] = {"rec_pending": sources["rec_pending"]}
    base.searched_tables.clear()
    assert client.get("/resumes?fresh=true").json()["total"] == 1
    assert base.searched_tables == ["邮箱连接", "投递来源"]


def test_unfiltered_resume_page_only_reads_current_source_relations_and_keeps_pending_total():
    base = hr_base()
    base.tables["投递来源"] = {}
    for index in range(4):
        base.tables["投递来源"][f"rec_source_{index}"] = {
            "邮箱连接": ["rec_mine"], "接收时间": index, "关联简历": [f"rec_resume_{index}"],
            "关联应聘": [f"rec_app_{index}"],
        }
        base.tables["简历版本"][f"rec_resume_{index}"] = {
            **base.tables["简历版本"]["rec_resume"], "关联候选人": [f"rec_candidate_{index}"],
            "姓名": {"type": 1, "value": [{"type": "text", "text": f"候选人{index}"}]},
            "原始文件名": f"resume-{index}.pdf", "解析文本": "长正文不进入列表响应",
        }
        base.tables["候选人"][f"rec_candidate_{index}"] = {"姓名": f"候选人{index}"}
        base.tables["应聘记录"][f"rec_app_{index}"] = {**base.tables["应聘记录"]["rec_app"]}
    base.tables["投递来源"]["rec_pending"] = {"邮箱连接": ["rec_mine"], "接收时间": 4, "处理状态": "待处理"}
    client, _ = site(base)

    response = client.get("/resumes?limit=2")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 5
    assert [item["source_id"] for item in data["items"]] == ["rec_pending", "rec_source_3"]
    reads = dict(base.batch_reads)
    assert reads["简历版本"] == ["rec_resume_3"] and reads["应聘记录"] == ["rec_app_3"]
    assert "候选人" not in reads and "岗位库" not in reads
    assert base.searched_tables == ["邮箱连接", "投递来源", "岗位库"]
    assert "长正文" not in response.text and not base.writes
    base.batch_reads.clear()
    searched = client.get("/resumes?q=候选人0&limit=1").json()
    assert searched["total"] == 1 and searched["items"][0]["source_id"] == "rec_source_0"
    assert len(dict(base.batch_reads)["简历版本"]) == 4


def test_resume_related_table_reads_are_parallel_and_keep_request_context():
    base = hr_base()
    client, _ = site(base)
    original_get, original_search = base.get_records, base.search_records
    first = threading.Barrier(3)
    marker = ContextVar("resume_parallel_request", default="missing")
    observed = []

    def read(table, record_ids):
        if record_ids:
            observed.append(marker.get())
            if table in {"简历版本", "应聘记录"}:
                first.wait(timeout=3)
        return original_get(table, record_ids)

    def search(table, *args, **kwargs):
        if table == "岗位库":
            observed.append(marker.get())
            first.wait(timeout=3)
        return original_search(table, *args, **kwargs)

    base.get_records, base.search_records = read, search

    @client.app.middleware("http")
    async def request_context(request, call_next):
        token = marker.set("current-request")
        try:
            return await call_next(request)
        finally:
            marker.reset(token)

    response = client.get("/resumes")
    assert response.status_code == 200
    assert observed == ["current-request"] * 3


def test_progress_lists_application_scope_and_interview_participation():
    base = Base()
    me = [{"id": "ou_mine", "name": "本人"}]
    other = [{"id": "ou_other", "name": "其他同事"}]
    base.relations = {**base.relations, "候选人": "候选人", "岗位": "岗位库"}
    base.tables["岗位库"] = {"rec_job": {"标准名称": "数据分析师", "岗位类别": "技术", "状态": "启用", "核实状态": "已核实"}}
    original = base.tables["应聘记录"]["rec_app"]
    original.update({"候选人": ["rec_candidate"], "岗位": ["rec_job"], "招聘负责人": other,
                     "最近跟进": [{"type": "text", "text": "已发送面试邀请"}], "下次跟进时间": 1796198400000})
    base.tables["应聘记录"].update({
        "rec_collab": {"协作人": me}, "rec_unrelated": {"可访问人员": me}, "rec_source_only": {"可访问人员": me},
    })
    sources = base.tables["投递来源"]
    sources["rec_same_application"] = dict(sources["rec_source"])
    sources["rec_other_only"] = {**sources["rec_other_source"], "关联应聘": ["rec_unrelated"]}
    sources["rec_source_only"] = {"邮箱连接": ["rec_mine"], "关联应聘": ["rec_source_only"]}
    base.tables["面试记录"] = {
        "rec_interview": {"关联应聘": ["rec_app"], "面试官": other, "面试方式": "线上", "状态": "已安排",
                          "开始时间": 1796198400000, "结束时间": 1796202000000, "结果": "待反馈",
                          "地点或会议链接": "会议室", "评价": [{"type": "text", "text": "反馈摘要"}]},
        "rec_assigned": {"关联应聘": ["rec_unrelated"], "面试官": me},
        "rec_other_interview": {"关联应聘": ["rec_unrelated"], "面试官": other},
    }
    client, _ = site(base)

    response = client.get("/applications")
    assert response.status_code == 200
    data = response.json()
    items = {item["id"]: item for item in data["items"]}
    assert data["total"] == 3
    assert items.keys() == {"rec_app", "rec_collab", "rec_source_only"}
    application = items["rec_app"]
    assert application["owners"] == other
    assert application["source_id"] in {"rec_source", "rec_same_application"}
    assert application["can_update_stage"]
    assert not items["rec_source_only"]["can_update_stage"] and "source_id" not in items["rec_source_only"]
    assert application["candidate_name"] == "测试候选人" and application["position_title"] == "数据分析师"
    assert application["position_category"] == "技术"
    assert application["last_followup"] == "已发送面试邀请" and application["next_followup_at"] == 1796198400000
    assert data["stage_options"] == ["待联系", "已联系", "待面试"]
    assert client.get("/applications?q=数据分析").json()["total"] == 1
    assert client.get("/applications?category=技术").json()["total"] == 1
    assert client.get("/applications?category=教研").json()["total"] == 0
    total = client.get("/applications?scope=all").json()
    unrelated = next(item for item in total["items"] if item["id"] == "rec_unrelated")
    assert total["total"] == 4 and "source_id" not in unrelated and not unrelated["can_update_stage"]

    response = client.get("/interviews?limit=1")
    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert response.json()["items"] == [{
        "id": "rec_interview", "application_id": "rec_app", "candidate_name": "测试候选人", "position_title": "数据分析师",
        "position_category": "技术",
        "interviewers": other, "method": "线上", "location": "会议室", "status": "已安排", "result": "待反馈",
        "feedback": "反馈摘要", "start_at": 1796198400000, "end_at": 1796202000000,
        "confirmation": "未确认", "application_stage": "待联系", "can_manage_actions": True,
        "feishu_url": "https://team.feishu.cn/wiki/recruitment?table=面试记录&record=rec_interview",
    }]
    assert client.get("/interviews?limit=1&page=2").json()["items"][0]["id"] == "rec_assigned"
    assert client.get("/interviews?scope=all").json()["total"] == 3
    assert client.get("/interviews?category=技术").json()["total"] == 1
    assert client.get("/interviews?category=教研").json()["total"] == 0
    assert not base.writes


def test_extra_table_configuration_does_not_block_resume_list():
    client, _ = site()
    assert client.get("/resumes").status_code == 200
    assert client.get("/applications").status_code == 503
    assert client.get("/interviews").status_code == 503


def hr_base():
    base = Base()
    base.relations = {**base.relations, "候选人": "候选人", "岗位": "岗位库"}
    base.tables["岗位库"] = {"rec_job": {"标准名称": "数据分析师", "岗位类别": "技术",
                                      "状态": "启用", "核实状态": "已核实"}}
    base.tables["应聘记录"]["rec_app"].update({
        "候选人": ["rec_candidate"], "岗位": ["rec_job"], "招聘负责人": [{"id": "ou_mine", "name": "本人"}],
    })
    base.tables["候选人"]["rec_candidate"].update({"邮箱": "candidate@example.com", "手机号": "13800000000"})
    base.tables["面试记录"] = {
        "rec_interview": {"关联应聘": ["rec_app"], "面试官": [{"id": "ou_other", "name": "面试官"}],
                          "开始时间": 1796198400000, "结束时间": 1796202000000, "面试方式": "线上",
                          "地点或会议链接": "https://meeting.example.com/test", "状态": "已安排", "结果": "待反馈"},
    }
    base.tables["招聘成员与权限"] = {
        "rec_member": {"企业标识": "tenant", "应用内用户标识": "ou_other", "启用": True,
                       "招聘角色": "面试官", "飞书人员": [{"id": "ou_other", "name": "面试官"}]},
        "rec_disabled": {"企业标识": "tenant", "应用内用户标识": "ou_disabled", "启用": False,
                         "招聘角色": "面试官"},
        "rec_external": {"企业标识": "other", "应用内用户标识": "ou_external", "启用": True,
                         "招聘角色": "面试官"},
    }
    return base


def test_hr_context_and_application_stage_authorize_current_participants():
    base = hr_base()
    application = base.tables["应聘记录"]["rec_app"]
    application["可访问人员"] = []
    client, _ = site(base)
    context = client.get("/applications/rec_app/hr-context").json()
    assert context["can_manage"]
    assert context["candidate"] == {"name": "测试候选人", "email": "candidate@example.com", "phone": "13800000000"}
    assert context["confirmation_options"] == ["未确认", "确认参加", "不参加"]
    assert "access" not in context
    assert context["notification_channels"][1]["available"] is False
    body = {"stage": "已联系", "expected_stage": "待联系"}
    assert client.patch("/applications/rec_app/stage", json={**body, "expected_stage": "错误"}).status_code == 409
    assert client.patch("/applications/rec_app/stage", json=body).json() == {"stage": "已联系", "phase": "进行中"}
    assert client.patch("/applications/rec_app/stage", json=body).status_code == 200
    assert base.writes == [("应聘记录", "rec_app")]
    application["招聘负责人"] = []
    assert client.get("/applications/rec_app/hr-context").status_code == 403
    assert client.patch("/applications/rec_app/stage", json=body).status_code == 403
    application["协作人"] = [{"id": "ou_mine"}]
    assert client.get("/applications/rec_app/hr-context").status_code == 200
    for role in ["面试官", "管理层查看"]:
        viewer, _ = site(base, role=role)
        assert viewer.get("/applications/rec_app/hr-context").status_code == 403
        assert viewer.patch("/applications/rec_app/stage", json=body).status_code == 403
        assert viewer.post("/applications/rec_app/notifications/preview", json={
            "kind": "onboarding", "expected_stage": "待联系", "start_at": 1796198400000,
        }).status_code == 403


def test_training_camp_updates_exact_resume_and_checks_current_values_permissions_and_retries():
    base = hr_base()
    base.relations["当前简历"] = "简历版本"
    base.tables["应聘记录"]["rec_app"]["当前简历"] = ["rec_resume"]
    base.tables["候选人管理"] = {
        "rec_roster": {"原简历记录ID": "rec_resume", "原应聘记录ID": "rec_app",
                       "是否参加集训营": "待确认"},
        # 同名候选人的集训营历史通过记录 ID 区分，不能按姓名匹配。
        "rec_other_roster": {"姓名": "测试候选人", "原集训营记录ID": "rec_source_camp",
                             "是否参加集训营": "不参加"},
    }
    client, _ = site(base)
    runtime = client.app.state.runtime
    schema = runtime._schema
    runtime._schema = lambda table, required: ({"是否参加集训营": {"property": {"options": [
        {"name": name} for name in ["待确认", "参加", "不参加"]
    ]}}} if table == "候选人管理" else schema(table, required))
    url = "/applications/rec_app/training-camp"
    context = client.get("/applications/rec_app/hr-context").json()["training_camp"]
    assert context["candidate_id"] == "rec_roster"
    assert context["attendance"] == "待确认"
    body = {"candidate_id": "rec_roster", "attendance": "参加", "expected_attendance": "待确认",
            "starts_at": 1797868800000}
    assert client.patch(url, json={**body, "candidate_id": "rec_other_roster"}).status_code == 409
    assert client.patch(url, json={**body, "expected_attendance": "不参加"}).status_code == 409
    assert client.patch(url, json={**body, "attendance": "错误"}).status_code == 422
    response = client.patch(url, json=body)
    assert response.status_code == 200
    assert response.json()["attendance"] == "参加"
    assert response.json()["starts_at"] == 1797868800000
    assert base.tables["应聘记录"]["rec_app"]["阶段"] == "待联系"
    assert base.tables["候选人管理"]["rec_other_roster"]["是否参加集训营"] == "不参加"
    assert client.patch(url, json=body).status_code == 200
    assert base.writes == [("候选人管理", "rec_roster")]

    assert client.patch("/applications/rec_app/stage", json={"stage": "已联系", "expected_stage": "待联系"}).status_code == 200
    assert base.tables["候选人管理"]["rec_roster"]["招聘状态"] == "已沟通"
    # 同一简历对应新的岗位应聘时，沿用这一份候选人集训营设置。
    base.tables["应聘记录"]["rec_second_app"] = deepcopy(base.tables["应聘记录"]["rec_app"])
    second = client.get("/applications/rec_second_app/hr-context").json()["training_camp"]
    assert second["candidate_id"] == "rec_roster"
    assert second["attendance"] == "参加"

    decline = {**body, "attendance": "不参加", "expected_attendance": "参加",
               "starts_at": None, "expected_starts_at": 1797868800000, "decline_reason": "时间冲突"}
    base.update_error = FeishuError("response lost", outcome_unknown=True)
    base.persist_failed_update = True
    response = client.patch(url, json=decline)
    assert response.status_code == 200
    assert response.json()["attendance"] == "不参加"
    assert response.json()["starts_at"] is None
    assert response.json()["decline_reason"] == "时间冲突"
    assert not any("training-camp:pending" in key for key in client.app.state.pending)

    base.tables["应聘记录"]["rec_app"].update({"可访问人员": [], "招聘负责人": []})
    assert client.patch(url, json=decline).status_code == 403
    assert base.writes[-1] == ("候选人管理", "rec_roster")


def test_candidate_roster_sync_reuses_feishu_attachment_and_preserves_existing_camp_settings():
    base = hr_base()
    base.tables["候选人管理"] = {}
    base.tables["投递来源"]["rec_source"].update({"渠道": "BOSS", "接收时间": 1797868800000})
    client, _ = site(base)
    runtime = client.app.state.runtime
    camp = TrainingCamp(runtime, tables={name: name for name in base.tables})
    created = camp.sync_source("rec_source")
    fields = base.tables["候选人管理"][created["record_id"]]
    assert fields["原简历记录ID"] == "rec_resume"
    assert fields["原应聘记录ID"] == "rec_app"
    assert fields["姓名"] == "测试候选人"
    assert fields["简历附件"] == [{"file_token": "asset1"}]
    assert fields["来源人"] == [{"id": "ou_mine"}]
    assert fields["招聘状态"] == "待联系"
    fields.update({"是否参加集训营": "参加", "参加时间": 1797868800000})
    second = camp.sync_source("rec_other_source")
    assert second["record_id"] == created["record_id"]
    assert fields["是否参加集训营"] == "参加"
    assert fields["参加时间"] == 1797868800000
    assert len(base.creates) == 1
    assert base.downloads == []


def test_hr_context_parallel_reads_start_after_application_authorization():
    base = hr_base()
    authorization = threading.Barrier(2)
    details = threading.Barrier(6)
    original_get, original_search = base.get_record, base.search_records
    member_done, application_done = threading.Event(), threading.Event()
    observed = []

    def get(table, key):
        if table == "应聘记录":
            authorization.wait(timeout=3)
            result = original_get(table, key)
            application_done.set()
            return result
        elif table in {"候选人", "岗位库"}:
            assert member_done.is_set() and application_done.is_set()
            observed.append(table)
            details.wait(timeout=3)
        return original_get(table, key)

    def search(table, *args, **kwargs):
        if table == "面试记录":
            assert member_done.is_set() and application_done.is_set()
            observed.append(table)
            details.wait(timeout=3)
        elif table == "招聘成员与权限":
            assert member_done.is_set() and application_done.is_set()
            observed.append(table)
            details.wait(timeout=3)
        return original_search(table, *args, **kwargs)

    base.get_record, base.search_records = get, search
    client, _ = site(base)
    runtime = client.app.state.runtime
    original_member, original_schema = runtime._member, runtime._schema

    def member(open_id):
        authorization.wait(timeout=3)
        result = original_member(open_id)
        member_done.set()
        return result

    def schema(*args):
        assert member_done.is_set() and application_done.is_set()
        observed.append("字段定义")
        details.wait(timeout=3)
        return original_schema(*args)

    runtime._member, runtime._schema = member, schema

    assert client.get("/applications/rec_app/hr-context").status_code == 200
    assert sorted(observed) == sorted(["候选人", "岗位库", "面试记录", "招聘成员与权限", "字段定义", "字段定义"])


def test_interview_confirmation_is_independent_and_checks_stage_and_association():
    client, base = site(hr_base())
    body = {"application_id": "rec_app", "confirmation": "确认参加", "expected_confirmation": "未确认",
            "expected_stage": "待联系"}
    url = "/interviews/rec_interview/confirmation"
    assert client.patch(url, json={**body, "expected_stage": "错误"}).status_code == 409
    assert client.patch(url, json={**body, "expected_confirmation": "不参加"}).status_code == 409
    assert client.patch(url, json=body).json() == {"confirmation": "确认参加"}
    assert client.patch(url, json=body).json() == {"confirmation": "确认参加"}
    interview = base.tables["面试记录"]["rec_interview"]
    assert interview["状态"] == "已安排" and interview["结果"] == "待反馈"
    assert base.tables["应聘记录"]["rec_app"]["阶段"] == "待联系"
    assert base.writes == [("面试记录", "rec_interview")]
    for status in ["已取消", "已完成", "未到场"]:
        interview["状态"] = status
        assert client.patch(url, json={**body, "confirmation": "不参加", "expected_confirmation": "确认参加"}).status_code == 409
    interview["状态"] = "已安排"
    base.tables["应聘记录"]["rec_app"]["流程状态"] = "已结束"
    assert client.patch(url, json={**body, "confirmation": "不参加", "expected_confirmation": "确认参加"}).status_code == 409
    assert base.writes == [("面试记录", "rec_interview")]
    interview["关联应聘"] = ["rec_changed"]
    assert client.patch(url, json=body).status_code == 409


def schedule_body():
    return {"request_id": "schedule_request_0001", "expected_stage": "待联系", "round_name": "初试",
            "start_at": 1796198400000, "end_at": 1796202000000, "method": "线上",
            "location": "https://meeting.example.com/new", "interviewer_ids": ["ou_other"]}


def test_interview_schedule_creates_once_and_enables_confirmation_and_notification():
    base = hr_base()
    base.tables["面试记录"] = {}
    client, _ = site(base, notification_chat_id="oc_recruitment")
    context = client.get("/applications/rec_app/hr-context").json()
    assert context["interviewer_options"] == [{"id": "ou_other", "name": "面试官"}]
    assert context["interview_method_options"] == ["线上", "线下", "电话"]
    url = "/applications/rec_app/interviews"
    body = schedule_body()
    response = client.post(url, json=body)
    assert response.status_code == 200
    created = response.json()
    assert created["stage"] == "待面试" and created["phase"] == "进行中"
    interview_id = created["interview"]["id"]
    assert created["interview"]["confirmation"] == "未确认"
    assert len(base.creates) == 1 and len(base.writes) == 1
    assert client.post(url, json=body).json() == created
    assert len(base.creates) == 1 and len(base.writes) == 1
    assert client.post(url, json={**body, "location": "other"}).status_code == 409
    confirmation = {"application_id": "rec_app", "confirmation": "确认参加",
                    "expected_confirmation": "未确认", "expected_stage": "待面试"}
    assert client.patch(f"/interviews/{interview_id}/confirmation", json=confirmation).status_code == 200
    preview = client.post("/applications/rec_app/notifications/preview", json={
        "kind": "interview", "expected_stage": "待面试", "interview_id": interview_id,
    })
    assert preview.status_code == 200 and "确认参加" in preview.json()["body"]


def test_interview_schedule_checks_stage_permissions_people_and_time():
    client, base = site(hr_base())
    url = "/applications/rec_app/interviews"
    body = schedule_body()
    assert client.post(url, json={**body, "expected_stage": "changed"}).status_code == 409
    assert client.post(url, json={**body, "end_at": body["start_at"]}).status_code == 422
    for member_id in ["ou_disabled", "ou_external", "ou_unknown"]:
        assert client.post(url, json={**body, "interviewer_ids": [member_id]}).status_code == 422
    assert client.post(url, json={**body, "method": "guess"}).status_code == 422
    assert not base.creates and not base.writes
    base.tables["应聘记录"]["rec_app"]["可访问人员"] = []
    base.tables["应聘记录"]["rec_app"]["招聘负责人"] = []
    assert client.post(url, json=body).status_code == 403


def test_interview_schedule_marks_only_confirmed_unstarted_rejections():
    client, base = site(hr_base())
    url = "/applications/rec_app/interviews"
    body = schedule_body()
    base.tables["应聘记录"]["rec_app"]["阶段"] = "已联系"
    rejected = client.post(url, json=body)
    assert rejected.status_code == 409
    assert rejected.json()["schedule_request_state"] == "not_started"
    assert not base.creates and not client.app.state.pending

    body["expected_stage"] = "已联系"
    invalid_person = client.post(url, json={**body, "interviewer_ids": ["ou_unknown"]})
    assert invalid_person.status_code == 422
    assert invalid_person.json()["schedule_request_state"] == "not_started"
    assert not base.creates and not client.app.state.pending

    assert client.post(url, json=body).status_code == 200
    # 回执丢失也须按稳定面试编号核对，已有面试不能被标记为未开始并换号重建。
    client.app.state.pending.clear()
    base.tables["应聘记录"]["rec_app"]["阶段"] = "面试中"
    replay = client.post(url, json=body)
    assert replay.status_code == 409
    assert "schedule_request_state" not in replay.json()
    assert len(base.creates) == 1


def test_interview_schedule_unknown_creation_recovers_saved_row_without_second_create():
    client, base = site(hr_base())
    base.create_error = FeishuError("timeout", outcome_unknown=True)
    base.persist_failed_create = True
    url = "/applications/rec_app/interviews"
    body = schedule_body()
    assert client.post(url, json=body).status_code == 200
    assert client.post(url, json=body).status_code == 200
    assert len(base.creates) == 1


def test_interview_schedule_unknown_without_row_never_recreates_and_blocks_new_request():
    client, base = site(hr_base())
    base.create_error = FeishuError("timeout", outcome_unknown=True)
    url = "/applications/rec_app/interviews"
    body = schedule_body()
    assert client.post(url, json=body).status_code == 409
    assert "schedule_request_state" not in client.post(url, json=body).json()
    assert client.get("/applications/rec_app/hr-context").json()["pending_interview_schedule"] == body
    assert client.post(url, json=body).status_code == 409
    assert client.post(url, json={**body, "request_id": "schedule_request_0002"}).status_code == 409
    assert len(base.creates) == 1 and not base.writes


def test_interview_schedule_retries_only_stage_after_known_failure():
    client, base = site(hr_base())
    base.update_error = FeishuError("rejected", outcome_unknown=False)
    url = "/applications/rec_app/interviews"
    body = schedule_body()
    assert client.post(url, json=body).status_code == 502
    assert len(base.creates) == 1
    base.update_error = None
    assert client.post(url, json=body).json()["stage"] == "待面试"
    assert len(base.creates) == 1 and len(base.writes) == 2


def test_interview_schedule_known_create_failure_can_retry_and_success_replay_preserves_later_stage():
    client, base = site(hr_base())
    base.create_error = FeishuError("rejected", outcome_unknown=False)
    url = "/applications/rec_app/interviews"
    body = schedule_body()
    assert client.post(url, json=body).status_code == 502
    base.create_error = None
    response = client.post(url, json=body)
    assert response.status_code == 200
    assert len(base.creates) == 2 and len(base.writes) == 1
    base.tables["应聘记录"]["rec_app"]["阶段"] = "面试中"
    replay = client.post(url, json=body)
    assert replay.status_code == 200 and replay.json()["stage"] == "面试中"
    assert len(base.creates) == 2 and len(base.writes) == 1


def test_interview_schedule_rejects_terminal_or_paused_applications_without_writes():
    for stage in ["Offer", "待入职", "已入职", "不合适", "候选人放弃", "暂缓"]:
        base = hr_base()
        base.tables["应聘记录"]["rec_app"]["阶段"] = stage
        client, _ = site(base)
        response = client.post("/applications/rec_app/interviews", json={**schedule_body(), "expected_stage": stage})
        assert response.status_code == 409
        assert base.tables["应聘记录"]["rec_app"]["阶段"] == stage
        assert not base.creates and not base.writes
    base = hr_base()
    base.tables["应聘记录"]["rec_app"]["流程状态"] = "已结束"
    client, _ = site(base)
    assert client.post("/applications/rec_app/interviews", json=schedule_body()).status_code == 409
    assert not base.creates and not base.writes


def test_interview_schedule_recovery_keeps_receipt_without_advancing_cancelled_or_completed_interview():
    for interview_status in ["已取消", "已完成", "候选人未到"]:
        client, base = site(hr_base())
        base.update_error = FeishuError("rejected", outcome_unknown=False)
        url = "/applications/rec_app/interviews"
        assert client.post(url, json=schedule_body()).status_code == 502
        created_id = "rec_created_1"
        base.tables["面试记录"][created_id]["状态"] = interview_status
        base.update_error = None
        writes_before = len(base.writes)
        response = client.post(url, json=schedule_body())
        assert response.status_code == 409
        assert "应聘阶段未自动推进" in response.json()["detail"]
        assert base.tables["应聘记录"]["rec_app"]["阶段"] == "待联系"
        assert len(base.creates) == 1 and len(base.writes) == writes_before
        assert client.get("/applications/rec_app/hr-context").json()["pending_interview_schedule"] == schedule_body()


def test_interview_schedule_recovery_does_not_advance_application_after_it_closes():
    client, base = site(hr_base())
    base.update_error = FeishuError("rejected", outcome_unknown=False)
    url = "/applications/rec_app/interviews"
    assert client.post(url, json=schedule_body()).status_code == 502
    base.update_error = None
    base.tables["应聘记录"]["rec_app"].update({"阶段": "已入职", "流程状态": "已结束"})
    writes_before = len(base.writes)
    assert client.post(url, json=schedule_body()).status_code == 409
    assert base.tables["应聘记录"]["rec_app"]["阶段"] == "已入职"
    assert len(base.creates) == 1 and len(base.writes) == writes_before


def test_interview_schedule_unknown_stage_is_read_before_retry_and_does_not_recreate():
    client, base = site(hr_base())
    base.update_error = FeishuError("timeout", outcome_unknown=True)
    url = "/applications/rec_app/interviews"
    body = schedule_body()
    assert client.post(url, json=body).status_code == 409
    assert client.post(url, json=body).status_code == 409
    assert len(base.creates) == 1 and len(base.writes) == 1
    pending = client.app.state.pending
    stage_key = next(key for key in pending if key.endswith(":stage"))
    base.tables["应聘记录"]["rec_app"].update(json.loads(pending[stage_key])["updates"])
    assert client.post(url, json=body).json()["stage"] == "待面试"
    assert len(base.creates) == 1 and len(base.writes) == 1


def test_group_notification_preview_confirm_rechecks_and_persists_receipt():
    client, base = site(hr_base(), notification_chat_id="oc_recruitment")
    sends = []

    def send(*args):
        sends.append(args)
        return {"message_id": "om_sent"}

    base.send_group_text_message = send
    prefix = "/applications/rec_app/notifications"
    body = {"kind": "interview", "expected_stage": "待联系", "interview_id": "rec_interview"}
    base.tables["应聘记录"]["rec_app"].update({"阶段": "不合适", "流程状态": "已结束"})
    assert client.post(f"{prefix}/preview", json={**body, "expected_stage": "不合适"}).status_code == 409
    base.tables["应聘记录"]["rec_app"].update({"阶段": "待联系", "流程状态": "进行中"})
    base.tables["面试记录"]["rec_interview"]["面试确认"] = "不参加"
    assert client.post(f"{prefix}/preview", json=body).status_code == 409
    base.tables["面试记录"]["rec_interview"]["面试确认"] = "未确认"
    preview = client.post(f"{prefix}/preview", json=body).json()
    assert sends == []
    assert preview["recipient"] == {"chat_id": "oc_recruitment", "mentions": [
        {"id": "ou_mine", "name": "本人"}, {"id": "ou_other", "name": "面试官"}]}
    assert "2026-12-02" in preview["body"]
    assert "测试候选人" in preview["body"]
    assert client.post(f"{prefix}/preview", json=body).json()["confirmation_id"] == preview["confirmation_id"]
    confirmation = {"confirmation_id": preview["confirmation_id"]}
    base.tables["面试记录"]["rec_interview"]["地点或会议链接"] = "改后会议室"
    assert client.post(f"{prefix}/send", json=confirmation).status_code == 409
    assert sends == []
    new_preview = client.post(f"{prefix}/preview", json=body).json()
    confirmation = {"confirmation_id": new_preview["confirmation_id"]}
    assert client.post(f"{prefix}/send", json=confirmation).json() == {"status": "sent", "message_id": "om_sent"}
    assert client.post(f"{prefix}/send", json=confirmation).json() == {"status": "sent", "message_id": "om_sent"}
    base.tables["应聘记录"]["rec_app"]["阶段"] = "已联系"
    assert client.post(f"{prefix}/send", json=confirmation).json() == {"status": "sent", "message_id": "om_sent"}
    repeated_preview = client.post(f"{prefix}/preview", json={**body, "expected_stage": "已联系"}).json()
    assert repeated_preview["confirmation_id"] == new_preview["confirmation_id"]
    assert client.post(f"{prefix}/send", json={"confirmation_id": repeated_preview["confirmation_id"]}).json() == {
        "status": "sent", "message_id": "om_sent",
    }
    assert len(sends) == 1
    assert sends[0][0] == "oc_recruitment" and sends[0][2] == ["ou_mine", "ou_other"]
    assert base.writes == []
    assert any(":receipt:" in key for key in client.app.state.pending)


def test_group_notification_expiry_and_revoked_access_do_not_send():
    client, base = site(hr_base(), notification_chat_id="oc_recruitment")
    sends = []
    base.send_group_text_message = lambda *args: sends.append(args) or {"message_id": "om_sent"}
    prefix = "/applications/rec_app/notifications"
    body = {"kind": "interview", "expected_stage": "待联系", "interview_id": "rec_interview"}
    confirmation = {"confirmation_id": client.post(f"{prefix}/preview", json=body).json()["confirmation_id"]}
    pending = client.app.state.pending
    preview_key = next(key for key in pending if ":preview:" in key)
    saved = json.loads(pending[preview_key])
    pending[preview_key] = json.dumps({**saved, "expires_at": 0})
    assert client.post(f"{prefix}/send", json=confirmation).status_code == 409
    assert sends == []
    client.post(f"{prefix}/preview", json=body)
    application = base.tables["应聘记录"]["rec_app"]
    application["可访问人员"] = []
    application["招聘负责人"] = []
    assert client.post(f"{prefix}/send", json=confirmation).status_code == 403
    assert sends == []


def test_group_notification_unknown_and_interrupted_sends_cannot_repeat():
    client, base = site(hr_base(), notification_chat_id="oc_recruitment")
    sends = []

    def send(*args):
        sends.append(args)
        raise FeishuError("timeout", outcome_unknown=True)

    base.send_group_text_message = send
    prefix = "/applications/rec_app/notifications"
    body = {"kind": "onboarding", "expected_stage": "待联系", "start_at": 1796198400000,
            "location": "公司", "contact_name": "报到同事", "contact_phone": "13800000000"}
    assert client.post(f"{prefix}/preview", json={**body, "location": ""}).status_code == 422
    confirmation = {"confirmation_id": client.post(f"{prefix}/preview", json=body).json()["confirmation_id"]}
    assert client.post(f"{prefix}/send", json=confirmation).json() == {"status": "unknown"}
    assert client.post(f"{prefix}/send", json=confirmation).json() == {"status": "unknown"}
    assert len(sends) == 1
    pending = client.app.state.pending
    receipt_key = next(key for key in pending if ":receipt:" in key)
    receipt = json.loads(pending[receipt_key])
    pending[receipt_key] = json.dumps({**receipt, "status": "sending"})
    assert client.post(f"{prefix}/send", json=confirmation).json() == {"status": "unknown"}
    assert len(sends) == 1


@pytest.mark.parametrize("role", ["招聘专员", "面试官", "管理层查看"])
def test_web_entry_queues_only_to_an_available_worker_and_returns_its_status(role):
    base = Base()
    mailbox = base.tables["邮箱连接"]["rec_mine"]
    mailbox["自动拉取设置"] = "启用"
    data = {}

    def enqueue(script, count, marker, job_key, job_id, value):
        if marker not in data:
            data[marker] = job_id
            data[job_key] = value
        return data[marker]

    runtime = SimpleNamespace(client=base, redis=SimpleNamespace(get=data.get, eval=enqueue,
                              set=lambda key, value, **kwargs: data.update({key: value}) or True,
                              lock=lambda *args, **kwargs: __import__("contextlib").nullcontext()),
                              app_id="cli_test", prefix="test", base_url="https://team.feishu.cn/wiki/recruitment",
                              _member=lambda *_: {"招聘角色": role},
                              _schema=lambda *args: {"阶段": {"property": {"options": []}}})
    origin = "https://hr.example.com"
    prefix = "/api/feishu-recruitment"
    web_login = FeishuLogin(runtime, app_secret="offline-fixture", namespace="web",
                            redirect_uri=f"{origin}{prefix}/auth/callback")
    site_app = create_skill_app(runtime, login=None, tables={key: key for key in base.tables}, web_login=web_login,
                                mailbox_connections=[{"connection_id": "rec_mine", "owner_open_id": "ou_mine"}])

    with TestClient(site_app, base_url=origin, headers={"Origin": origin}) as browser:
        assert browser.get(f"{prefix}/auth/me").status_code == 401
        assert browser.get(f"{prefix}/resumes").status_code == 401
        assert browser.get(f"{prefix}/applications?scope=all").status_code == 401
        assert browser.get(f"{prefix}/interviews?scope=all").status_code == 401
        session = "fake-session-for-offline-tests"
        data[web_login._key("session", session)] = json.dumps({"open_id": "ou_mine"})
        browser.cookies.set("__Host-feishu-recruitment-session", session)
        assert browser.get(f"{prefix}/auth/me").json() == {"role": role}
        url = f"{prefix}/mailboxes/rec_mine/pull"
        resumes_url = f"{prefix}/resumes?fresh=true"
        scope = mailbox_scope(runtime.app_id, "rec_mine")

        assert not browser.get(resumes_url).json()["mailboxes"][0]["can_pull"]
        assert browser.post(url).status_code == 503
        assert f"{scope}:poll-request" not in data
        data[f"{scope}:ready"] = "1"

        for field, closed in [("迁入启用", False), ("归属确认状态", "待确认")]:
            previous = mailbox[field]
            mailbox[field] = closed
            visible = browser.get(resumes_url).json()
            assert visible["total"] == 1
            assert visible["mailboxes"] == [{"id": "rec_mine", "email": "mine@example.com", "can_pull": False,
                                             "owners": [{"id": "ou_mine", "name": ""}]}]
            assert browser.post(url).status_code == 503
            assert f"{scope}:poll-request" not in data
            mailbox[field] = previous

        assert browser.get(resumes_url).json()["mailboxes"][0]["can_pull"]
        assert browser.post(f"{prefix}/mailboxes/rec_other/pull").status_code == 404

        queued = browser.post(url).json()
        assert queued["state"] == "queued"
        assert browser.post(url).json() == {**queued, "reused": True}
        job_id = queued["job_id"]
        job_key = f"feishu:mailbox:job:{job_id}"
        data[job_key] = json.dumps({**json.loads(data[job_key]), "state": "success"})
        assert browser.get(f"{prefix}/mailbox-jobs/{job_id}").json()["state"] == "success"
    web_login.close()


def test_hr_context_snapshot_hits_still_recheck_member_and_application_access():
    client, base = site(hr_base())
    runtime = client.app.state.runtime
    original_get, original_member = base.get_record, runtime._member
    reads, checks = [], []

    def get(table, key):
        reads.append(table)
        return original_get(table, key)

    def member(open_id):
        checks.append(open_id)
        return original_member(open_id)

    base.get_record, runtime._member = get, member
    url = "/applications/rec_app/hr-context"
    first = client.get(url)
    assert first.status_code == 200
    reads.clear()
    searches = len(base.searched_tables)
    assert client.get(url).json() == first.json()
    assert checks == ["ou_mine", "ou_mine"]
    assert reads == ["应聘记录"]
    assert len(base.searched_tables) == searches

    fields = base.tables["应聘记录"]["rec_app"]
    fields.update({"可访问人员": [], "招聘负责人": [], "协作人": []})
    assert client.get(url).status_code == 403
    assert checks == ["ou_mine"] * 3


def test_hr_context_existing_session_returns_unauthorized_after_member_is_disabled():
    client, _ = site(hr_base())
    client.app.state.runtime._member = lambda _: (_ for _ in ()).throw(RecruitmentError("成员已停用"))
    response = client.get("/applications/rec_app/hr-context")
    assert response.status_code == 401
    assert response.json() == {"detail": "飞书登录已失效或招聘成员未授权"}


def test_hr_context_snapshot_application_changes_and_fresh_read_related_updates():
    client, base = site(hr_base())
    url = "/applications/rec_app/hr-context"
    first = client.get(url).json()
    assert first["stage"] == "待联系"
    base.tables["应聘记录"]["rec_app"]["阶段"] = "已联系"
    changed = client.get(url).json()
    assert changed["stage"] == "已联系"

    base.tables["面试记录"]["rec_interview"]["地点或会议链接"] = "https://meeting.example.com/new"
    assert client.get(url).json()["interviews"][0]["location"] == changed["interviews"][0]["location"]
    fresh = client.get(f"{url}?fresh=true")
    assert fresh.status_code == 200
    assert fresh.json()["interviews"][0]["location"] == "https://meeting.example.com/new"
    assert client.get(url).json() == fresh.json()
