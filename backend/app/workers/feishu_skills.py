"""独立招聘技能HTTP服务工厂，不加载旧HR配置、数据库或Celery。"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from app.services.feishu_llm import SharedLLM
from app.services.feishu_login import FeishuLogin
from app.services.feishu_recruitment import RecruitmentError, build_runtime
from app.services.feishu_skill_api import create_skill_app
from app.services.feishu_web_mailboxes import MailboxService


def create_app():
    env = os.environ
    if not (env.get("FEISHU_WEB_LOGIN_REDIRECT_URI") or env.get("FEISHU_LOGIN_REDIRECT_URI")):
        raise RecruitmentError("请配置飞书登录回调")
    runtime = build_runtime(env)
    return build_app(runtime, env)


def build_app(runtime, env):
    login = None
    if skill_callback := env.get("FEISHU_LOGIN_REDIRECT_URI"):
        login = FeishuLogin(runtime, app_secret=env["FEISHU_APP_SECRET"], redirect_uri=skill_callback)
    web_login = None
    if web_callback := env.get("FEISHU_WEB_LOGIN_REDIRECT_URI"):
        if urlsplit(web_callback).path != "/api/feishu-recruitment/auth/callback":
            raise RecruitmentError("飞书网页登录回调路径必须为 /api/feishu-recruitment/auth/callback")
        web_login = FeishuLogin(runtime, app_secret=env["FEISHU_APP_SECRET"], redirect_uri=web_callback,
                                namespace="web")
    tables = json.loads(env["FEISHU_INTAKE_TABLES_JSON"])
    # workers 包会引导 Celery；复用独立执行器的清单解析时按文件加载。
    spec = importlib.util.spec_from_file_location("recruitment_mailbox_manifest", Path(__file__).with_name("feishu_mailbox.py"))
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    encryption_key = env.get("FEISHU_LLM_ENCRYPTION_KEY")
    if key_file := env.get("FEISHU_LLM_ENCRYPTION_KEY_FILE"):
        if encryption_key:
            raise RecruitmentError("模型加密密钥只配置文件或环境变量其中一项")
        encryption_key = worker._restricted_file(key_file).read_text().strip()
    manager_open_ids = json.loads(env.get("FEISHU_LLM_MANAGER_OPEN_IDS", "[]"))
    if (not isinstance(manager_open_ids, list)
            or any(not isinstance(open_id, str) or not open_id.startswith("ou_") for open_id in manager_open_ids)):
        raise RecruitmentError("FEISHU_LLM_MANAGER_OPEN_IDS 须为已核实的飞书 open_id 数组")
    llm = SharedLLM(runtime, table_id=tables.get("LLM 配置"), encryption_key=encryption_key,
                    manager_open_ids=manager_open_ids)
    connections = []
    if env.get("FEISHU_MAILBOX_MANIFEST_FILE") or env.get("FEISHU_MAILBOX_CONFIG_FILE"):
        connections = [{"connection_id": item["FEISHU_MAILBOX_CONNECTION_ID"],
                        "owner_open_id": item["FEISHU_MAILBOX_OWNER_OPEN_ID"]}
                       for item in worker.mailbox_environments(env)]
    calendar = None
    if env.get("FEISHU_WECOM_MEMBERS_FILE"):
        from app.integrations.wecom import WeComAPIConfig
        from app.services.feishu_calendar import FeishuCalendar
        members = json.loads(worker._restricted_file(env["FEISHU_WECOM_MEMBERS_FILE"]).read_text())
        calendar = FeishuCalendar(runtime, tables=tables,
                                  config=WeComAPIConfig(corp_id=env["FEISHU_WECOM_CORP_ID"],
                                                       agent_id=env["FEISHU_WECOM_AGENT_ID"],
                                                       secret=env["FEISHU_WECOM_SECRET"]),
                                  member_userids=members)
    mailbox_settings = None
    if web_login:
        mailbox_settings = MailboxService(runtime, tables=tables, env=env, worker=worker, connections={})
    return create_skill_app(runtime, login=login, tables=tables, mailbox_connections=connections,
                            calendar=calendar, web_login=web_login, llm=llm, mailbox_settings=mailbox_settings)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(create_app(), host="0.0.0.0", port=8791, access_log=False)
