"""企业微信最小 HTTP 客户端。

提供以下最小能力：
- 用 corp_id + secret 获取 access_token，验证自建应用配置可用；
- 通过内部群机器人 Webhook 发送 Markdown 消息；
- 上传临时文件并发送 file 消息，供内部群共享原简历。

所有异常都转换为 :class:`WeComError`，且错误文本不包含 Secret、access_token 或
Webhook URL，避免日志、审计和 API 响应泄漏凭据。
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import httpx

_API_BASE = "https://qyapi.weixin.qq.com/cgi-bin"
_TIMEOUT_SECONDS = 10.0
_UPLOAD_TIMEOUT_SECONDS = 30.0


class WeComError(RuntimeError):
    """企业微信调用失败，message 可安全返回给管理员。"""


@dataclass(frozen=True)
class WeComAPIConfig:
    corp_id: str
    agent_id: str
    secret: str


def _safe_error(prefix: str, response: httpx.Response) -> WeComError:
    """只提取企微错误码与错误文案，不拼接请求 URL 或响应请求信息。"""
    try:
        payload = response.json()
    except ValueError:
        return WeComError(f"{prefix}失败：HTTP {response.status_code}")
    errcode = payload.get("errcode")
    errmsg = str(payload.get("errmsg") or "未知错误")[:500]
    return WeComError(f"{prefix}失败：{errcode} {errmsg}")


def test_api_connection(config: WeComAPIConfig) -> tuple[bool, str]:
    """获取一次 access_token 验证凭据，不返回或持久化 token。"""
    try:
        response = httpx.get(
            f"{_API_BASE}/gettoken",
            params={"corpid": config.corp_id, "corpsecret": config.secret},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise WeComError(f"连接企业微信失败：{type(exc).__name__}") from exc
    if response.status_code != 200:
        raise _safe_error("企业微信鉴权", response)
    try:
        payload = response.json()
    except ValueError as exc:
        raise WeComError("企业微信鉴权失败：响应格式错误") from exc
    if payload.get("errcode") != 0 or not payload.get("access_token"):
        errcode = payload.get("errcode")
        errmsg = str(payload.get("errmsg") or "未返回 access_token")[:500]
        raise WeComError(f"企业微信鉴权失败：{errcode} {errmsg}")

    # 获取 token 只能证明 Secret 属于该企业；再读取应用详情，确保 agent_id 也有效。
    try:
        agent_response = httpx.get(
            f"{_API_BASE}/agent/get",
            params={"access_token": payload["access_token"], "agentid": config.agent_id},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise WeComError(f"读取企业微信应用失败：{type(exc).__name__}") from exc
    if agent_response.status_code != 200:
        raise _safe_error("读取企业微信应用", agent_response)
    try:
        agent_payload = agent_response.json()
    except ValueError as exc:
        raise WeComError("读取企业微信应用失败：响应格式错误") from exc
    if agent_payload.get("errcode") != 0:
        errcode = agent_payload.get("errcode")
        errmsg = str(agent_payload.get("errmsg") or "未知错误")[:500]
        raise WeComError(f"读取企业微信应用失败：{errcode} {errmsg}")
    return True, "企业微信应用连接正常"


def _webhook_key(webhook_url: str) -> str:
    """从已校验的 Webhook 中提取 key；返回错误时绝不回显 URL 或 key。"""
    key = parse_qs(urlparse(webhook_url).query).get("key", [""])[0]
    if not key:
        raise WeComError("群机器人配置无效：缺少 Webhook key")
    return key


def _webhook_response(response: httpx.Response, *, action: str) -> dict:
    if response.status_code != 200:
        raise _safe_error(action, response)
    try:
        payload = response.json()
    except ValueError as exc:
        raise WeComError(f"{action}失败：响应格式错误") from exc
    if payload.get("errcode") != 0:
        errcode = payload.get("errcode")
        errmsg = str(payload.get("errmsg") or "未知错误")[:500]
        raise WeComError(f"{action}失败：{errcode} {errmsg}")
    return payload


def send_webhook_markdown(webhook_url: str, content: str) -> tuple[bool, str]:
    """向内部群机器人发送 Markdown；Webhook URL 仅作为请求目标，不写日志。"""
    try:
        response = httpx.post(
            webhook_url,
            json={"msgtype": "markdown", "markdown": {"content": content}},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise WeComError(f"连接群机器人失败：{type(exc).__name__}") from exc
    _webhook_response(response, action="群机器人发送")
    return True, "测试消息已发送，请到目标内部群确认"


def upload_webhook_file(
    webhook_url: str,
    *,
    filename: str,
    data: bytes,
    mime_type: str,
) -> str:
    """上传群机器人临时文件并返回 media_id；普通文件上限由企微控制为 20MB。"""
    try:
        response = httpx.post(
            f"{_API_BASE}/webhook/upload_media",
            params={"key": _webhook_key(webhook_url), "type": "file"},
            files={"media": (filename, data, mime_type or "application/octet-stream")},
            timeout=_UPLOAD_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise WeComError(f"上传简历文件失败：{type(exc).__name__}") from exc
    payload = _webhook_response(response, action="上传简历文件")
    media_id = str(payload.get("media_id") or "")
    if not media_id:
        raise WeComError("上传简历文件失败：未返回 media_id")
    return media_id


def send_webhook_file(webhook_url: str, media_id: str) -> tuple[bool, str]:
    """发送已经上传的企微临时文件。media_id 不记录到明文日志或审计。"""
    try:
        response = httpx.post(
            webhook_url,
            json={"msgtype": "file", "file": {"media_id": media_id}},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise WeComError(f"发送简历文件失败：{type(exc).__name__}") from exc
    _webhook_response(response, action="发送简历文件")
    return True, "简历原文件已发送"
