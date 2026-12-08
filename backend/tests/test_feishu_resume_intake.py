"""用内存边界验证 Base 入库，不连接邮箱、Redis 或飞书。"""
from __future__ import annotations

import copy
import json
import threading
from datetime import UTC, datetime

import pytest

from app.integrations.email.imap_collector import (
    Attachment,
    AttachmentBundle,
    AttachmentFetchResult,
)
from app.integrations.feishu import FeishuError


class MemoryLock:
    def __init__(self):
        self.held = False

    def acquire(self, **kwargs):
        if self.held:
            return False
        self.held = True
        return True

    def reacquire(self):
        return self.held

    def release(self):
        self.held = False


class MemoryRedis:
    def __init__(self):
        self.data = {}
        self.locks = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, **kwargs):
        if kwargs.get("nx") and key in self.data:
            return False
        self.data[key] = value
        return True

    def delete(self, key):
        self.data.pop(key, None)

    def lock(self, key, **kwargs):
        return self.locks.setdefault(key, MemoryLock())


# 按 v2 的独立字段契约构造响应，避免测试从被测实现复制字段或结果。
FIELDS = {
    "投递来源": {"来源编号": 1, "关联简历": 18, "关联应聘": 18, "邮箱连接": 18,
               "邮箱所有人快照": 1, "触发人": 11, "渠道": 1, "原始职位名": 1,
               "邮件标识": 1, "附件标识": 1, "接收时间": 5, "首次导入时间": 5,
               "归岗依据": 1, "导入任务": 18, "处理状态": 3},
    "简历版本": {"简历编号": 1, "关联候选人": 18, "原始文件名": 1, "简历附件": 17,
               "内容SHA256": 1, "解析状态": 3, "结构化经历与技能": 1, "解析文本": 1,
               "版本时间": 5, "可访问人员": 11},
    "候选人": {"候选人编号": 1, "姓名": 1, "手机号": 1, "邮箱": 1, "城市": 1,
             "技能": 1, "状态": 3, "可访问人员": 11},
    "岗位库": {"岗位编号": 1, "标准名称": 1, "岗位类别": 1, "岗位职责": 1, "状态": 3, "建档来源": 1,
             "核实状态": 3, "归并目标": 18, "负责人": 11},
    "渠道岗位映射": {"映射编号": 1, "渠道": 1, "招聘账号或邮箱范围": 1,
                 "来源职位ID": 1, "原始职位名": 1, "适用城市": 1, "适用部门": 1,
                 "用工条件": 1, "关联岗位": 18, "关联需求": 18, "匹配依据": 1, "状态": 3},
    "招聘需求": {"需求编号": 1, "关联岗位": 18, "城市": 1, "状态": 3},
    "应聘记录": {"应聘编号": 1, "候选人": 18, "岗位": 18, "招聘需求": 18,
               "当前简历": 18, "招聘负责人": 11, "协作人": 11, "阶段": 3, "阶段更新时间": 5,
               "流程状态": 3, "可访问人员": 11},
    "操作任务与发送记录": {"操作编号": 1, "操作类型": 1, "触发人": 11,
                       "实际执行身份": 1, "邮箱所有人": 11, "开始时间": 5, "结束时间": 5,
                       "状态": 3, "成功数量": 2, "失败数量": 2, "错误摘要": 1,
                       "重试信息": 1, "幂等键": 1},
}
OPTIONS = {
    ("投递来源", "处理状态"): ["待处理", "已导入", "待确认归岗", "失败待重试"],
    ("简历版本", "解析状态"): ["待解析", "解析中", "已解析", "失败待重试"],
    ("候选人", "状态"): ["有效", "归档", "待核对身份"],
    ("岗位库", "状态"): ["启用", "归并", "停用"],
    ("岗位库", "核实状态"): ["自动创建／待核实", "已核实", "待确认归岗"],
    ("渠道岗位映射", "状态"): ["自动待核实", "已确认", "冲突待确认", "停用"],
    ("招聘需求", "状态"): ["草稿", "进行中", "暂停", "完成", "关闭"],
    ("应聘记录", "阶段"): ["待联系", "已联系", "待面试", "面试中", "待决策", "Offer", "待入职", "已入职", "不合适", "候选人放弃", "暂缓"],
    ("应聘记录", "流程状态"): ["进行中", "储备", "暂缓", "已结束"],
    ("操作任务与发送记录", "状态"): ["待执行", "执行中", "成功", "部分失败", "失败", "结果待核对", "已取消"],
}


class BaseClient:
    def __init__(self):
        self.rows = {table: [] for table in ("邮箱连接", *FIELDS)}
        self.calls = []
        self.upload_error = None
        self.create_unknown_table = None
        self.persist_unknown = False
        self.next_id = 1
        self.null_text_properties = False
        self.readbacks = []
        self.update_unknown_table = None
        self.update_unknown_record = None

    def list_fields(self, table):
        if table == "邮箱连接":
            return []
        return [{"field_name": name, "type": kind, "property": None if self.null_text_properties and kind == 1 else {
            "options": [{"name": value} for value in OPTIONS.get((table, name), [])],
        }} for name, kind in FIELDS[table].items()]

    def search_records(self, table, filter=None, **kwargs):
        rows = self.rows[table]
        if filter:
            def matches(row, condition):
                actual = row["fields"].get(condition["field_name"])
                if condition.get("operator") == "contains":
                    return isinstance(actual, list) and all(value in actual for value in condition["value"])
                return actual in condition["value"]

            predicate = all if filter.get("conjunction") == "and" else any
            rows = [row for row in rows if predicate(matches(row, condition)
                                                      for condition in filter["conditions"])]
        return copy.deepcopy(rows)

    def get_record(self, table, record_id):
        self.readbacks.append((table, record_id))
        row = next((r for r in self.rows[table] if r["record_id"] == record_id), None)
        if row is None:
            raise FeishuError("记录不存在", code=1254043)
        return copy.deepcopy(row)

    def create_record(self, table, fields):
        if table != "邮箱连接":
            assert not set(fields) - set(FIELDS[table])
        self.calls.append(("create", table, copy.deepcopy(fields)))
        row = {"record_id": f"rec{self.next_id}", "fields": copy.deepcopy(fields)}
        self.next_id += 1
        if table != self.create_unknown_table or self.persist_unknown:
            self.rows[table].append(row)
        if table == self.create_unknown_table:
            raise FeishuError("创建结果未知", outcome_unknown=True)
        return copy.deepcopy(row)

    def update_record(self, table, record_id, fields):
        if table != "邮箱连接":
            assert not set(fields) - set(FIELDS[table])
        self.calls.append(("update", table, copy.deepcopy(fields)))
        row = next(r for r in self.rows[table] if r["record_id"] == record_id)
        row["fields"].update(copy.deepcopy(fields))
        if table == self.update_unknown_table and record_id == self.update_unknown_record:
            self.update_unknown_table = None
            self.update_unknown_record = None
            raise FeishuError("更新结果未知", outcome_unknown=True)
        return copy.deepcopy(row)

    def upload_bitable_file(self, file_name, data):
        self.calls.append(("upload", file_name, len(data)))
        assert self.rows["投递来源"], "原件上传前必须已有待处理来源"
        if self.upload_error:
            raise self.upload_error
        return {"file_token": "file_original"}


@pytest.fixture
def runtime(tmp_path):
    from app.services.feishu_resume_intake import FeishuResumeIntake

    schema_path = tmp_path / "table-schema.json"
    schema_path.write_text(json.dumps({"schema_version": 2, "tables": {
        table: [{"name": name, "api_type": kind, **(
            {"options": OPTIONS[(table, name)]} if (table, name) in OPTIONS else {}
        )} for name, kind in fields.items()] for table, fields in FIELDS.items()
    }}), encoding="utf-8")
    return FeishuResumeIntake(BaseClient(), MemoryRedis(), table_ids={"邮箱连接": "邮箱连接", **{n: n for n in FIELDS}},
                             schema_path=schema_path, base_scope="base_test", actor_id="ou_actor",
                             owner_ids=["ou_owner"], admin_ids=["ou_admin"],
                             application_lock_prefix="shiguang-hr:feishu:test")


def fetched(uid="101", data=b"Email: candidate@example.com\nPhone: 13800000001\nPython", title="Python"):
    bundle = AttachmentBundle(uid, "cv@service.bosszhipin.com", "Resume",
                              datetime(2026, 11, 1, tzinfo=UTC), [
        Attachment(f"【{title} 北京 30-50K】张三 5年.txt", "text/plain", data),
    ])
    return AttachmentFetchResult([bundle], int(uid), "77")


def run(runtime, data=None, **kwargs):
    return runtime.run(data or fetched(), connection_record_id=kwargs.pop("connection", "recMailbox"),
                       mailbox_address=kwargs.pop("mailbox", "hr@example.com"), folder="INBOX",
                       mailbox_owner_snapshot='{"owner_ids":["ou_owner"]}',
                       operation_id=kwargs.pop("operation", "batch1"), **kwargs)


def standard_job(runtime):
    return runtime.client.create_record("岗位库", {
        "岗位编号": "job1", "标准名称": "Python", "状态": "启用", "核实状态": "已核实",
    })


def mailbox(runtime, record_id="recMailbox", email="hr@example.com"):
    rows = runtime.client.rows.setdefault("邮箱连接", [])
    row = {"record_id": record_id, "fields": {
        "邮箱地址": email, "用途": "收件", "飞书所有人": [{"id": "ou_owner"}],
    }}
    rows.append(row)
    return row


def test_import_preserves_original_and_exact_relations(runtime):
    standard_job(runtime)
    result = run(runtime)
    assert result.safe_last_uid == 101 and not result.pending
    assert result.messages[0].status == "success"
    assert result.messages[0].new_resumes == result.messages[0].new_sources == 1
    resume = runtime.client.rows["简历版本"][0]
    candidate = runtime.client.rows["候选人"][0]
    application = runtime.client.rows["应聘记录"][0]
    assert len(resume["fields"]["内容SHA256"]) == 64
    assert resume["fields"]["简历附件"] == [{"file_token": "file_original"}]
    assert resume["fields"]["关联候选人"] == [candidate["record_id"]]
    assert candidate["fields"]["邮箱"] == "candidate@example.com"
    assert application["fields"]["当前简历"] == [resume["record_id"]]
    assert application["fields"]["阶段"] == "待联系"
    assert application["fields"]["流程状态"] == "储备"
    assert {p["id"] for p in resume["fields"]["可访问人员"]} == {"ou_owner", "ou_admin"}


@pytest.mark.parametrize("different_current", [False, True])
def test_source_replay_and_cross_mailbox_reuse_do_not_reset_application(runtime, different_current):
    standard_job(runtime)
    run(runtime)
    application = runtime.client.rows["应聘记录"][0]
    resume = runtime.client.rows["简历版本"][0]
    candidate = runtime.client.rows["候选人"][0]
    app = application["fields"]
    app.update({"阶段": "已联系", "招聘负责人": [{"id": "ou_other"}]})
    expected_reads = [("应聘记录", application["record_id"]), ("简历版本", resume["record_id"]),
                      ("候选人", candidate["record_id"])]
    if different_current:
        current = copy.deepcopy(resume)
        current["record_id"] = "rec_current_resume"
        current["fields"]["内容SHA256"] = "other-content"
        runtime.client.rows["简历版本"].append(current)
        app["当前简历"] = [current["record_id"]]
        expected_reads.append(("简历版本", current["record_id"]))
    runtime.client.readbacks.clear()
    replay = run(runtime, operation="batch2")
    assert [read for read in runtime.client.readbacks if read[0] != "操作任务与发送记录"] == expected_reads
    other = run(runtime, operation="batch3", connection="recOther", mailbox="other@example.com")
    assert replay.messages[0].new_sources == 0
    assert other.messages[0].new_sources == 1 and other.messages[0].new_resumes == 0
    assert len(runtime.client.rows["简历版本"]) == 1 + int(different_current)
    assert len(runtime.client.rows["投递来源"]) == 2
    assert len(runtime.client.rows["应聘记录"]) == 1
    assert app["阶段"] == "已联系" and app["招聘负责人"] == [{"id": "ou_other"}]
    assert sum(call[0] == "upload" for call in runtime.client.calls) == 1


@pytest.mark.parametrize("clear_links", [False, True])
def test_rebuilt_resume_and_candidate_restore_original_application_without_reset(runtime, clear_links):
    standard_job(runtime)
    run(runtime)
    app = runtime.client.rows["应聘记录"][0]
    source = runtime.client.rows["投递来源"][0]
    app["fields"].update({"阶段": "Offer", "流程状态": "已结束", "招聘负责人": [{"id": "ou_manual"}],
                          "招聘需求": ["rec_manual_demand"]})
    source["fields"]["归岗依据"] = "人工已核对岗位"
    if clear_links:
        source["fields"]["关联简历"] = []
        app["fields"]["候选人"] = []
        app["fields"]["当前简历"] = []
    saved = copy.deepcopy(app["fields"])
    source_id, app_id = source["record_id"], app["record_id"]
    runtime.client.rows["简历版本"].clear()
    runtime.client.rows["候选人"].clear()
    runtime.redis.data.clear()  # 新表 generation 的回执为空，保留来源和应聘实际记录。
    result = run(runtime, operation="rebuild")
    assert result.messages[0].status == "success" and result.messages[0].new_sources == 0
    assert len(runtime.client.rows["投递来源"]) == len(runtime.client.rows["应聘记录"]) == 1
    assert source["record_id"] == source_id and source["fields"]["关联应聘"] == [app_id]
    candidate, resume = runtime.client.rows["候选人"][0], runtime.client.rows["简历版本"][0]
    assert app["fields"]["候选人"] == [candidate["record_id"]]
    assert app["fields"]["当前简历"] == [resume["record_id"]]
    for name in ("阶段", "流程状态", "招聘负责人", "岗位", "招聘需求", "阶段更新时间"):
        assert app["fields"][name] == saved[name]
    writes = len(runtime.client.calls)
    replay = run(runtime, operation="rebuild-replay")
    assert replay.messages[0].new_resumes == replay.messages[0].new_sources == 0
    assert all(call[0] != "upload" for call in runtime.client.calls[writes:])
    assert sum(call[0] == "upload" for call in runtime.client.calls) == 2


def test_shared_original_application_is_restored_once_across_sources(runtime):
    standard_job(runtime)
    run(runtime)
    run(runtime, operation="other-source", connection="recOther", mailbox="other@example.com")
    original_app = runtime.client.rows["应聘记录"][0]
    runtime.client.rows["候选人"].clear()
    runtime.client.rows["简历版本"].clear()
    original_app["fields"].update({"候选人": [], "当前简历": [], "阶段": "已联系"})
    for source in runtime.client.rows["投递来源"]:
        source["fields"]["关联简历"] = []
    runtime.redis.data.clear()
    run(runtime, operation="restore-first")
    repaired_candidate = original_app["fields"]["候选人"]
    result = run(runtime, operation="restore-second", connection="recOther", mailbox="other@example.com")
    assert result.messages[0].status == "success"
    assert len(runtime.client.rows["候选人"]) == len(runtime.client.rows["简历版本"]) == len(runtime.client.rows["应聘记录"]) == 1
    assert original_app["fields"]["候选人"] == repaired_candidate and original_app["fields"]["阶段"] == "已联系"
    assert all(source["fields"]["关联应聘"] == [original_app["record_id"]]
               for source in runtime.client.rows["投递来源"])


def test_restore_keeps_valid_current_resume_and_rejects_candidate_conflict(runtime):
    standard_job(runtime)
    run(runtime)
    original = runtime.client.rows["应聘记录"][0]
    current_candidate = runtime.client.rows["候选人"][0]
    current_resume = copy.deepcopy(runtime.client.rows["简历版本"][0])
    current_resume["record_id"] = "rec_current_resume"
    runtime.client.rows["简历版本"].append(current_resume)
    original["fields"]["当前简历"] = [current_resume["record_id"]]
    source = runtime.client.rows["投递来源"][0]
    source["fields"]["关联简历"] = []
    original["fields"]["候选人"] = []
    runtime.redis.data.clear()
    result = run(runtime, operation="restore-current")
    assert result.messages[0].status == "needs_review"  # 相同SHA多版本必须先核对。
    runtime.client.rows["简历版本"] = [current_resume]
    runtime.redis.data.clear()
    result = run(runtime, operation="restore-current-unique")
    assert original["fields"]["当前简历"] == [current_resume["record_id"]]
    assert original["fields"]["候选人"] == [current_candidate["record_id"]]
    conflict = runtime.client.create_record("候选人", {"候选人编号": "other", "邮箱": "other@example.com"})
    original["fields"]["候选人"] = [conflict["record_id"]]
    runtime.redis.data.clear()
    result = run(runtime, operation="restore-conflict")
    assert result.messages[0].status == "needs_review"
    assert original["fields"]["候选人"] == [conflict["record_id"]]
    assert original["fields"]["当前简历"] == [current_resume["record_id"]]
    assert len(runtime.client.rows["应聘记录"]) == 1


def test_restore_replaces_current_resume_without_original_after_identity_check(runtime):
    standard_job(runtime)
    run(runtime)
    app = runtime.client.rows["应聘记录"][0]
    current = runtime.client.create_record("简历版本", {
        "简历编号": "missing-file", "关联候选人": list(app["fields"]["候选人"]),
        "内容SHA256": "different-content", "简历附件": [], "可访问人员": [],
    })
    app["fields"]["当前简历"] = [current["record_id"]]
    app["fields"]["阶段"] = "面试中"
    expected = runtime.client.rows["投递来源"][0]["fields"]["关联简历"]
    runtime.redis.data.clear()
    result = run(runtime, operation="missing-current-file")
    assert result.messages[0].status == "success"
    assert app["fields"]["当前简历"] == expected and app["fields"]["阶段"] == "面试中"


@pytest.mark.parametrize("failure", [FeishuError("无权限", code=99991672, http_status=403), FeishuError("网络暂不可用")])
def test_resume_read_permission_and_network_errors_do_not_rebuild_or_advance(runtime, failure):
    standard_job(runtime)
    run(runtime)
    old_get = runtime.client.get_record

    def read(table, record_id):
        if table == "简历版本":
            raise failure
        return old_get(table, record_id)

    runtime.client.get_record = read
    before = len(runtime.client.calls)
    result = run(runtime, operation="read-error")
    assert result.safe_last_uid == 100 and result.messages[0].status == "failed"
    assert all(call[0] not in {"create", "upload"} or call[1] == "操作任务与发送记录"
               for call in runtime.client.calls[before:])
    assert len(runtime.client.rows["应聘记录"]) == 1


def test_manual_identity_and_failed_parse_review_do_not_parse_again(runtime, monkeypatch):
    import app.services.feishu_resume_intake as service

    result = run(runtime, fetched(data=b"no identifiable contact details"))
    assert result.messages[0].status == "needs_review"
    monkeypatch.setattr(service, "parse_resume", lambda *_: pytest.fail("人工身份待核对来源不得重复解析"))
    replay = run(runtime, fetched(data=b"no identifiable contact details"), operation="review-replay")
    assert replay.messages[0].status == "needs_review" and replay.safe_last_uid == 101
    assert not runtime.client.rows["应聘记录"]
    runtime.client.rows["简历版本"][0]["fields"]["解析状态"] = "失败待重试"
    replay = run(runtime, fetched(data=b"no identifiable contact details"), operation="failed-parse-replay")
    assert replay.messages[0].status == "needs_review" and replay.safe_last_uid == 101


def test_unknown_upload_is_quarantined_and_not_reuploaded(runtime):
    runtime.client.upload_error = FeishuError("上传结果未知", outcome_unknown=True)
    first = run(runtime)
    second = run(runtime, operation="batch2")
    assert first.pending and second.pending
    assert first.safe_last_uid == 100
    assert len(runtime.client.rows["投递来源"]) == 1
    assert not runtime.client.rows["候选人"]
    assert sum(call[0] == "upload" for call in runtime.client.calls) == 1
    assert any(json.loads(value).get("state") == "pending" for value in runtime.redis.data.values())


@pytest.mark.parametrize("persist", [False, True])
def test_unknown_record_create_only_resolves_by_unique_readback(runtime, persist):
    runtime.client.create_unknown_table = "候选人"
    runtime.client.persist_unknown = persist
    result = run(runtime)
    run(runtime, operation="batch2")
    creates = [c for c in runtime.client.calls if c[:2] == ("create", "候选人")]
    assert len(creates) == 1
    assert result.pending is (not persist)


def test_identity_conflict_retains_original_without_merging_people(runtime):
    runtime.client.create_record("候选人", {"候选人编号": "a", "邮箱": "candidate@example.com"})
    runtime.client.create_record("候选人", {"候选人编号": "b", "手机号": "13800000001"})
    result = run(runtime)
    assert result.messages[0].status == "needs_review"
    assert result.safe_last_uid == 101
    assert len(runtime.client.rows["候选人"]) == 2
    assert not runtime.client.rows["应聘记录"]
    assert runtime.client.rows["简历版本"][0]["fields"]["解析状态"] == "已解析"
    assert runtime.client.rows["投递来源"][0]["fields"]["处理状态"] == "待处理"


def test_unknown_title_keeps_review_without_creating_jobs_or_demands(runtime):
    result = run(runtime, fetched(title="新业务岗位"))
    assert result.messages[0].status == "needs_review"
    assert result.safe_last_uid == 101
    assert not runtime.client.rows["岗位库"]
    assert not runtime.client.rows["渠道岗位映射"]
    assert not runtime.client.rows["招聘需求"]
    assert "岗位" not in runtime.client.rows["应聘记录"][0]["fields"]
    assert runtime.client.rows["投递来源"][0]["fields"]["处理状态"] == "待确认归岗"


def test_specific_finance_title_creates_pending_job_mapping_and_links_application(runtime):
    standard_job(runtime)
    title = "财务运营专员(资金方向，秋招岗)"
    runtime.job_analyzer = lambda context: {
        "job_id": None,
        "new_job": {"name": "财务运营专员-资金方向", "category": ""},
        "evidence": [context["title"]],
        "reason": "岗位库缺少该具体财务资金职责",
    }

    result = run(runtime, fetched(title=title))

    assert result.messages[0].status == "needs_review"
    automatic = [row for row in runtime.client.rows["岗位库"]
                 if row["fields"].get("核实状态") == "自动创建／待核实"]
    assert len(automatic) == 1
    assert automatic[0]["fields"] == {
        "岗位编号": automatic[0]["fields"]["岗位编号"],
        "标准名称": "财务运营专员-资金方向", "岗位类别": "", "岗位职责": "",
        "状态": "启用", "建档来源": "邮箱自动归岗-v1", "核实状态": "自动创建／待核实",
        "负责人": [{"id": "ou_owner"}],
    }
    mappings = runtime.client.rows["渠道岗位映射"]
    assert len(mappings) == 1
    assert mappings[0]["fields"]["原始职位名"] == title
    assert mappings[0]["fields"]["状态"] == "自动待核实"
    assert mappings[0]["fields"]["关联岗位"] == [automatic[0]["record_id"]]
    application = runtime.client.rows["应聘记录"][0]["fields"]
    assert application["岗位"] == [automatic[0]["record_id"]]
    assert "招聘需求" not in application and application["流程状态"] == "储备"
    assert runtime.client.rows["投递来源"][0]["fields"]["处理状态"] == "待确认归岗"
    assert not runtime.client.rows["招聘需求"]


def test_unbracketed_finance_title_creates_specific_pending_job(runtime):
    title = "财务运营专员资金方向秋招岗"
    runtime.job_analyzer = lambda context: {
        "job_id": None, "new_job": {"name": "财务运营专员-资金方向", "category": ""},
        "evidence": [context["title"]], "reason": "原始职位明确为财务资金方向",
    }

    result = run(runtime, fetched(title=title))

    assert result.messages[0].status == "needs_review"
    job = runtime.client.rows["岗位库"][0]
    assert job["fields"]["标准名称"] == "财务运营专员-资金方向"
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [job["record_id"]]


def test_specific_title_falls_back_without_model_and_reuses_same_source_mapping(runtime):
    title = "财务运营专员（资金方向，秋招岗）"
    runtime.job_analyzer = None
    first = run(runtime, fetched(title=title))
    second = run(runtime, fetched(uid="102", title=title, data=b"Email: second@example.com"), operation="batch2")

    assert first.messages[0].status == second.messages[0].status == "needs_review"
    assert len(runtime.client.rows["岗位库"]) == 1
    assert len(runtime.client.rows["渠道岗位映射"]) == 1
    job_id = runtime.client.rows["岗位库"][0]["record_id"]
    assert runtime.client.rows["岗位库"][0]["fields"]["标准名称"] == "财务运营专员-资金方向"
    assert all(row["fields"]["岗位"] == [job_id] for row in runtime.client.rows["应聘记录"])
    assert not runtime.client.rows["招聘需求"]


def test_invalid_automatic_mapping_does_not_create_a_replacement_job(runtime):
    title = "财务运营专员（资金方向，秋招岗）"
    disabled = runtime.client.create_record("岗位库", {
        "岗位编号": "disabled-auto", "标准名称": "财务运营专员-资金方向",
        "状态": "停用", "核实状态": "自动创建／待核实", "建档来源": "邮箱自动归岗-v1",
    })
    runtime.client.create_record("渠道岗位映射", {
        "映射编号": "stale", "渠道": "BOSS", "招聘账号或邮箱范围": "hr@example.com",
        "原始职位名": title, "关联岗位": [disabled["record_id"]], "状态": "自动待核实",
    })

    result = run(runtime, fetched(title=title))

    assert result.messages[0].status == "needs_review"
    assert len(runtime.client.rows["岗位库"]) == 1
    assert len(runtime.client.rows["渠道岗位映射"]) == 1
    assert "岗位" not in runtime.client.rows["应聘记录"][0]["fields"]


def test_oversize_attachment_is_saved_as_failure_without_upload(runtime):
    result = run(runtime, fetched(data=b"x" * (20 * 1024 * 1024 + 1)))
    assert result.messages[0].status == "failed" and result.safe_last_uid == 100
    assert runtime.client.rows["投递来源"][0]["fields"]["处理状态"] == "失败待重试"
    assert not any(call[0] == "upload" for call in runtime.client.calls)


def test_missing_uidvalidity_and_schema_drift_fail_before_writes(runtime):
    data = fetched()
    data.uid_validity = None
    with pytest.raises(ValueError, match="UIDVALIDITY"):
        run(runtime, data)
    assert not runtime.client.calls


def test_null_text_properties_and_every_write_is_read_back(runtime):
    runtime.client.null_text_properties = True
    run(runtime)
    writes = [c for c in runtime.client.calls if c[0] in ("create", "update")]
    assert len(runtime.client.readbacks) >= len(writes)


def test_second_unknown_resume_does_not_expand_job_library(runtime):
    run(runtime, fetched(title="新业务岗位"))
    run(runtime, fetched(uid="102", title="新业务岗位", data=b"Email: second@example.com"), operation="batch2")
    assert not runtime.client.rows["岗位库"]
    assert not runtime.client.rows["渠道岗位映射"]
    assert all("岗位" not in r["fields"] for r in runtime.client.rows["应聘记录"])


@pytest.mark.parametrize("title,separator", [("教研-英语", " "), ("AI 全栈研发", " "), ("教研-数学", "_")])
def test_feishu_filename_preserves_complete_job_and_city(runtime, title, separator):
    job = runtime.client.create_record("岗位库", {
        "岗位编号": "standard", "标准名称": title, "状态": "启用", "核实状态": "已核实",
    })
    data = fetched(title=title)
    data.bundles[0].attachments[0].file_name = f"【{title}{separator}北京{separator}30-50K】张三 5年.txt"
    result = run(runtime, data)
    assert result.messages[0].status == "success"
    source = runtime.client.rows["投递来源"][0]["fields"]
    meta = json.loads(runtime.client.rows["简历版本"][0]["fields"]["结构化经历与技能"])["meta"]
    assert source["原始职位名"] == title
    assert meta["job_title"] == title and meta["city"] == "北京" and meta["salary"] == "30-50K"
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [job["record_id"]]


def test_filename_without_salary_preserves_raw_title_without_guessing_city(runtime):
    from app.services.feishu_resume_intake import _filename_meta
    from app.services.resume_parser import FileMeta

    meta = _filename_meta("【教研-英语】王明 5年.pdf", FileMeta(job_title="教研", city="英语"))
    assert meta.job_title == "教研-英语" and meta.city is None and meta.salary is None


@pytest.mark.parametrize(("source_title", "standard_title"), [
    ("高级安卓开发工程师", "安卓开发"),
    ("AI 全栈研发工程师", "AI全栈研发"),
    ("资深教研-英语", "教研-英语"),
])
def test_normalized_title_uniquely_matches_standard_job_without_analysis(
        runtime, source_title, standard_title):
    job = runtime.client.create_record("岗位库", {
        "岗位编号": "standard", "标准名称": standard_title,
        "状态": "启用", "核实状态": "已核实",
    })
    runtime.job_analyzer = lambda _context: pytest.fail("标题已唯一匹配时不得调用模型")

    result = run(runtime, fetched(title=source_title))

    assert result.messages[0].status == "success"
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [job["record_id"]]
    assert runtime.client.rows["投递来源"][0]["fields"]["归岗依据"] == "标题规范化后唯一匹配标准岗位"


@pytest.mark.parametrize("title", ["AI全栈开发工程师（Android方向）", "AI 全栈开发工程师 ( Android 方向 )"])
def test_exact_android_direction_alias_matches_unique_verified_job_without_ai(runtime, title):
    android = runtime.client.create_record("岗位库", {
        "岗位编号": "android", "标准名称": "安卓开发", "状态": "启用", "核实状态": "已核实",
    })
    runtime.client.create_record("岗位库", {
        "岗位编号": "fullstack", "标准名称": "AI全栈研发", "状态": "启用", "核实状态": "已核实",
    })
    runtime.job_analyzer = lambda *_: pytest.fail("明确Android方向标题别名不调用模型")

    result = run(runtime, fetched(title=title))

    assert result.messages[0].status == "success"
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [android["record_id"]]
    assert "精确标题别名" in runtime.client.rows["投递来源"][0]["fields"]["归岗依据"]


def test_exact_android_alias_with_duplicate_verified_standard_jobs_requires_review(runtime):
    for number in (1, 2):
        runtime.client.create_record("岗位库", {
            "岗位编号": f"android-{number}", "标准名称": "安卓开发", "状态": "启用", "核实状态": "已核实",
        })
    runtime.job_analyzer = lambda *_: pytest.fail("精确别名目标重复时保留人工核对")

    result = run(runtime, fetched(title="AI全栈开发工程师（Android方向）"))

    assert result.messages[0].status == "needs_review"
    assert not runtime.client.rows["应聘记录"][0]["fields"].get("岗位")
    assert runtime.client.rows["投递来源"][0]["fields"]["处理状态"] == "待确认归岗"


def test_confirmed_mapping_precedes_exact_android_title_alias(runtime):
    title = "AI全栈开发工程师（Android方向）"
    confirmed = standard_job(runtime)
    runtime.client.create_record("岗位库", {
        "岗位编号": "android", "标准名称": "安卓开发", "状态": "启用", "核实状态": "已核实",
    })
    runtime.client.create_record("渠道岗位映射", {
        "映射编号": "confirmed-alias-title", "渠道": "BOSS", "招聘账号或邮箱范围": "hr@example.com",
        "原始职位名": title, "关联岗位": [confirmed["record_id"]], "状态": "已确认",
    })
    runtime.job_analyzer = lambda *_: pytest.fail("人工确认映射优先")

    result = run(runtime, fetched(title=title))

    assert result.messages[0].status == "success"
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [confirmed["record_id"]]
    assert runtime.client.rows["投递来源"][0]["fields"]["归岗依据"] == "已确认的渠道岗位映射"


@pytest.mark.parametrize("source_title", ["教研", "技术"])
def test_broad_title_uses_analyzer_to_choose_specific_job(runtime, source_title):
    selected = None
    for number, title in enumerate(("教研-英语", "教研-数学", "AI全栈研发", "安卓开发"), start=1):
        job = runtime.client.create_record("岗位库", {
            "岗位编号": f"job-{number}", "标准名称": title,
            "状态": "启用", "核实状态": "已核实",
        })
        if title == ("教研-英语" if source_title == "教研" else "AI全栈研发"):
            selected = job
    calls = []
    runtime.job_analyzer = lambda context: (
        calls.append(context)
        or {"job_id": selected["record_id"], "evidence": [source_title], "reason": "结合简历方向归岗"}
    )

    result = run(runtime, fetched(title=source_title))

    assert result.messages[0].status == "success"
    assert len(calls) == 1
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [selected["record_id"]]


def test_duplicate_normalized_titles_use_analyzer_for_unique_decision(runtime):
    selected = runtime.client.create_record("岗位库", {
        "岗位编号": "android-standard", "标准名称": "安卓开发",
        "状态": "启用", "核实状态": "已核实",
    })
    runtime.client.create_record("岗位库", {
        "岗位编号": "android-duplicate", "标准名称": "高级安卓开发工程师",
        "状态": "启用", "核实状态": "已核实",
    })
    calls = []
    runtime.job_analyzer = lambda context: (
        calls.append(context)
        or {"job_id": selected["record_id"], "evidence": ["安卓开发工程师"], "reason": "岗位职责更匹配"}
    )

    result = run(runtime, fetched(title="安卓开发工程师"))

    assert result.messages[0].status == "success"
    assert len(calls) == 1
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [selected["record_id"]]


def test_analyzer_reconsiders_unverified_mapping_using_real_text(runtime):
    old = runtime.client.create_record("岗位库", {
        "岗位编号": "old", "标准名称": "教育内容专家", "状态": "启用", "核实状态": "自动创建／待核实",
    })
    job = runtime.client.create_record("岗位库", {
        "岗位编号": "english", "标准名称": "教研-英语", "岗位类别": "教研",
        "岗位职责": "英语课程教研与内容研发", "状态": "启用", "核实状态": "已核实",
    })
    runtime.client.create_record("渠道岗位映射", {
        "映射编号": "old-map", "渠道": "BOSS", "招聘账号或邮箱范围": "hr@example.com",
        "原始职位名": "教育内容专家", "关联岗位": [old["record_id"]], "状态": "自动待核实",
    })
    calls = []

    def analyze(context):
        calls.append(context)
        return {"job_id": job["record_id"], "evidence": ["英语课程研发"], "reason": "投递方向与英语教研职责一致"}

    runtime.job_analyzer = analyze
    result = run(runtime, fetched(title="教育内容专家", data="Email: candidate@example.com\n英语课程研发".encode()))
    assert result.messages[0].status == "success"
    assert calls[0]["title"] == "教育内容专家" and "英语课程研发" in calls[0]["raw_text"]
    assert calls[0]["jobs"] == [{"id": job["record_id"], "name": "教研-英语", "category": "教研",
                                 "responsibilities": "英语课程教研与内容研发"}]
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [job["record_id"]]
    assert "英语课程研发" in runtime.client.rows["投递来源"][0]["fields"]["归岗依据"]
    assert len(runtime.client.rows["岗位库"]) == 2 and len(runtime.client.rows["渠道岗位映射"]) == 1


def test_legacy_automatic_mapping_does_not_create_a_second_mapping_for_new_job(runtime):
    title = "财务运营专员资金方向秋招岗"
    old = runtime.client.create_record("岗位库", {
        "岗位编号": "old", "标准名称": "财务运营专员", "状态": "启用",
        "核实状态": "自动创建／待核实",
    })
    runtime.client.create_record("渠道岗位映射", {
        "映射编号": "old-map", "渠道": "BOSS", "招聘账号或邮箱范围": "hr@example.com",
        "原始职位名": title, "关联岗位": [old["record_id"]], "状态": "自动待核实",
    })
    runtime.job_analyzer = lambda context: {
        "job_id": None, "new_job": {"name": "财务运营专员-资金方向", "category": ""},
        "evidence": [context["title"]], "reason": "岗位库缺少具体资金方向",
    }

    result = run(runtime, fetched(title=title))

    assert result.messages[0].status == "needs_review"
    assert len(runtime.client.rows["岗位库"]) == 1
    assert len(runtime.client.rows["渠道岗位映射"]) == 1
    assert "岗位" not in runtime.client.rows["应聘记录"][0]["fields"]


def test_missing_title_can_be_resolved_from_resume_with_valid_original_evidence(runtime):
    job = standard_job(runtime)
    data = fetched()
    data.bundles[0].attachments[0].file_name = "王明.pdf.txt"
    runtime.job_analyzer = lambda context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "原文明确提供技术方向",
    }
    result = run(runtime, data)
    assert result.messages[0].status == "success"
    assert runtime.client.rows["投递来源"][0]["fields"].get("原始职位名", "") == ""
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [job["record_id"]]


def test_job_changed_during_analysis_is_not_linked(runtime):
    job = standard_job(runtime)

    def analyze(context):
        runtime.client.rows["岗位库"][0]["fields"]["状态"] = "停用"
        return {"job_id": job["record_id"], "evidence": ["Python"], "reason": "方向一致"}

    runtime.job_analyzer = analyze
    result = run(runtime, fetched(title="渠道广告名称"))
    assert result.messages[0].status == "needs_review" and result.safe_last_uid == 101
    assert "岗位" not in runtime.client.rows["应聘记录"][0]["fields"]


@pytest.mark.parametrize("answer", [
    {"job_id": "missing", "evidence": ["Python"], "reason": "匹配"},
    {"job_id": "rec1", "evidence": [], "reason": "置信度99%"},
    {"job_id": "rec1", "evidence": ["原文没有的证据"], "reason": "匹配"},
    {"job_id": "rec1", "evidence": ["Python"], "reason": ""},
    {"job_id": 1, "evidence": ["Python"], "reason": "匹配"},
    {"job_id": None, "evidence": [], "reason": "方向不明确"},
    "invalid json shape",
])
def test_invalid_or_unresolved_analysis_keeps_review_and_advances(runtime, answer):
    standard_job(runtime)
    runtime.job_analyzer = lambda context: answer
    result = run(runtime, fetched(title="渠道广告名称"))
    assert result.messages[0].status == "needs_review" and result.safe_last_uid == 101
    assert "岗位" not in runtime.client.rows["应聘记录"][0]["fields"]
    assert runtime.client.rows["投递来源"][0]["fields"]["处理状态"] == "待确认归岗"
    assert len(runtime.client.rows["岗位库"]) == 1 and not runtime.client.rows["渠道岗位映射"]


def test_analyzer_failure_keeps_original_and_advances(runtime):
    standard_job(runtime)

    def unavailable(context):
        raise RuntimeError("provider unavailable")

    runtime.job_analyzer = unavailable
    result = run(runtime, fetched(title="渠道广告名称"))
    assert result.messages[0].status == "needs_review" and result.safe_last_uid == 101
    assert runtime.client.rows["投递来源"][0]["fields"]["关联简历"]
    assert runtime.client.rows["投递来源"][0]["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"
    assert "岗位" not in runtime.client.rows["应聘记录"][0]["fields"]


def test_retry_job_analysis_updates_existing_application_without_resetting_followup(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道广告名称"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    application = runtime.client.rows["应聘记录"][0]
    application["fields"].update({
        "招聘负责人": [{"id": "ou_owner"}], "协作人": [{"id": "ou_partner"}],
        "最近跟进": "已电话沟通", "下次跟进时间": 1800000000000,
    })
    before = copy.deepcopy(application["fields"])
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "updated" and result["source_count"] == 1
    assert application["fields"]["岗位"] == [job["record_id"]]
    assert application["fields"]["招聘需求"] == []
    assert application["fields"]["应聘编号"] != before["应聘编号"]
    assert source["fields"]["处理状态"] == "已导入"
    assert source["fields"]["归岗依据"].startswith("标准岗位分析：")
    for name in ("候选人", "当前简历", "招聘负责人", "协作人", "阶段", "阶段更新时间",
                 "流程状态", "可访问人员", "最近跟进", "下次跟进时间"):
        assert application["fields"][name] == before[name]

    calls = len(runtime.client.calls)
    assert runtime.retry_job_analysis(source["record_id"])["status"] == "already_done"
    assert len(runtime.client.calls) == calls


def test_retry_job_analysis_matches_legacy_failure_by_title_without_analyzer(runtime):
    run(runtime, fetched(title="高级安卓开发工程师"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    resume = runtime.client.rows["简历版本"][0]
    source["fields"]["归岗依据"] = "岗位分析暂不可用，保留原件等待确认归岗"
    resume["fields"].update({"解析状态": "失败待重试", "解析文本": ""})
    job = runtime.client.create_record("岗位库", {
        "岗位编号": "android", "标准名称": "安卓开发",
        "状态": "启用", "核实状态": "已核实",
    })

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "updated"
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [job["record_id"]]
    assert source["fields"]["归岗依据"] == "标题规范化后唯一匹配标准岗位"


def test_retry_job_analysis_reads_independent_tables_in_parallel(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    search_records = runtime.client.search_records
    barrier = threading.Barrier(3)
    batches = []

    def synchronized_search(table, filter=None, **kwargs):
        if table in {"岗位库", "渠道岗位映射", "招聘需求"}:
            barrier.wait(timeout=3)
            batches.append(table)
        return search_records(table, filter, **kwargs)

    runtime.client.search_records = synchronized_search

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "updated"
    assert batches and len(batches) % 3 == 0


def test_retry_job_analysis_groups_shared_application_and_requires_one_target(runtime):
    python = standard_job(runtime)
    android = runtime.client.create_record("岗位库", {
        "岗位编号": "android", "标准名称": "安卓开发", "状态": "启用", "核实状态": "已核实",
    })
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位", data=b"Email: candidate@example.com\nPython"))
    run(runtime, fetched(uid="102", title="渠道岗位", data=b"Email: candidate@example.com\nAndroid"),
        operation="batch2")
    mailbox(runtime)
    sources = runtime.client.rows["投递来源"]
    application = runtime.client.rows["应聘记录"][0]
    before = copy.deepcopy(application["fields"])
    runtime.job_analyzer = lambda context: {
        "job_id": python["record_id"] if "Python" in context["raw_text"] else android["record_id"],
        "evidence": ["Python" if "Python" in context["raw_text"] else "Android"],
        "reason": "原文方向",
    }

    result = runtime.retry_job_analysis(sources[0]["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "shared_application_conflict"
    assert application["fields"] == before
    assert all(source["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"
               for source in sources)


def test_retry_job_analysis_refuses_application_shared_with_non_target_source(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    run(runtime, fetched(uid="102", title="渠道岗位", data=b"Email: candidate@example.com\nUpdated"),
        operation="batch2")
    mailbox(runtime)
    sources = runtime.client.rows["投递来源"]
    sources[1]["fields"].update({"归岗依据": "人工已核对", "处理状态": "已导入"})
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    before = copy.deepcopy(runtime.client.rows["应聘记录"][0]["fields"])
    calls = len(runtime.client.calls)

    result = runtime.retry_job_analysis(sources[0]["record_id"])

    assert result == {"status": "needs_review", "reason": "shared_with_other_source", "source_count": 2}
    assert runtime.client.rows["应聘记录"][0]["fields"] == before
    assert len(runtime.client.calls) == calls


def test_retry_job_analysis_stops_when_application_changes_during_model_call(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    application = runtime.client.rows["应聘记录"][0]

    def analyze(_context):
        application["fields"]["阶段"] = "已联系"
        return {"job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确"}

    runtime.job_analyzer = analyze
    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "application_changed"
    assert application["fields"]["阶段"] == "已联系" and "岗位" not in application["fields"]
    assert source["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"


def test_retry_job_analysis_recovers_after_unknown_application_write(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    application = runtime.client.rows["应聘记录"][0]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    runtime.client.update_unknown_table = "应聘记录"
    runtime.client.update_unknown_record = application["record_id"]

    first = runtime.retry_job_analysis(source["record_id"])
    second = runtime.retry_job_analysis(source["record_id"])

    assert first["status"] == "updated" and second["status"] == "already_done"
    assert any(":job-retry:title-v1:" in key for key in runtime.redis.data)
    assert application["fields"]["岗位"] == [job["record_id"]]
    assert source["fields"]["处理状态"] == "已导入"
    application_updates = [call for call in runtime.client.calls if call[:2] == ("update", "应聘记录")
                          and "岗位" in call[2]]
    assert len(application_updates) == 1


def test_retry_job_analysis_does_not_adopt_manual_target_as_its_own_write(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    application = runtime.client.rows["应聘记录"][0]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    resume_retry = runtime._resume_job_retry
    runtime._resume_job_retry = lambda *_args: (_ for _ in ()).throw(RuntimeError("stop before write"))

    with pytest.raises(RuntimeError, match="stop before write"):
        runtime.retry_job_analysis(source["record_id"])

    receipt = next(json.loads(raw) for key, raw in runtime.redis.data.items() if ":job-retry:" in key)
    application["fields"].update({
        "应聘编号": receipt["target_application"]["应聘编号"],
        "岗位": receipt["target_application"]["岗位"],
        "招聘需求": receipt["target_application"]["招聘需求"],
    })
    runtime._resume_job_retry = resume_retry

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "application_changed"
    assert source["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"


def test_retry_job_analysis_rechecks_context_when_application_write_already_landed(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    resume = runtime.client.rows["简历版本"][0]
    application = runtime.client.rows["应聘记录"][0]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    update_record = runtime.client.update_record

    def stop_before_source(table, record_id, fields):
        if table == "投递来源":
            raise FeishuError("temporary")
        return update_record(table, record_id, fields)

    runtime.client.update_record = stop_before_source
    with pytest.raises(FeishuError, match="temporary"):
        runtime.retry_job_analysis(source["record_id"])
    assert application["fields"]["岗位"] == [job["record_id"]]
    runtime.client.update_record = update_record
    resume["fields"]["解析文本"] += "\n人工补充了不同求职方向"

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "analysis_context_changed"
    assert source["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"


def test_retry_job_analysis_rereads_application_immediately_before_write(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    application = runtime.client.rows["应聘记录"][0]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    analysis_digest = runtime._analysis_digest
    digest_calls = 0

    def change_application_after_dependency_check(rows):
        nonlocal digest_calls
        result = analysis_digest(rows)
        digest_calls += 1
        if digest_calls == 2:
            application["fields"]["阶段"] = "已联系"
        return result

    runtime._analysis_digest = change_application_after_dependency_check

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "application_changed"
    assert "岗位" not in application["fields"]
    assert source["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"


def test_retry_job_analysis_finishes_verified_snapshot_when_resume_changes_after_write(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    run(runtime, fetched(uid="102", title="渠道岗位", data=b"Email: candidate@example.com\nPython updated"),
        operation="batch2")
    mailbox(runtime)
    sources = runtime.client.rows["投递来源"]
    resumes = runtime.client.rows["简历版本"]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    update_record = runtime.client.update_record
    source_updates = 0

    def change_second_resume_after_first_source(table, record_id, fields):
        nonlocal source_updates
        result = update_record(table, record_id, fields)
        if table == "投递来源":
            source_updates += 1
            if source_updates == 1:
                resumes[1]["fields"]["解析文本"] += "\n人工补充了不同求职方向"
        return result

    runtime.client.update_record = change_second_resume_after_first_source

    result = runtime.retry_job_analysis(sources[0]["record_id"])

    assert result["status"] == "updated"
    assert all(source["fields"]["处理状态"] == "已导入" for source in sources)
    assert resumes[1]["fields"]["解析文本"].endswith("人工补充了不同求职方向")
    receipt = next(json.loads(raw) for key, raw in runtime.redis.data.items() if ":job-retry:" in key)
    assert receipt["state"] == "done"


def test_retry_job_analysis_preserves_resume_edit_after_its_source_write(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    run(runtime, fetched(uid="102", title="渠道岗位", data=b"Email: candidate@example.com\nPython updated"),
        operation="batch2")
    mailbox(runtime)
    sources = runtime.client.rows["投递来源"]
    resumes = runtime.client.rows["简历版本"]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    update_record = runtime.client.update_record
    source_updates = 0

    def change_first_resume_after_its_source_write(table, record_id, fields):
        nonlocal source_updates
        result = update_record(table, record_id, fields)
        if table == "投递来源":
            source_updates += 1
            if source_updates == 1:
                resumes[0]["fields"]["解析文本"] += "\n人工补充了不同求职方向"
        return result

    runtime.client.update_record = change_first_resume_after_its_source_write

    result = runtime.retry_job_analysis(sources[0]["record_id"])

    assert result["status"] == "updated"
    assert all(source["fields"]["处理状态"] == "已导入" for source in sources)
    assert resumes[0]["fields"]["解析文本"].endswith("人工补充了不同求职方向")
    receipt = next(json.loads(raw) for key, raw in runtime.redis.data.items() if ":job-retry:" in key)
    assert receipt["state"] == "done"


def test_retry_job_analysis_reads_all_sources_before_marking_receipt_done(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    run(runtime, fetched(uid="102", title="渠道岗位", data=b"Email: candidate@example.com\nPython updated"),
        operation="batch2")
    mailbox(runtime)
    sources = runtime.client.rows["投递来源"]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    update_record = runtime.client.update_record
    source_updates = 0

    def change_first_source_after_second_write(table, record_id, fields):
        nonlocal source_updates
        result = update_record(table, record_id, fields)
        if table == "投递来源":
            source_updates += 1
            if source_updates == 2:
                sources[0]["fields"]["归岗依据"] = "人工调整归岗依据"
        return result

    runtime.client.update_record = change_first_source_after_second_write

    result = runtime.retry_job_analysis(sources[0]["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "source_changed"
    receipt = next(json.loads(raw) for key, raw in runtime.redis.data.items() if ":job-retry:" in key)
    assert receipt["state"] != "done"


def test_retry_job_analysis_stops_when_source_set_changes_after_preparation(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    application = runtime.client.rows["应聘记录"][0]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    resume_retry = runtime._resume_job_retry
    runtime._resume_job_retry = lambda *_args: (_ for _ in ()).throw(RuntimeError("stop before write"))
    with pytest.raises(RuntimeError, match="stop before write"):
        runtime.retry_job_analysis(source["record_id"])
    added = copy.deepcopy(source)
    added["record_id"] = "rec_added_source"
    runtime.client.rows["投递来源"].append(added)
    runtime._resume_job_retry = resume_retry

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "source_set_changed"
    assert "岗位" not in application["fields"]
    assert source["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"


def test_retry_job_analysis_rechecks_application_number_before_write(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    application = runtime.client.rows["应聘记录"][0]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    resume_retry = runtime._resume_job_retry
    runtime._resume_job_retry = lambda *_args: (_ for _ in ()).throw(RuntimeError("stop before write"))
    with pytest.raises(RuntimeError, match="stop before write"):
        runtime.retry_job_analysis(source["record_id"])
    receipt = next(json.loads(raw) for key, raw in runtime.redis.data.items() if ":job-retry:" in key)
    runtime.client.create_record("应聘记录", {"应聘编号": receipt["target_application"]["应聘编号"]})
    runtime._resume_job_retry = resume_retry

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "application_number_conflict"
    assert "岗位" not in application["fields"]


def test_retry_job_analysis_calls_model_once_and_keeps_review_when_unavailable(runtime):
    standard_job(runtime)
    calls = []

    def unavailable(context):
        calls.append(context)
        raise RuntimeError("quota")

    runtime.job_analyzer = unavailable
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    calls.clear()

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "needs_review" and result["reason"] == "job_unresolved"
    assert result["review_reason"] == "analyzer_unavailable"
    assert len(calls) == 1
    assert source["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"


def test_retry_job_analysis_does_not_auto_create_pending_job(runtime):
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    resume = runtime.client.rows["简历版本"][0]
    source["fields"]["原始职位名"] = "财务运营专员资金方向秋招岗"
    resume["fields"].update({
        "原始文件名": "【财务运营专员资金方向秋招岗】张三.txt",
        "结构化经历与技能": json.dumps({"meta": {}}),
    })
    runtime.job_analyzer = lambda context: {
        "job_id": None, "new_job": {"name": "财务运营专员-资金方向", "category": ""},
        "evidence": [context["title"]], "reason": "建议建立具体财务岗位",
    }

    result = runtime.retry_job_analysis(source["record_id"])

    assert result == {
        "status": "needs_review", "reason": "job_unresolved",
        "review_reason": "automatic_job_pending_verification", "source_count": 1,
    }
    assert not runtime.client.rows["岗位库"]
    assert not runtime.client.rows["渠道岗位映射"]
    assert "岗位" not in runtime.client.rows["应聘记录"][0]["fields"]
    assert source["fields"]["归岗依据"] == "岗位分析暂不可用，保留原件等待确认归岗"


def test_retry_job_analysis_accepts_original_title_as_model_evidence(runtime):
    selected = runtime.client.create_record("岗位库", {
        "岗位编号": "ai-fullstack", "标准名称": "AI全栈研发", "岗位类别": "技术",
        "状态": "启用", "核实状态": "已核实",
    })
    runtime.client.create_record("岗位库", {
        "岗位编号": "android", "标准名称": "安卓开发", "岗位类别": "技术",
        "状态": "启用", "核实状态": "已核实",
    })
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位", data=b"Email: candidate@example.com"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    resume = runtime.client.rows["简历版本"][0]
    source["fields"]["原始职位名"] = "技术"
    resume["fields"].update({
        "原始文件名": "candidate.txt",
        "解析文本": "Email: candidate@example.com",
        "结构化经历与技能": json.dumps({"meta": {}}),
    })
    runtime.job_analyzer = lambda context: {
        "job_id": selected["record_id"], "evidence": [context["title"]],
        "reason": "原始投递职位属于技术方向",
    }

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "updated"
    assert runtime.client.rows["应聘记录"][0]["fields"]["岗位"] == [selected["record_id"]]


def test_done_job_retry_allows_later_hr_followup_changes(runtime):
    job = standard_job(runtime)
    runtime.job_analyzer = lambda _context: (_ for _ in ()).throw(RuntimeError("quota"))
    run(runtime, fetched(title="渠道岗位"))
    mailbox(runtime)
    source = runtime.client.rows["投递来源"][0]
    application = runtime.client.rows["应聘记录"][0]
    runtime.job_analyzer = lambda _context: {
        "job_id": job["record_id"], "evidence": ["Python"], "reason": "技术方向明确",
    }
    assert runtime.retry_job_analysis(source["record_id"])["status"] == "updated"
    application["fields"].update({
        "阶段": "已联系", "招聘负责人": [{"id": "ou_new_owner"}],
        "最近跟进": "HR 已电话沟通", "下次跟进时间": 1800000000000,
    })
    writes = len(runtime.client.calls)

    result = runtime.retry_job_analysis(source["record_id"])

    assert result["status"] == "already_done"
    assert len(runtime.client.calls) == writes


@pytest.mark.parametrize("verified", [True, False])
def test_confirmed_mapping_requires_verified_job_and_precedes_analysis(runtime, verified):
    job = standard_job(runtime)
    if not verified:
        runtime.client.rows["岗位库"][0]["fields"]["核实状态"] = "自动创建／待核实"
    runtime.client.create_record("渠道岗位映射", {
        "映射编号": "confirmed", "渠道": "BOSS", "招聘账号或邮箱范围": "hr@example.com",
        "原始职位名": "渠道广告名称", "关联岗位": [job["record_id"]], "状态": "已确认",
    })
    runtime.job_analyzer = lambda context: pytest.fail("人工确认映射不应被模型替换")
    result = run(runtime, fetched(title="渠道广告名称"))
    app = runtime.client.rows["应聘记录"][0]["fields"]
    assert result.messages[0].status == ("success" if verified else "needs_review")
    assert app.get("岗位", []) == ([job["record_id"]] if verified else [])


def test_unknown_upload_only_quarantines_its_file_and_reports_all_uids(runtime):
    runtime.client.upload_error = FeishuError("上传结果未知", outcome_unknown=True)
    run(runtime)
    runtime.client.upload_error = None
    combined = fetched()
    combined.bundles.extend(fetched(uid="102", data=b"Email: second@example.com").bundles)
    combined.last_uid = 102
    result = run(runtime, combined, operation="batch2")
    assert [(m.message_uid, m.status) for m in result.messages] == [("101", "pending"), ("102", "needs_review")]
    assert result.safe_last_uid == 100
    assert len(runtime.client.rows["简历版本"]) == 1
    assert sum(call[0] == "upload" for call in runtime.client.calls) == 2


def test_unknown_record_blocks_later_writes_but_returns_remaining_messages(runtime):
    runtime.client.create_unknown_table = "候选人"
    combined = fetched()
    combined.bundles.extend(fetched(uid="102", data=b"Email: second@example.com").bundles)
    combined.last_uid = 102
    result = run(runtime, combined)
    assert [(m.message_uid, m.status) for m in result.messages] == [("101", "pending"), ("102", "pending")]
    assert result.safe_last_uid == 100
    assert len(runtime.client.rows["投递来源"]) == 1


def test_empty_fetch_does_not_create_empty_operation(runtime):
    result = run(runtime, AttachmentFetchResult([], 99, "77"))
    assert result.messages == [] and result.safe_last_uid == 99
    assert result.operation_record_id is None and not runtime.client.calls


def test_unique_active_demand_is_required_for_in_progress_application(runtime):
    job = standard_job(runtime)
    demand = runtime.client.create_record("招聘需求", {
        "需求编号": "d1", "关联岗位": [job["record_id"]], "城市": "北京", "状态": "进行中",
    })
    run(runtime)
    app = runtime.client.rows["应聘记录"][0]["fields"]
    assert app["流程状态"] == "进行中" and app["招聘需求"] == [demand["record_id"]]


def test_known_failure_keeps_cursor_but_does_not_drop_later_message(runtime):
    combined = fetched(data=b"x" * (20 * 1024 * 1024 + 1))
    combined.bundles.extend(fetched(uid="102", data=b"Email: second@example.com").bundles)
    combined.last_uid = 102
    result = run(runtime, combined)
    assert [(m.message_uid, m.status) for m in result.messages] == [("101", "failed"), ("102", "needs_review")]
    assert result.safe_last_uid == 100 and not result.pending
    assert len(runtime.client.rows["简历版本"]) == 1


def test_parse_failure_keeps_original_for_review_and_advances_past_message(runtime, monkeypatch):
    from app.services import feishu_resume_intake
    original_parse = feishu_resume_intake.parse_resume

    def parse(filename, mime, data):
        if data == b"unreadable-original":
            raise ValueError("cannot extract text")
        return original_parse(filename, mime, data)

    monkeypatch.setattr(feishu_resume_intake, "parse_resume", parse)
    combined = fetched(data=b"unreadable-original")
    combined.bundles.extend(fetched(uid="102", data=b"Email: later@example.com").bundles)
    combined.last_uid = 102
    result = run(runtime, combined)
    assert [message.status for message in result.messages] == ["needs_review", "needs_review"]
    assert result.safe_last_uid == 102 and not result.pending
    source = runtime.client.rows["投递来源"][0]["fields"]
    assert source["关联简历"] and source["处理状态"] == "待处理"
    assert source["归岗依据"] == "简历解析失败，原件已保存待人工查看"
    assert runtime.client.rows["简历版本"][0]["fields"]["解析状态"] == "失败待重试"


def test_empty_text_with_filename_identity_keeps_failed_parse_and_links_job_without_ai(runtime, monkeypatch):
    from app.services import resume_parser

    job = standard_job(runtime)
    monkeypatch.setattr(resume_parser, "_extract_text_by_format", lambda *_args, **_kwargs: "")
    runtime.job_analyzer = lambda *_: pytest.fail("标题唯一匹配无需模型")

    result = run(runtime, fetched(data=b"image-only-original"))

    assert result.messages[0].status == "needs_review" and result.safe_last_uid == 101
    candidate = runtime.client.rows["候选人"][0]
    resume = runtime.client.rows["简历版本"][0]
    application = runtime.client.rows["应聘记录"][0]
    source = runtime.client.rows["投递来源"][0]
    assert candidate["fields"]["姓名"] == "张三" and candidate["fields"]["状态"] == "待核对身份"
    assert candidate["fields"]["邮箱"] == candidate["fields"]["手机号"] == ""
    assert resume["fields"]["解析状态"] == "失败待重试" and resume["fields"]["解析文本"] == ""
    assert resume["fields"]["简历附件"] == [{"file_token": "file_original"}]
    assert json.loads(resume["fields"]["结构化经历与技能"])["meta"]["person_name"] == "张三"
    assert source["fields"]["原始职位名"] == "Python"
    assert application["fields"]["岗位"] == [job["record_id"]]
    assert application["fields"]["候选人"] == resume["fields"]["关联候选人"] == [candidate["record_id"]]
    assert source["fields"]["关联应聘"] == [application["record_id"]]

    replay = run(runtime, fetched(data=b"image-only-original"), operation="empty-replay")
    duplicate = run(runtime, fetched(uid="102", data=b"image-only-original"), operation="empty-new-mail")
    assert replay.messages[0].status == duplicate.messages[0].status == "needs_review"
    assert len(runtime.client.rows["候选人"]) == len(runtime.client.rows["简历版本"]) == len(runtime.client.rows["应聘记录"]) == 1
    assert len(runtime.client.rows["投递来源"]) == 2
    assert sum(call[0] == "upload" for call in runtime.client.calls) == 1
    runtime.owners = [{"id": "ou_second_owner"}]
    runtime.access = [{"id": "ou_second_owner"}, {"id": "ou_admin"}]
    another_mailbox = run(runtime, fetched(uid="103", data=b"image-only-original"),
                          connection="recSecondMailbox", mailbox="second@example.com", operation="empty-second-owner")
    assert another_mailbox.messages[0].status == "needs_review"
    assert len(runtime.client.rows["候选人"]) == len(runtime.client.rows["应聘记录"]) == 1
    assert {person["id"] for person in candidate["fields"]["可访问人员"]} == {"ou_owner", "ou_second_owner", "ou_admin"}


def test_empty_text_same_filename_different_content_never_merges_candidate_by_name(runtime, monkeypatch):
    from app.services import resume_parser

    monkeypatch.setattr(resume_parser, "_extract_text_by_format", lambda *_args, **_kwargs: "")
    first = run(runtime, fetched(data=b"first-image-original"))
    second = run(runtime, fetched(uid="102", data=b"second-image-original"), operation="same-name-new-content")

    assert first.messages[0].status == second.messages[0].status == "needs_review"
    candidates = runtime.client.rows["候选人"]
    assert len(candidates) == len(runtime.client.rows["应聘记录"]) == 2
    assert {row["fields"]["姓名"] for row in candidates} == {"张三"}
    assert all(row["fields"]["状态"] == "待核对身份" for row in candidates)
    assert len({row["fields"]["候选人编号"] for row in candidates}) == 2


def test_empty_text_without_explicit_filename_name_keeps_only_original(runtime, monkeypatch):
    from app.services import resume_parser

    monkeypatch.setattr(resume_parser, "_extract_text_by_format", lambda *_args, **_kwargs: "")
    data = fetched(data=b"unnamed-image-original")
    data.bundles[0].attachments[0].file_name = "【Python 北京 30-50K】.pdf"
    result = run(runtime, data)

    assert result.messages[0].status == "needs_review" and result.safe_last_uid == 101
    assert runtime.client.rows["简历版本"][0]["fields"]["解析状态"] == "失败待重试"
    assert not runtime.client.rows["候选人"] and not runtime.client.rows["应聘记录"]


@pytest.mark.parametrize("filename", [
    "resume.pdf", "简历.pdf", "张三.pdf", "【Python 北京 30-50K】张三5年.pdf",
    "【Python 北京 30-50K】resume_5年.pdf", "【Python 北京 30-50K】简历_5年.pdf",
    "【Python 北京 30-50K】CV_5年.pdf", "【Python 北京 30-50K】张三_经验丰富.pdf",
])
def test_empty_text_generic_or_unstructured_filename_never_creates_temporary_identity(runtime, monkeypatch, filename):
    from app.services import resume_parser

    monkeypatch.setattr(resume_parser, "_extract_text_by_format", lambda *_args, **_kwargs: "")
    data = fetched(data=b"generic-image-original")
    data.bundles[0].attachments[0].file_name = filename

    result = run(runtime, data)

    assert result.messages[0].status == "needs_review" and result.safe_last_uid == 101
    assert not runtime.client.rows["候选人"] and not runtime.client.rows["应聘记录"]
    assert runtime.client.rows["简历版本"][0]["fields"]["简历附件"]
    assert runtime.client.rows["简历版本"][0]["fields"]["解析状态"] == "失败待重试"


@pytest.mark.parametrize("suffix", ["张三_5年.pdf", "张三 5年.pdf", "张三_一年以内.PDF", "张三 3-5年以上.pdf"])
def test_empty_text_exact_boss_filename_preserves_full_name(runtime, monkeypatch, suffix):
    from app.services import resume_parser

    monkeypatch.setattr(resume_parser, "_extract_text_by_format", lambda *_args, **_kwargs: "")
    data = fetched(data=b"structured-image-original")
    data.bundles[0].attachments[0].file_name = f"【Python 北京 30-50K】{suffix}"

    result = run(runtime, data)

    assert result.messages[0].status == "needs_review"
    assert runtime.client.rows["候选人"][0]["fields"]["姓名"] == "张三"
    meta = json.loads(runtime.client.rows["简历版本"][0]["fields"]["结构化经历与技能"])["meta"]
    assert meta["person_name"] == "张三"


def test_legacy_empty_parse_failure_recovers_relations_but_manual_identity_review_is_preserved(runtime, monkeypatch):
    from app.services import feishu_resume_intake, resume_parser

    standard_job(runtime)
    original_parse = feishu_resume_intake.parse_resume
    monkeypatch.setattr(feishu_resume_intake, "parse_resume", lambda *_: (_ for _ in ()).throw(ValueError("unreadable")))
    run(runtime, fetched(data=b"legacy-image-original"))
    source = runtime.client.rows["投递来源"][0]
    assert source["fields"]["归岗依据"] == "简历解析失败，原件已保存待人工查看"
    monkeypatch.setattr(feishu_resume_intake, "parse_resume", original_parse)
    monkeypatch.setattr(resume_parser, "_extract_text_by_format", lambda *_args, **_kwargs: "")

    result = run(runtime, fetched(data=b"legacy-image-original"), operation="legacy-recovery")

    assert result.messages[0].status == "needs_review" and source["fields"].get("关联应聘")
    assert len(runtime.client.rows["候选人"]) == len(runtime.client.rows["应聘记录"]) == 1
    assert sum(call[0] == "upload" for call in runtime.client.calls) == 1
    source["fields"].update({"关联应聘": [], "处理状态": "待处理", "归岗依据": "人工确认身份冲突"})
    monkeypatch.setattr(feishu_resume_intake, "parse_resume", lambda *_: pytest.fail("人工身份冲突来源保留"))
    replay = run(runtime, fetched(data=b"legacy-image-original"), operation="manual-review")
    assert replay.messages[0].status == "needs_review"
    assert source["fields"]["归岗依据"] == "人工确认身份冲突" and source["fields"]["关联应聘"] == []


@pytest.mark.parametrize("filename", ["resume.pdf", "简历.pdf", "张三.pdf"])
def test_legacy_generic_parse_failure_is_not_reopened_for_filename_identity(runtime, monkeypatch, filename):
    from app.services import feishu_resume_intake

    data = fetched(data=b"legacy-generic-image")
    data.bundles[0].attachments[0].file_name = filename
    monkeypatch.setattr(feishu_resume_intake, "parse_resume", lambda *_: (_ for _ in ()).throw(ValueError("unreadable")))
    run(runtime, data)
    monkeypatch.setattr(feishu_resume_intake, "parse_resume", lambda *_: pytest.fail("泛文件名旧来源继续保留人工核对"))

    result = run(runtime, data, operation="legacy-generic-replay")

    assert result.messages[0].status == "needs_review" and result.safe_last_uid == 101
    assert not runtime.client.rows["候选人"] and not runtime.client.rows["应聘记录"]


def test_closed_application_is_not_reopened_or_linked_by_new_source(runtime):
    standard_job(runtime)
    run(runtime)
    app = runtime.client.rows["应聘记录"][0]
    app["fields"]["流程状态"] = "已结束"
    result = run(runtime, fetched(uid="102", data=b"Email: candidate@example.com\nUpdated resume"), operation="batch2")
    assert result.messages[0].status == "needs_review"
    assert len(runtime.client.rows["应聘记录"]) == 1
    assert app["fields"]["流程状态"] == "已结束"
    assert not runtime.client.rows["投递来源"][1]["fields"].get("关联应聘")


def test_multiple_active_demands_are_review_instead_of_success_or_new_application(runtime):
    job = standard_job(runtime)
    for number in ("d1", "d2"):
        runtime.client.create_record("招聘需求", {
            "需求编号": number, "关联岗位": [job["record_id"]], "城市": "北京", "状态": "进行中",
        })
    result = run(runtime)
    assert result.messages[0].status == "needs_review"
    assert not runtime.client.rows["应聘记录"]
    assert runtime.client.rows["投递来源"][0]["fields"]["关联简历"]


def test_candidate_email_readback_accepts_existing_mixed_case(runtime):
    existing = runtime.client.create_record("候选人", {
        "候选人编号": "existing", "邮箱": "Candidate@Example.COM", "姓名": "张三",
    })
    original_search = runtime.client.search_records

    def case_insensitive_email_search(table, filter=None, **kwargs):
        if table == "候选人" and filter and filter["conditions"][0]["field_name"] == "邮箱":
            wanted = filter["conditions"][0]["value"][0].strip().lower()
            return copy.deepcopy([r for r in runtime.client.rows[table]
                                  if r["fields"].get("邮箱", "").strip().lower() == wanted])
        return original_search(table, filter, **kwargs)

    runtime.client.search_records = case_insensitive_email_search
    run(runtime)
    assert len(runtime.client.rows["候选人"]) == 1
    assert runtime.client.rows["简历版本"][0]["fields"]["关联候选人"] == [existing["record_id"]]


def test_admin_manual_intake_without_owner_keeps_assignment_unbound(runtime, tmp_path):
    from app.services.feishu_resume_intake import FeishuResumeIntake

    intake = FeishuResumeIntake(
        runtime.client, runtime.redis, table_ids=runtime.tables,
        schema_path=tmp_path / "table-schema.json", base_scope="base_test",
        actor_id="ou_admin", owner_ids=[], admin_ids=["ou_admin"],
    )
    snapshot = '{"owner_ids":[],"归属确认状态":"未绑定"}'
    result = intake.run(
        fetched(), connection_record_id="recMailbox", mailbox_address="hr@example.com",
        folder="INBOX", mailbox_owner_snapshot=snapshot, operation_id="manual-day",
    )
    assert result.safe_last_uid == 101 and not result.pending
    for table in ("候选人", "简历版本", "应聘记录"):
        assert runtime.client.rows[table][0]["fields"]["可访问人员"] == [{"id": "ou_admin"}]
    assert not runtime.client.rows["岗位库"]
    assert "招聘负责人" not in runtime.client.rows["应聘记录"][0]["fields"]
    task = runtime.client.rows["操作任务与发送记录"][0]["fields"]
    assert task["触发人"] == [{"id": "ou_admin"}] and "邮箱所有人" not in task
    source = runtime.client.rows["投递来源"][0]["fields"]
    assert source["邮箱所有人快照"] == snapshot
    assert source["触发人"] == [{"id": "ou_admin"}]


@pytest.mark.parametrize("actor_id", [None, "ou_actor"])
def test_unbound_owner_requires_explicit_admin_actor(runtime, tmp_path, actor_id):
    from app.services.feishu_resume_intake import FeishuResumeIntake

    with pytest.raises(ValueError, match="管理员"):
        FeishuResumeIntake(
            runtime.client, runtime.redis, table_ids=runtime.tables,
            schema_path=tmp_path / "table-schema.json", base_scope="base_test",
            actor_id=actor_id, owner_ids=[], admin_ids=["ou_admin"],
        )
    assert not runtime.client.calls


def test_pending_source_resolves_real_get_link_fragments_without_rewriting(runtime):
    runtime.tables["邮箱连接"] = "tbl1Ap33wyeK0Nqt"
    runtime.tables["操作任务与发送记录"] = "tblTask"
    runtime.contract["投递来源"]["邮箱连接"]["expected_target"] = "邮箱连接"
    runtime.contract["投递来源"]["导入任务"]["expected_target"] = "操作任务与发送记录"
    runtime.client.rows["投递来源"].append({"record_id": "recSource", "fields": {
        "来源编号": "source:observed", "邮箱连接": [{
            "record_ids": ["reczz28dqDCSHoRZ"], "table_id": "tbl1Ap33wyeK0Nqt",
            "text": "邮箱连接", "text_arr": ["邮箱连接"], "type": "text",
        }], "导入任务": [{
            "record_ids": ["recTask"], "table_id": "tblTask",
            "text": "导入任务", "text_arr": ["导入任务"], "type": "text",
        }],
    }})
    receipt_key = f"{runtime.prefix}:write:observed"
    runtime.redis.set(receipt_key, json.dumps({
        "state": "pending", "kind": "update", "table": "投递来源", "record_id": "recSource",
        "fields": {"来源编号": "source:observed", "邮箱连接": ["reczz28dqDCSHoRZ"], "导入任务": ["recTask"]},
    }))
    runtime.redis.set(f"{runtime.prefix}:pending", json.dumps({"key": receipt_key}))
    runtime.lock = MemoryLock()
    runtime.lock.acquire()
    runtime._pending()
    assert json.loads(runtime.redis.get(receipt_key))["state"] == "done"
    assert runtime.redis.get(f"{runtime.prefix}:pending") is None
    assert not runtime.client.calls


def test_get_link_fragments_are_read_only_and_writes_remain_record_id_lists(runtime):
    original_get = runtime.client.get_record

    def get_link_fragments(table, record_id):
        row = original_get(table, record_id)
        for name, value in row["fields"].items():
            if FIELDS[table][name] == 18:
                row["fields"][name] = [{"type": "text", "table_id": "tblTarget",
                                        "record_ids": value, "text": "关联记录", "text_arr": ["关联记录"]}]
        return row

    runtime.client.get_record = get_link_fragments
    result = run(runtime)
    assert result.safe_last_uid == 101 and not result.pending
    assert len(runtime.client.rows["应聘记录"]) == 1
    for action, table, fields in runtime.client.calls:
        if action in ("create", "update"):
            assert all(isinstance(value, list) and all(isinstance(v, str) for v in value)
                       for name, value in fields.items() if FIELDS[table][name] == 18)


@pytest.mark.parametrize("fragment", [
    {"type": "url", "record_ids": ["rec1"], "table_id": "tblTarget"},
    {"type": "text", "record_ids": "rec1", "table_id": "tblTarget"},
    {"type": "text", "record_ids": [{"id": "rec1"}], "table_id": "tblTarget"},
    {"type": "text", "record_ids": ["rec1"], "table_id": "tblWrong"},
])
def test_link_fragment_must_match_observed_type_ids_and_target(runtime, fragment):
    runtime.tables["邮箱连接"] = "tblTarget"
    runtime.contract["投递来源"]["邮箱连接"]["expected_target"] = "邮箱连接"
    with pytest.raises(ValueError, match="关联"):
        runtime._matches("投递来源", {"邮箱连接": [fragment]}, {"邮箱连接": ["rec1"]})
    with pytest.raises(ValueError, match="关联"):
        runtime._linked_record({"邮箱连接": [fragment]}, "邮箱连接", "邮箱连接",
                               observed={"record_id": "rec1", "fields": {}})


def test_search_link_objects_and_get_fragments_share_relations_without_reupload(runtime):
    standard_job(runtime)
    run(runtime)
    original_search = runtime.client.search_records
    original_get = runtime.client.get_record

    def search_link_objects(table, filter=None, **kwargs):
        rows = original_search(table, filter, **kwargs)
        for row in rows:
            for name, kind in FIELDS[table].items():
                if kind == 18:
                    ids = row["fields"].get(name, [])
                    row["fields"][name] = {"link_record_ids": ids} if ids else {}
        return rows

    def get_link_fragments(table, record_id):
        row = original_get(table, record_id)
        for name, kind in FIELDS[table].items():
            if kind == 18:
                ids = row["fields"].get(name, [])
                row["fields"][name] = ([{"type": "text", "table_id": "tblTarget",
                                         "record_ids": ids, "text": "关联记录", "text_arr": ["关联记录"]}]
                                       if ids else {})
        return row

    runtime.client.search_records = search_link_objects
    runtime.client.get_record = get_link_fragments
    result = run(runtime, operation="second-mailbox", connection="recOther", mailbox="other@example.com")
    assert result.safe_last_uid == 101 and not result.pending
    assert result.messages[0].status == "success"
    assert len(runtime.client.rows["投递来源"]) == 2
    assert len(runtime.client.rows["简历版本"]) == len(runtime.client.rows["应聘记录"]) == 1
    assert sum(call[0] == "upload" for call in runtime.client.calls) == 1


@pytest.mark.parametrize("value", [
    {"link_record_ids": "rec1"},
    {"link_record_ids": [{"id": "rec1"}]},
    {"record_ids": ["rec1"]},
    {"link_record_ids": ["rec1"], "unknown": True},
])
def test_search_link_objects_reject_unobserved_keys_and_invalid_ids(runtime, value):
    with pytest.raises(ValueError, match="关联"):
        runtime._matches("投递来源", {"邮箱连接": value}, {"邮箱连接": ["rec1"]})


def test_get_numeric_strings_confirm_task_while_search_keeps_json_numbers(runtime):
    original_get = runtime.client.get_record

    def get_numeric_strings(table, record_id):
        row = original_get(table, record_id)
        for name, value in row["fields"].items():
            if FIELDS[table][name] == 2:
                row["fields"][name] = str(value)
        return row

    runtime.client.get_record = get_numeric_strings
    result = run(runtime)
    assert not result.pending and result.safe_last_uid == 101
    assert runtime.redis.get(f"{runtime.prefix}:pending") is None
    task = runtime.client.search_records("操作任务与发送记录")[0]
    assert task["fields"]["成功数量"] == 0
    assert task["fields"]["失败数量"] == 1


@pytest.mark.parametrize(("observed", "expected", "matches"), [
    ("0", 0, True), ("2", 2, True), ("2.00", 2, True), ("0.1", 0.1, True),
    (2, 2, True), (2.0, 2, True), ("2.00000000000000001", 2, False),
    (True, 1, False), (1, True, False), ("NaN", 0, False),
    ("Infinity", float("inf"), False), (float("nan"), 0, False),
    ("", 0, False), ("two", 2, False), ("1_0", 10, False), (None, 0, False),
])
def test_numeric_readback_is_finite_exact_decimal(runtime, observed, expected, matches):
    assert runtime._matches("操作任务与发送记录", {"成功数量": observed}, {"成功数量": expected}) is matches


def test_empty_get_relation_fragment_is_empty_only_for_confirmed_target(runtime):
    runtime.tables["候选人"] = "tblCandidate"
    runtime.contract["简历版本"]["关联候选人"]["expected_target"] = "候选人"
    empty = [{"table_id": "tblCandidate", "text_arr": [], "type": "text"}]
    assert runtime._matches("简历版本", {"关联候选人": empty}, {"关联候选人": []})
    for bad in ([{"table_id": "tblWrong", "text_arr": [], "type": "text"}],
                [{"table_id": "tblCandidate", "text_arr": ["张三"], "type": "text"}]):
        with pytest.raises(ValueError, match="关联"):
            runtime._matches("简历版本", {"关联候选人": bad}, {"关联候选人": []})


def test_done_write_does_not_confirm_changed_record(runtime):
    from app.services.feishu_resume_intake import IntakeReview

    runtime.lock = MemoryLock()
    runtime.lock.acquire()
    row = runtime.client.create_record("投递来源", {"来源编号": "changed", "处理状态": "待处理"})
    runtime._update("投递来源", row, {"处理状态": "已导入"})
    runtime.client.rows["投递来源"][0]["fields"]["处理状态"] = "待处理"
    current = runtime.client.get_record("投递来源", row["record_id"])
    writes_before = len(runtime.client.calls)
    with pytest.raises(IntakeReview, match="变化"):
        runtime._update("投递来源", current, {"处理状态": "已导入"})
    assert len(runtime.client.calls) == writes_before


@pytest.mark.parametrize("table", ["邮箱连接", *FIELDS])
def test_target_generation_changes_for_each_intake_table_but_ignores_extra_tables(runtime, table):
    from app.services.feishu_resume_intake import intake_target_generation

    original = intake_target_generation("base_test", runtime.tables)
    assert intake_target_generation("base_test", {**runtime.tables, "LLM 配置": "tbl_llm"}) == original
    assert intake_target_generation("base_other", runtime.tables) != original
    assert intake_target_generation("base_test", {**runtime.tables, table: "tbl_rebuilt"}) != original
    assert intake_target_generation("base_test", dict(reversed(list(runtime.tables.items())))) == original


def test_rebuilt_target_isolates_done_upload_and_pending_receipts_but_keeps_base_lock(runtime, tmp_path):
    from app.services.feishu_resume_intake import FeishuResumeIntake

    runtime.lock = runtime.redis.lock(runtime.lock_key)
    runtime.lock.acquire()
    fields = {"来源编号": "stable-source", "处理状态": "待处理"}
    old_source = runtime._write("create", "投递来源", fields)
    runtime._upload("same-content", "resume.txt", b"old-original")
    runtime.redis.set(f"{runtime.prefix}:pending", json.dumps({"key": "old-target-pending"}))
    runtime.lock.release()

    replacement = BaseClient()
    replacement.next_id = 1000
    mapping = {**runtime.tables, "投递来源": "tbl_rebuilt_source"}
    get_record, create_record, search_records = replacement.get_record, replacement.create_record, replacement.search_records
    replacement.get_record = lambda table, record: get_record("投递来源" if table == "tbl_rebuilt_source" else table, record)
    replacement.create_record = lambda table, values: create_record("投递来源" if table == "tbl_rebuilt_source" else table, values)
    replacement.search_records = lambda table, *args: search_records("投递来源" if table == "tbl_rebuilt_source" else table, *args)
    rebuilt = FeishuResumeIntake(replacement, runtime.redis, table_ids=mapping,
                                schema_path=tmp_path / "table-schema.json", base_scope="base_test",
                                actor_id="ou_actor", owner_ids=["ou_owner"], admin_ids=["ou_admin"])
    assert rebuilt.prefix != runtime.prefix and rebuilt.lock_key == runtime.lock_key
    rebuilt.lock = runtime.redis.lock(rebuilt.lock_key)
    rebuilt.lock.acquire()
    new_source = rebuilt._write("create", "投递来源", fields)
    rebuilt._upload("same-content", "resume.txt", b"old-original")
    rebuilt.lock.release()
    assert new_source["record_id"] != old_source["record_id"]
    assert all(record_id != old_source["record_id"] for _, record_id in replacement.readbacks)
    assert sum(call[0] == "upload" for call in runtime.client.calls + replacement.calls) == 2
    assert runtime.redis.get(f"{runtime.prefix}:pending") is not None
