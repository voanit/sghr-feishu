"""个人 MCP 令牌的生成与不可逆摘要。"""
from __future__ import annotations

import hashlib
import secrets

TOKEN_PREFIX = "sghr_mcp_"


def generate_mcp_token() -> str:
    return f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def hash_mcp_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
