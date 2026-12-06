"""已验证招聘成员的只读业务结果缓存，写入换代后旧快照立即失效。"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable

from redis.exceptions import LockError

_SNAPSHOT_SECONDS = 30


def read_snapshot(runtime, open_id: str, resource: str, args: dict, loader: Callable,
                  fresh: bool = False) -> dict | None:
    """路由先实时核验成员，再传入不含凭据的查询参数及结果加载函数。"""
    generation = runtime.redis.get(f"{runtime.prefix}:web-read-generation") or "0"
    if isinstance(generation, bytes):
        generation = generation.decode()
    identity = json.dumps([open_id, resource, args, generation], ensure_ascii=False,
                          sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(identity.encode()).hexdigest()
    key = f"{runtime.prefix}:web-read-snapshot:{digest}"

    def cached() -> dict | None:
        value = runtime.redis.get(key)
        if value is None:
            return None
        try:
            payload = json.loads(value)
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    if not fresh:
        payload = cached()
        if payload is not None:
            return payload
    lock = runtime.redis.lock(f"{key}:lock", timeout=60, blocking_timeout=2)
    try:
        lock.__enter__()
    except LockError:
        # 锁等待有上限，竞争超时可自行读取，但只有持锁请求保存快照。
        return loader()
    try:
        if not fresh:
            payload = cached()
            if payload is not None:
                return payload
        payload = loader()
        if payload is None:
            runtime.redis.delete(key)
            return None
        if not isinstance(payload, dict):
            raise TypeError("招聘只读快照结果必须是字典或 None")
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if not runtime.redis.set(key, encoded, ex=_SNAPSHOT_SECONDS):
            raise RuntimeError("招聘只读快照保存失败")
        return payload
    finally:
        lock.__exit__(None, None, None)
