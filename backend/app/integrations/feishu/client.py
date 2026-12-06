"""限定单个 Base 的飞书自建应用客户端，不接收外部请求地址。

协议依据飞书官方 Python SDK 的 auth/v3、bitable/v1 和 im/v1 请求模型；
人员字段始终使用 open_id，返回字段保持接口原样，授权判断交给招聘业务层。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Sequence
from types import TracebackType

import httpx

_API_BASE = "https://open.feishu.cn/open-apis"
_MAX_RESUME_BYTES = 20 * 1024 * 1024
logger = logging.getLogger("feishu_mailbox")


class FeishuError(RuntimeError):
    """可安全写入日志的摘要；结果未知的写请求必须先读回，不能直接重试。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
        outcome_unknown: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.outcome_unknown = outcome_unknown


def _identifier(value: str) -> str:
    """标识仅能占据一个路径段，防止入站参数改写固定域名或 Base 路径。"""
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None:
        raise FeishuError("飞书资源标识格式无效")
    return value


def bitable_links(value: object, *, target_table_id: str | None = None) -> list[str]:
    """关联写入用字符串数组；GET 为 text 片段，search 为 link_record_ids 对象。"""
    if value is None:
        return []
    if isinstance(value, dict):
        if not value:
            return []
        if (set(value) == {"link_record_ids"} and isinstance(value["link_record_ids"], list)
                and all(isinstance(record_id, str) for record_id in value["link_record_ids"])):
            return value["link_record_ids"]
        raise ValueError("Base 关联搜索字段必须是 link_record_ids 字符串数组或空对象")
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    if isinstance(value, list) and all(
        isinstance(v, dict) and v.get("type") == "text"
        and ((isinstance(v.get("record_ids"), list)
              and all(isinstance(record_id, str) for record_id in v["record_ids"]))
             or ("record_ids" not in v and v.get("text_arr") == []))
        and isinstance(v.get("table_id"), str) and v["table_id"]
        for v in value
    ):
        if target_table_id is not None and any(v["table_id"] != target_table_id for v in value):
            raise ValueError("Base 关联字段返回了错误的目标表")
        # 空关联的真实 GET 片段省略 record_ids，仅带空 text_arr 和目标表。
        return [record_id for fragment in value for record_id in fragment.get("record_ids", [])]
    raise ValueError("Base 关联字段必须是 record_id 字符串数组或含 record_ids 的 text 片段")


class FeishuClient:
    def __init__(
        self,
        app_id: str,
        app_secret: str,
        app_token: str,
        *,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not app_id or not app_secret:
            raise FeishuError("飞书应用凭据未配置")
        self._app_id = app_id
        self._app_secret = app_secret
        self._app_token = _identifier(app_token)
        self._tenant_access_token = ""
        self._token_valid_until = 0.0
        self._token_lock = threading.Lock()
        self._http = httpx.Client(
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> FeishuClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _get_tenant_access_token(self) -> str:
        # 同一客户端的并发任务只刷新一次；使用单调时钟，避免系统校时延长有效期。
        with self._token_lock:
            started = time.monotonic()
            if self._tenant_access_token and started < self._token_valid_until:
                return self._tenant_access_token
            payload = self._send(
                "POST",
                "/auth/v3/tenant_access_token/internal",
                action="飞书鉴权",
                body={"app_id": self._app_id, "app_secret": self._app_secret},
            )
            token = payload.get("tenant_access_token")
            expire = payload.get("expire")
            if not isinstance(token, str) or not token or type(expire) is not int or expire <= 0:
                raise FeishuError("飞书鉴权失败：响应格式错误")
            self._tenant_access_token = token
            self._token_valid_until = started + expire - min(60, expire / 10)
            return token

    def _send(
        self,
        method: str,
        path: str,
        *,
        action: str,
        params: dict | None = None,
        body: dict | None = None,
        token: str | None = None,
        write: bool = False,
        form: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        started = time.monotonic()
        response = None
        try:
            response = self._http.request(
                method,
                f"{_API_BASE}{path}",
                params=params,
                json=body,
                data=form,
                files=files,
                headers=headers,
            )
        except httpx.HTTPError:
            # 原始异常可能包含 URL、Authorization 或请求正文，不挂接到可展示异常链。
            raise FeishuError(f"{action}失败：网络异常", outcome_unknown=write) from None
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= 2:
                # 慢请求仅记录固定动作和数值诊断，URL、鉴权头和业务正文均留在请求内部。
                api_code = None
                try:
                    api_code = response.json().get("code") if response is not None else None
                except (ValueError, AttributeError):
                    pass
                logger.warning("飞书慢请求 action=%s method=%s elapsed=%.3f status=%s api_code=%s write=%s",
                               action, method, elapsed, response.status_code if response is not None else None,
                               api_code if type(api_code) is int else None, write)
        if not response.is_success:
            try:
                error_code = response.json().get("code")
            except (ValueError, AttributeError):
                error_code = None
            raise FeishuError(
                f"{action}失败：HTTP {response.status_code}",
                code=error_code if type(error_code) is int else None,
                http_status=response.status_code,
                outcome_unknown=write and (response.status_code >= 500 or response.status_code == 408),
            )
        try:
            payload = response.json()
        except ValueError:
            raise FeishuError(f"{action}失败：响应格式错误", outcome_unknown=write) from None
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise FeishuError(f"{action}失败：响应格式错误", outcome_unknown=write)
        if payload["code"] != 0:
            # msg/error 中可能回显人员数据和凭据，只输出固定动作与数值错误码。
            raise FeishuError(f"{action}失败：错误码 {payload['code']}", code=payload["code"])
        return payload

    def _request(
        self,
        method: str,
        path: str,
        *,
        action: str,
        params: dict | None = None,
        body: dict | None = None,
        write: bool = False,
        form: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> dict:
        # 鉴权失败发生在业务请求发出前，不应被标成招聘状态已写入但结果未知。
        token = self._get_tenant_access_token()
        payload = self._send(
            method, path, action=action, params=params, body=body, token=token, write=write,
            form=form, files=files,
        )
        if not isinstance(payload.get("data"), dict):
            raise FeishuError(f"{action}失败：响应格式错误", outcome_unknown=write)
        return payload["data"]

    def _table_path(self, table_id: str) -> str:
        return f"/bitable/v1/apps/{self._app_token}/tables/{_identifier(table_id)}"

    def _paginate(
        self,
        method: str,
        path: str,
        *,
        action: str,
        params: dict,
        body: dict | None = None,
    ) -> list[dict]:
        items: list[dict] = []
        seen_tokens: set[str] = set()
        params = dict(params)
        while True:
            data = self._request(method, path, action=action, params=params, body=body)
            page_items = data.get("items")
            if (
                not isinstance(page_items, list)
                or any(not isinstance(item, dict) for item in page_items)
                or type(data.get("has_more")) is not bool
            ):
                raise FeishuError(f"{action}失败：分页响应格式错误")
            items.extend(page_items)
            if not data["has_more"]:
                return items
            page_token = data.get("page_token")
            if not isinstance(page_token, str) or not page_token or page_token in seen_tokens:
                # 授权表不能因缺失/循环游标静默返回半份数据。
                raise FeishuError(f"{action}失败：分页游标无效")
            seen_tokens.add(page_token)
            params["page_token"] = page_token

    def list_fields(self, table_id: str) -> list[dict]:
        """读取完整字段定义，供业务层按真实字段类型校验招聘表配置。"""
        return self._paginate(
            "GET",
            f"{self._table_path(table_id)}/fields",
            action="读取飞书字段",
            params={"page_size": 100},
        )

    def search_records(
        self,
        table_id: str,
        filter: dict | None = None,
        page_size: int = 100,
        *,
        field_names: list[str] | None = None,
    ) -> list[dict]:
        """沿用飞书 filter/field_names，人员字段的 id 保持 open_id 语义。"""
        if type(page_size) is not int or not 1 <= page_size <= 500:
            raise FeishuError("飞书查询分页大小无效")
        body: dict = {}
        if filter is not None:
            body["filter"] = filter
        if field_names is not None:
            body["field_names"] = field_names
        return self._paginate(
            "POST",
            f"{self._table_path(table_id)}/records/search",
            action="查询飞书记录",
            params={"user_id_type": "open_id", "page_size": page_size},
            body=body,
        )

    def _batch_get_records(self, table_id: str, record_ids: list[str]) -> tuple[dict[str, dict], list[str], list[str]]:
        """每个请求 ID 必须唯一出现在可读、缺失或无权限结果中，拒绝不完整批次。"""
        data = self._request(
            "POST",
            f"{self._table_path(table_id)}/records/batch_get",
            action="读取飞书记录",
            body={"record_ids": record_ids, "user_id_type": "open_id", "automatic_fields": True},
        )
        records = data.get("records", [])
        absent = data.get("absent_record_ids", [])
        forbidden = data.get("forbidden_record_ids", [])
        if (not isinstance(records, list)
                or any(not isinstance(record, dict) or not isinstance(record.get("record_id"), str)
                       or not isinstance(record.get("fields"), dict) for record in records)
                or not isinstance(absent, list) or any(not isinstance(value, str) for value in absent)
                or not isinstance(forbidden, list) or any(not isinstance(value, str) for value in forbidden)):
            raise FeishuError("读取飞书记录失败：响应格式错误")
        observed_ids = [record["record_id"] for record in records] + absent + forbidden
        if len(observed_ids) != len(record_ids) or set(observed_ids) != set(record_ids):
            raise FeishuError("读取飞书记录失败：响应格式错误")
        return {record["record_id"]: record for record in records}, absent, forbidden

    def get_records(self, table_id: str, record_ids: Sequence[str]) -> list[dict]:
        """按关联 ID 分批读取可见记录；缺失和无权限行保持查询列表中的不可见语义。"""
        if isinstance(record_ids, (str, bytes)) or not isinstance(record_ids, Sequence):
            raise FeishuError("飞书记录标识须为列表")
        # 先校验全部输入，避免后续批次出现无效 ID 时已发送部分读取请求。
        unique_ids = list(dict.fromkeys(_identifier(record_id) for record_id in record_ids))
        records = {}
        for start in range(0, len(unique_ids), 100):
            batch, _, _ = self._batch_get_records(table_id, unique_ids[start:start + 100])
            records.update(batch)
        return [records[record_id] for record_id in unique_ids if record_id in records]

    def get_record(self, table_id: str, record_id: str) -> dict:
        """按已授权 record_id 读回原记录，供写入后核验。"""
        record_id = _identifier(record_id)
        # 单记录 GET 在线上响应缓慢，复用官方批量查询单 ID，保留原错误语义。
        records, absent, forbidden = self._batch_get_records(table_id, [record_id])
        if forbidden:
            raise FeishuError("读取飞书记录失败：记录访问权限不足", code=1254302)
        if absent:
            raise FeishuError("读取飞书记录失败：记录不存在", code=1254043)
        return records[record_id]

    def update_record(self, table_id: str, record_id: str, fields: dict) -> dict:
        """仅提交业务层授权的字段；响应丢失时交由业务层读回，不重复更新。"""
        data = self._request(
            "PUT",
            f"{self._table_path(table_id)}/records/{_identifier(record_id)}",
            action="更新飞书记录",
            params={"user_id_type": "open_id"},
            body={"fields": fields},
            write=True,
        )
        if not isinstance(data.get("record"), dict) or not isinstance(data["record"].get("fields"), dict):
            raise FeishuError("更新飞书记录失败：响应格式错误", outcome_unknown=True)
        return data["record"]

    def create_record(self, table_id: str, fields: dict) -> dict:
        """创建一条招聘执行记录；未确认结果时不能再次创建。"""
        data = self._request(
            "POST",
            f"{self._table_path(table_id)}/records",
            action="创建飞书记录",
            params={"user_id_type": "open_id"},
            body={"fields": fields},
            write=True,
        )
        if not isinstance(data.get("record"), dict) or not isinstance(data["record"].get("fields"), dict):
            raise FeishuError("创建飞书记录失败：响应格式错误", outcome_unknown=True)
        return data["record"]

    def delete_record(self, table_id: str, record_id: str) -> None:
        """删除已由业务层核权的配置记录；未知结果交由调用方查询确认。"""
        data = self._request(
            "DELETE",
            f"{self._table_path(table_id)}/records/{_identifier(record_id)}",
            action="删除飞书记录",
            write=True,
        )
        if data.get("deleted") is not True or data.get("record_id") != record_id:
            raise FeishuError("删除飞书记录失败：响应格式错误", outcome_unknown=True)

    def reply_message(self, message_id: str, text: str, uuid: str | None = None) -> dict:
        """只回复当前入站消息；调用方提供稳定 uuid 以关联同一执行结果。"""
        body = {"msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)}
        if uuid is not None:
            body["uuid"] = uuid
        data = self._request(
            "POST",
            f"/im/v1/messages/{_identifier(message_id)}/reply",
            action="回复飞书消息",
            body=body,
            write=True,
        )
        if not isinstance(data.get("message_id"), str) or not data["message_id"]:
            raise FeishuError("回复飞书消息失败：响应格式错误", outcome_unknown=True)
        return data

    def upload_bitable_file(self, file_name: str, data: bytes) -> dict:
        """上传内存中的简历原件到唯一 Base；返回 file_token，关联附件字段由业务层执行。"""
        if (not isinstance(file_name, str) or not file_name.strip() or len(file_name) > 250
                or any(character in file_name for character in "/\\")
                or any(ord(character) < 32 or ord(character) == 127 for character in file_name)):
            raise FeishuError("飞书附件名称无效，须提供不含路径的文件名")
        if not isinstance(data, bytes) or not 0 < len(data) <= _MAX_RESUME_BYTES:
            raise FeishuError("飞书附件内容无效，须提供不超过 20 MiB 的非空二进制原件")
        try:
            result = self._request(
                "POST",
                "/drive/v1/medias/upload_all",
                action="上传飞书招聘附件",
                form={"file_name": file_name, "parent_type": "bitable_file",
                      "parent_node": self._app_token, "size": str(len(data))},
                files={"file": (file_name, data, "application/octet-stream")},
                write=True,
            )
        except FeishuError as exc:
            # 上传接口会以 HTTP 200 返回内部超时/错误；此时不能认定原件尚未保存并重传。
            if exc.code in {1061001, 1061006, 1061045}:
                exc.outcome_unknown = True
            raise
        if not isinstance(result.get("file_token"), str) or not result["file_token"]:
            raise FeishuError("上传飞书招聘附件失败：响应格式错误", outcome_unknown=True)
        return result

    def download_bitable_file(self, file_token: str, *, table_id: str, field_id: str, record_id: str) -> bytes:
        """只接受业务层重新读到的附件字段；不访问记录中可能附带的外部地址。"""
        file_token = _identifier(file_token)
        # 开启高级权限的 Base 要求指定附件所在的表、列和记录，飞书据此校验下载权限。
        params = {"extra": json.dumps({"bitablePerm": {
            "tableId": _identifier(table_id),
            "attachments": {_identifier(field_id): {_identifier(record_id): [file_token]}},
        }})}
        headers = {"Authorization": f"Bearer {self._get_tenant_access_token()}"}
        try:
            with self._http.stream("GET", f"{_API_BASE}/drive/v1/medias/{file_token}/download",
                                   headers=headers, params=params) as response:
                if not response.is_success or response.headers.get("content-type", "").startswith("application/json"):
                    try:
                        code = response.json().get("code")
                    except (ValueError, AttributeError):
                        code = None
                    if code == 99991672:
                        raise FeishuError("招聘数字员工尚未开通“下载云文档中的图片和附件”应用权限，请在飞书开放平台开通后重试",
                                          code=code, http_status=response.status_code)
                    raise FeishuError("读取飞书简历附件失败，请核对飞书附件访问权限",
                                      code=code, http_status=response.status_code)
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    data.extend(chunk)
                    if len(data) > _MAX_RESUME_BYTES:
                        raise FeishuError("飞书简历附件超过 20 MiB")
        except httpx.HTTPError:
            raise FeishuError("读取飞书简历附件失败：网络异常") from None
        if not data:
            raise FeishuError("飞书返回了空的简历附件")
        return bytes(data)

    def bitable_attachment_url(self, file_token: str, *, table_id: str, field_id: str, record_id: str) -> str:
        """点击时换取当前附件直链，避免持久保存会过期的素材链接。"""
        file_token = _identifier(file_token)
        result = self._request("GET", "/drive/v1/medias/batch_get_tmp_download_url", action="获取飞书附件链接",
                               params={"file_tokens": [file_token], "extra": json.dumps({"bitablePerm": {
                                   "tableId": _identifier(table_id),
                                   "attachments": {_identifier(field_id): {_identifier(record_id): [file_token]}},
                               }})})
        items = result.get("tmp_download_urls", [])
        matching = [item for item in items if item.get("file_token") == file_token]
        if len(matching) != 1:
            raise FeishuError("飞书未返回该附件的有效链接")
        url = matching[0].get("tmp_download_url")
        if not isinstance(url, str) or httpx.URL(url).scheme != "https":
            raise FeishuError("飞书返回的附件链接格式无效")
        return url

    def send_text_message(self, open_id: str, text: str, uuid: str) -> dict:
        """仅向明确的应用内用户发通知；稳定 uuid 由业务层按操作和接收者生成。"""
        if not isinstance(open_id, str) or re.fullmatch(r"ou_[A-Za-z0-9_-]+", open_id) is None:
            raise FeishuError("飞书通知接收人须为明确的 open_id")
        if not isinstance(uuid, str) or not uuid.strip() or len(uuid) > 50:
            raise FeishuError("飞书通知须提供不超过 50 字符的稳定 uuid")
        if not isinstance(text, str) or not text.strip():
            raise FeishuError("飞书通知文本不能为空")
        body = {"receive_id": open_id, "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False), "uuid": uuid}
        if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > 150 * 1024:
            raise FeishuError("飞书通知文本超出 150 KiB 请求上限")
        # 飞书仅在一小时内按 uuid 去重；超过窗口的未知结果仍由业务层持久防重，不能盲重发。
        result = self._request(
            "POST",
            "/im/v1/messages",
            action="发送飞书通知",
            params={"receive_id_type": "open_id"},
            body=body,
            write=True,
        )
        if not isinstance(result.get("message_id"), str) or not result["message_id"]:
            raise FeishuError("发送飞书通知失败：响应格式错误", outcome_unknown=True)
        return result

    def send_group_text_message(self, chat_id: str, text: str, mention_open_ids: Sequence[str], uuid: str) -> dict:
        """群通知使用当前应用 open_id 明确 @ 负责人，发送结果仍按稳定 uuid 留痕。"""
        if not isinstance(chat_id, str) or re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat_id) is None:
            raise FeishuError("飞书群通知须提供明确的 chat_id")
        if (isinstance(mention_open_ids, (str, bytes)) or not mention_open_ids
                or any(not isinstance(value, str) or re.fullmatch(r"ou_[A-Za-z0-9_-]+", value) is None
                       for value in mention_open_ids)):
            raise FeishuError("飞书群通知须指定明确的负责人 open_id")
        if not isinstance(uuid, str) or not uuid.strip() or len(uuid) > 50:
            raise FeishuError("飞书通知须提供不超过 50 字符的稳定 uuid")
        if not isinstance(text, str) or not text.strip():
            raise FeishuError("飞书通知文本不能为空")
        mentions = " ".join(f'<at user_id="{value}"></at>' for value in dict.fromkeys(mention_open_ids))
        body = {"receive_id": chat_id, "msg_type": "text",
                "content": json.dumps({"text": f"{mentions}\n{text}"}, ensure_ascii=False), "uuid": uuid}
        if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > 150 * 1024:
            raise FeishuError("飞书通知文本超出 150 KiB 请求上限")
        result = self._request("POST", "/im/v1/messages", action="发送飞书群通知",
                               params={"receive_id_type": "chat_id"}, body=body, write=True)
        if not isinstance(result.get("message_id"), str) or not result["message_id"]:
            raise FeishuError("发送飞书群通知失败：响应格式错误", outcome_unknown=True)
        return result

    def send_group_card_message(self, chat_id: str, card: dict, uuid: str) -> dict:
        """发送既定招聘通知卡片，稳定 uuid 与来源永久发送回执共同防重。"""
        if not isinstance(chat_id, str) or re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat_id) is None:
            raise FeishuError("飞书群通知须提供明确的 chat_id")
        if not isinstance(uuid, str) or not uuid.strip() or len(uuid) > 50:
            raise FeishuError("飞书通知须提供不超过 50 字符的稳定 uuid")
        if not isinstance(card, dict) or card.get("schema") != "2.0" or not isinstance(card.get("body"), dict):
            raise FeishuError("飞书简历通知卡片格式无效")
        body = {"receive_id": chat_id, "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False), "uuid": uuid}
        if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > 30 * 1024:
            raise FeishuError("飞书通知卡片超出 30 KiB 请求上限")
        result = self._request("POST", "/im/v1/messages", action="发送飞书简历卡片",
                               params={"receive_id_type": "chat_id"}, body=body, write=True)
        if not isinstance(result.get("message_id"), str) or not result["message_id"]:
            raise FeishuError("发送飞书简历卡片失败：响应格式错误", outcome_unknown=True)
        return result
