"""企业微信 API 与群机器人集成。"""

from app.integrations.wecom.client import (
    WeComAPIConfig,
    WeComError,
    send_webhook_file,
    send_webhook_markdown,
    test_api_connection,
    upload_webhook_file,
)

__all__ = [
    "WeComAPIConfig",
    "WeComError",
    "send_webhook_file",
    "send_webhook_markdown",
    "test_api_connection",
    "upload_webhook_file",
]
