"""用内存模拟飞书 Search、GET 和部分更新。"""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.integrations.feishu import FeishuError
from app.services.feishu_web_business import RecruitmentBusiness, create_business_router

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
