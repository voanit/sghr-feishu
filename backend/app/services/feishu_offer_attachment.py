"""候选人专属 Offer 原件上传，上传与附件写回分别留痕以恢复确定结果。"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from redis.exceptions import LockError
from starlette.concurrency import run_in_threadpool

from app.integrations.feishu import FeishuError

_MAX_BYTES = 20 * 1024 * 1024
_RECORD_ID = r"^rec[A-Za-z0-9_-]{1,100}$"
_STATES = {"uploading", "upload_unknown", "uploaded", "writing", "write_unknown", "done"}


def _tokens(fields: dict) -> list[str]:
    attachments = fields.get("Offer附件") or []
    if (not isinstance(attachments, list) or any(not isinstance(file, dict)
            or not isinstance(file.get("file_token"), str) or not file["file_token"] for file in attachments)):
        raise HTTPException(409, "Offer 附件格式异常，请先在飞书核对")
    return [file["file_token"] for file in attachments]


def create_offer_attachment_router(runtime, *, tables: dict[str, str], principal: Callable,
                                   require_origin: Callable, managed_application: Callable) -> APIRouter:
    """挂载到网站 API 前缀，授权函数与修改应聘阶段共用同一记录范围。"""
    router = APIRouter()

    def store(key: str, receipt: dict) -> None:
        # 上传拿到 token 后先持久保住结果；租约失效时也不得把已上传原件恢复为新上传。
        if not runtime.redis.set(key, json.dumps(receipt, ensure_ascii=False)):
            raise HTTPException(503, "Offer 附件执行回执保存失败，请保留原文件并联系管理员核对")

    def read(key: str) -> dict | None:
        value = runtime.redis.get(key)
        if value is None:
            return None
        try:
            receipt = json.loads(value)
        except (TypeError, ValueError):
            raise HTTPException(409, "Offer 附件执行回执异常，请管理员核对") from None
        if not isinstance(receipt, dict):
            raise HTTPException(409, "Offer 附件执行回执异常，请管理员核对")
        return receipt

    def apply(application_id: str, open_id: str, name: str, data: bytes) -> dict:
        digest = hashlib.sha256(name.encode() + b"\0" + data).hexdigest()
        prefix = f"{runtime.prefix}:offer-attachment:{application_id}"
        key, active_key = f"{prefix}:{digest}", f"{prefix}:active"
        lock = runtime.redis.lock(f"{runtime.prefix}:web-stage:lock:{application_id}", timeout=120, blocking_timeout=0)

        def renew() -> None:
            if not lock.reacquire():
                raise HTTPException(409, "该应聘的 Offer 附件处理锁已失效，请稍后核对原操作")

        try:
            with lock:
                fields = managed_application(application_id, open_id)
                runtime._schema(tables["应聘记录"], {"Offer附件": 17})
                active, receipt = read(active_key), read(key)
                if active and active.get("key") != key:
                    raise HTTPException(409, "该应聘有尚未核实的 Offer 附件，请先核对原文件")
                if active and receipt is None:
                    raise HTTPException(409, "原 Offer 附件执行凭证尚未保存完整，请管理员核对")
                if receipt is not None:
                    if (receipt.get("open_id") != open_id or receipt.get("name") != name
                            or receipt.get("digest") != digest or receipt.get("state") not in _STATES
                            or not isinstance(receipt.get("before"), list)
                            or any(not isinstance(token, str) for token in receipt["before"])):
                        raise HTTPException(409, "原 Offer 附件请求与当前内容或操作人不一致，请管理员核对")
                    if receipt["state"] in {"uploading", "upload_unknown"}:
                        raise HTTPException(409, "Offer 原件上传结果尚未核实，请在飞书核对，禁止重复上传")
                    if not isinstance(receipt.get("file_token"), str) or not receipt["file_token"]:
                        raise HTTPException(409, "原 Offer 附件凭证缺少文件标识，请管理员核对")
                else:
                    receipt = {"open_id": open_id, "name": name, "digest": digest,
                               "before": _tokens(fields), "state": "uploading"}
                    renew()
                    # 活动标记先写入，进程中断或换文件名也不能绕开同一候选人的未确认上传。
                    store(active_key, {"key": key})
                    store(key, receipt)
                    renew()
                    try:
                        result = runtime.client.upload_bitable_file(name, data)
                    except FeishuError as exc:
                        if exc.outcome_unknown:
                            store(key, {**receipt, "state": "upload_unknown"})
                            raise HTTPException(409, "Offer 原件上传结果尚未核实，请在飞书核对，禁止重复上传") from None
                        runtime.redis.delete(key)
                        runtime.redis.delete(active_key)
                        raise
                    token = result.get("file_token")
                    if not isinstance(token, str) or not token:
                        raise HTTPException(409, "Offer 原件上传结果缺少文件标识，请管理员核对")
                    receipt = {**receipt, "state": "uploaded", "file_token": token}
                    store(key, receipt)

                token = receipt["file_token"]
                renew()
                current = managed_application(application_id, open_id)
                current_tokens = _tokens(current)
                if current_tokens != [token]:
                    if receipt["state"] == "done":
                        raise HTTPException(409, "当前 Offer 附件已被替换，本次没有覆盖较新的原件")
                    if receipt["state"] in {"writing", "write_unknown"}:
                        raise HTTPException(409, "Offer 附件写回结果尚未核实，请在飞书核对原记录")
                    if current_tokens != receipt["before"]:
                        raise HTTPException(409, "当前 Offer 附件已变化，请先在飞书核对原记录")
                    store(key, {**receipt, "state": "writing"})
                    renew()
                    try:
                        runtime.client.update_record(tables["应聘记录"], application_id, {"Offer附件": [{"file_token": token}]})
                    except FeishuError as exc:
                        store(key, {**receipt, "state": "write_unknown" if exc.outcome_unknown else "uploaded"})
                        if not exc.outcome_unknown:
                            raise
                    current = managed_application(application_id, open_id)
                    if _tokens(current) != [token]:
                        store(key, {**receipt, "state": "write_unknown"})
                        raise HTTPException(409, "Offer 附件写回结果尚未核实，请在飞书核对原记录")
                renew()
                store(key, {**receipt, "state": "done"})
                runtime.redis.delete(active_key)
                return {"attachments": [{"name": name}]}
        except LockError:
            raise HTTPException(409, "该应聘正在更新，请稍后核对本次 Offer 附件") from None

    @router.post("/applications/{application_id}/offer-attachment", dependencies=[Depends(require_origin)])
    async def upload(request: Request, application_id: str = Path(pattern=_RECORD_ID), open_id: str = Depends(principal)):
        await run_in_threadpool(managed_application, application_id, open_id)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/pdf":
            raise HTTPException(415, "Offer 原件仅支持 PDF 文件")
        try:
            name = unquote(request.headers.get("x-file-name", ""), errors="strict")
        except UnicodeDecodeError:
            raise HTTPException(400, "Offer 文件名编码无效") from None
        if (not name.strip() or len(name) > 250 or not name.lower().endswith(".pdf")
                or any(character in name for character in "/\\")
                or any(ord(character) < 32 or ord(character) == 127 for character in name)):
            raise HTTPException(400, "请提供不含路径的 PDF 文件名")
        body = bytearray()
        # 按实际收到的字节限流，Content-Length 缺失或不准确时仍限制为20MiB。
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_BYTES:
                raise HTTPException(413, "Offer PDF 不能超过 20 MiB")
            body.extend(chunk)
        if not body.startswith(b"%PDF-"):
            raise HTTPException(415, "文件内容不是有效 PDF，请上传已确认的 Offer PDF")
        return await run_in_threadpool(apply, application_id, open_id, name, bytes(body))

    return router
