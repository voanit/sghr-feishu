"""按应聘分组，先用附件标题、再用可用模型恢复旧归岗记录。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from redis import Redis
from redis.exceptions import RedisError

from app.integrations.feishu.client import bitable_links
from app.services.feishu_llm import create_job_analyzer
from app.services.feishu_recruitment import _plain, build_runtime, person_ids
from app.services.feishu_resume_intake import FeishuResumeIntake

JOB_RETRY_REASON = "岗位分析暂不可用，保留原件等待确认归岗"
JOB_RETRY_BATCH_STRATEGY = "hybrid-v2"
_RESULT_STATUSES = {"updated", "already_done", "needs_review"}
_REVIEW_REASONS = {
    "analysis_context_changed", "analyzer_evidence_invalid", "analyzer_no_unique_job",
    "analyzer_result_invalid", "analyzer_unavailable", "application_already_assigned",
    "automatic_job_pending_verification",
    "application_candidate_invalid", "application_changed", "application_number_conflict",
    "filename_missing", "incomplete_relation", "job_context_changed", "job_context_invalid",
    "job_unresolved", "mailbox_owner_changed", "mapping_conflict", "mapping_requires_review",
    "shared_application_conflict", "shared_with_other_source", "source_changed",
    "source_set_changed", "standard_jobs_unavailable",
}


def _default_state_key(runtime, tables: dict) -> str:
    generation = hashlib.sha256(json.dumps([
        tables["投递来源"], tables["应聘记录"], tables["邮箱连接"],
    ], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()[:20]
    # 策略版本进入 key，旧模型批次游标原样保留且不会继续旧目标。
    return f"{runtime.prefix}:job-retry:{JOB_RETRY_BATCH_STRATEGY}:{generation}:batch-state"


def _initial_state() -> dict:
    return {
        "version": 1, "phase": "scan", "after_application": None,
        "retry_errors": [], "retry_queue": [], "deferred_errors": [],
    }


def _read_state(redis_client, key: str) -> dict:
    raw = redis_client.get(key)
    if raw is None:
        return _initial_state()
    try:
        state = json.loads(raw)
    except (TypeError, ValueError):
        raise RuntimeError("历史归岗批处理状态格式异常") from None
    if (not isinstance(state, dict) or set(state) != set(_initial_state())
            or state.get("version") != 1 or state.get("phase") not in {"scan", "retry"}
            or not (state.get("after_application") is None
                    or isinstance(state.get("after_application"), str))
            or any(not isinstance(state.get(name), list)
                   or any(not isinstance(item, str) for item in state[name])
                   for name in ("retry_errors", "retry_queue", "deferred_errors"))):
        raise RuntimeError("历史归岗批处理状态格式异常")
    return state


def _save_state(redis_client, key: str, state: dict) -> None:
    if not redis_client.set(key, json.dumps(state, ensure_ascii=False, separators=(",", ":"))):
        raise RuntimeError("历史归岗批处理状态保存失败")


def _renew_lock(lock) -> None:
    try:
        renewed = lock.reacquire()
    except RedisError:
        renewed = False
    if not renewed:
        raise RuntimeError("历史归岗批处理租约失效")


def _llm_encryption_key(env, worker) -> str | None:
    key = env.get("FEISHU_LLM_ENCRYPTION_KEY")
    if key_file := env.get("FEISHU_LLM_ENCRYPTION_KEY_FILE"):
        if key:
            raise ValueError("模型加密密钥只配置文件或环境变量其中一项")
        key = worker._restricted_file(key_file).read_text().strip()
    return key


def _admin_open_ids(runtime) -> list[str]:
    rows = runtime.client.search_records(runtime.members_table, field_names=[
        "企业标识", "应用内用户标识", "招聘角色", "启用",
    ])
    admins = []
    for row in rows:
        fields = row["fields"]
        open_id = _plain(fields.get("应用内用户标识"))
        if (fields.get("启用") is True and _plain(fields.get("企业标识")) == runtime.tenant_key
                and fields.get("招聘角色") == "招聘管理员" and open_id.startswith("ou_")):
            admins.append(open_id)
    result = sorted(set(admins))
    if not result:
        raise RuntimeError("未找到已启用的招聘管理员")
    return result


def retry_job_analysis_batch(runtime, *, tables: dict, limit: int,
                             intake_factory: Callable[[str], object],
                             state_key: str | None = None) -> dict:
    """按持久游标扫描旧失败记录，整轮结束后再重试临时错误。"""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("每批历史归岗数量须为 1 至 100")
    state_key = state_key or _default_state_key(runtime, tables)
    batch_lock = runtime.redis.lock(f"{state_key}:lock", timeout=900, blocking_timeout=0)
    if not batch_lock.acquire(blocking=False):
        raise RuntimeError("历史归岗批处理正在执行")
    try:
        state = _read_state(runtime.redis, state_key)
        rows = runtime.client.search_records(tables["投递来源"], {
            "conjunction": "and", "conditions": [
                {"field_name": "归岗依据", "operator": "is", "value": [JOB_RETRY_REASON]},
            ],
        }, field_names=["归岗依据", "关联应聘", "邮箱连接"])
        groups: dict[str, list[dict]] = {}
        incomplete_sources = 0
        for row in rows:
            fields = row["fields"]
            if _plain(fields.get("归岗依据")) != JOB_RETRY_REASON:
                continue
            applications = bitable_links(fields.get("关联应聘"), target_table_id=tables["应聘记录"])
            if len(applications) == 1:
                groups.setdefault(applications[0], []).append(row)
            else:
                incomplete_sources += 1

        results = Counter()
        review_reasons = Counter()
        if incomplete_sources:
            results["incomplete_relation"] = incomplete_sources
        attempted = updated_sources = 0
        intakes = {}

        def classify(application_id: str) -> str:
            nonlocal attempted, updated_sources
            group = sorted(groups[application_id], key=lambda row: row["record_id"])
            try:
                mailboxes = {
                    mailbox_id
                    for row in group
                    for mailbox_id in bitable_links(row["fields"].get("邮箱连接"),
                                                     target_table_id=tables["邮箱连接"])
                }
                if len(mailboxes) != 1:
                    results["mailbox_conflict"] += 1
                    return "mailbox_conflict"
                mailbox_id = next(iter(mailboxes))
                mailbox = runtime.client.get_record(tables["邮箱连接"], mailbox_id)["fields"]
                owners = sorted(person_ids(mailbox.get("飞书所有人")))
                if len(owners) != 1:
                    results["unowned_mailbox"] += 1
                    return "unowned_mailbox"
                attempted += 1
                intake = intakes.get(owners[0])
                if intake is None:
                    intake = intake_factory(owners[0])
                    intakes[owners[0]] = intake
                result = intake.retry_job_analysis(group[0]["record_id"])
            except Exception:
                results["retry_error"] += 1
                return "retry_error"
            status = result.get("status") if isinstance(result, dict) else None
            source_count = result.get("source_count") if isinstance(result, dict) else None
            if (status not in _RESULT_STATUSES or type(source_count) is not int or source_count < 0
                    or (status in {"updated", "already_done"} and source_count > len(group))):
                results["invalid_result"] += 1
                return "invalid_result"
            results[status] += 1
            if status == "needs_review":
                review_reason = result.get("review_reason") or result.get("reason")
                # 只输出固定原因码，异常返回中的记录标识或原文统一计入 other。
                if not isinstance(review_reason, str) or review_reason not in _REVIEW_REASONS:
                    review_reason = "other"
                review_reasons[review_reason] += 1
            if status in {"updated", "already_done"}:
                updated_sources += source_count
            return status

        cycle_complete = False
        if state["phase"] == "scan":
            after = state["after_application"]
            pending = [application_id for application_id in sorted(groups)
                       if after is None or application_id > after]
            selected = pending[:limit]
            for application_id in selected:
                status = classify(application_id)
                state["after_application"] = application_id
                if status == "retry_error" and application_id not in state["retry_errors"]:
                    state["retry_errors"].append(application_id)
                elif status != "retry_error" and application_id in state["retry_errors"]:
                    state["retry_errors"].remove(application_id)
                _renew_lock(batch_lock)
                _save_state(runtime.redis, state_key, state)
            if len(pending) <= len(selected):
                state["after_application"] = None
                if state["retry_errors"]:
                    state.update(phase="retry", retry_queue=state["retry_errors"], retry_errors=[])
                else:
                    state = _initial_state()
                    cycle_complete = True
                _renew_lock(batch_lock)
                _save_state(runtime.redis, state_key, state)
        else:
            selected = list(state["retry_queue"][:limit])
            for application_id in selected:
                state["retry_queue"].remove(application_id)
                if application_id not in groups:
                    results["no_longer_pending"] += 1
                else:
                    status = classify(application_id)
                    if status == "retry_error" and application_id not in state["deferred_errors"]:
                        state["deferred_errors"].append(application_id)
                _renew_lock(batch_lock)
                _save_state(runtime.redis, state_key, state)
            if not state["retry_queue"]:
                deferred = list(state["deferred_errors"])
                state = _initial_state()
                state["retry_errors"] = deferred
                cycle_complete = not deferred
                _renew_lock(batch_lock)
                _save_state(runtime.redis, state_key, state)

        pending_retry_applications = len(set(
            state["retry_errors"] + state["retry_queue"] + state["deferred_errors"]
        ))
        return {
            "scanned_sources": len(rows),
            "candidate_applications": len(groups),
            "attempted_applications": attempted,
            "result_counts": dict(sorted(results.items())),
            "review_reason_counts": dict(sorted(review_reasons.items())),
            "updated_sources": updated_sources,
            "phase": state["phase"],
            "cycle_complete": cycle_complete,
            "pending_retry_applications": pending_retry_applications,
        }
    finally:
        try:
            batch_lock.release()
        except RedisError:
            pass


def main() -> int:
    env = os.environ
    limit = int(env.get("FEISHU_JOB_RETRY_LIMIT", "1"))
    if not 1 <= limit <= 100:
        raise ValueError("FEISHU_JOB_RETRY_LIMIT 须为 1 至 100")
    tables = json.loads(env["FEISHU_INTAKE_TABLES_JSON"])
    redis_client = Redis.from_url(env["FEISHU_REDIS_URL"], decode_responses=True, socket_timeout=5)
    runtime = build_runtime(env, redis_client=redis_client)
    spec = importlib.util.spec_from_file_location(
        "job_retry_mailbox", Path(__file__).with_name("feishu_mailbox.py"),
    )
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    admin_ids = _admin_open_ids(runtime)

    def intake_factory(owner_id: str) -> FeishuResumeIntake:
        job_analyzer = create_job_analyzer(
            runtime, table_id=tables.get("LLM 配置"), owner_id=owner_id,
            encryption_key_reader=lambda: _llm_encryption_key(env, worker),
        )
        return FeishuResumeIntake(
            runtime.client, redis_client, table_ids=tables,
            schema_path=env["FEISHU_TABLE_SCHEMA_PATH"], base_scope=env["FEISHU_APP_TOKEN"],
            actor_id=None, owner_ids=[owner_id], admin_ids=admin_ids,
            job_analyzer=job_analyzer,
            application_lock_prefix=runtime.prefix,
        )

    try:
        summary = retry_job_analysis_batch(runtime, tables=tables, limit=limit, intake_factory=intake_factory)
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return 0
    finally:
        runtime.client.close()
        redis_client.close()


if __name__ == "__main__":
    raise SystemExit(main())
