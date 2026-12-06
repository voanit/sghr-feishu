"""内存 Redis 验证短期结果缓存、版本失效与并发冷读取。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import pytest
from redis.exceptions import ConnectionError, LockError

from app.services.feishu_read_snapshot import read_snapshot


class MemoryRedis:
    def __init__(self):
        self.values, self.expiries, self.locks = {}, {}, {}
        self.guard = Lock()
        self.clock = 100.0
        self.writes = []
        self.contention = False

    def get(self, key):
        if self.expiries.get(key, float("inf")) <= self.clock:
            self.values.pop(key, None)
        return self.values.get(key)

    def set(self, key, value, **kwargs):
        self.values[key] = value
        if "ex" in kwargs:
            self.expiries[key] = self.clock + kwargs["ex"]
        self.writes.append((key, value, kwargs))
        return True

    def delete(self, key):
        self.values.pop(key, None)

    def lock(self, key, **kwargs):
        with self.guard:
            mutex = self.locks.setdefault(key, Lock())
        owner = self

        class RedisLock:
            def __enter__(self):
                if owner.contention or not mutex.acquire(timeout=kwargs["blocking_timeout"]):
                    raise LockError("another request owns the lock")
                return self

            def __exit__(self, *_args):
                mutex.release()

        return RedisLock()


@pytest.fixture
def runtime():
    return SimpleNamespace(prefix="test:feishu", redis=MemoryRedis())


def test_snapshot_uses_30_second_ttl_and_does_not_extend_on_hit(runtime):
    calls = []

    def load():
        calls.append(True)
        return {"items": [len(calls)]}

    assert read_snapshot(runtime, "ou_hr", "resumes", {"page": 1}, load) == {"items": [1]}
    runtime.redis.clock = 129.9
    assert read_snapshot(runtime, "ou_hr", "resumes", {"page": 1}, load) == {"items": [1]}
    assert len(runtime.redis.writes) == 1
    assert runtime.redis.writes[0][2] == {"ex": 30}
    runtime.redis.clock = 130.0
    assert read_snapshot(runtime, "ou_hr", "resumes", {"page": 1}, load) == {"items": [2]}


@pytest.mark.parametrize("change", ["user", "resource", "args", "runtime", "generation"])
def test_snapshot_is_user_resource_args_runtime_and_generation_scoped(runtime, change):
    assert read_snapshot(runtime, "ou_hr", "resumes", {"page": 1}, lambda: {"value": "first"}) == {"value": "first"}
    user, resource, args = "ou_hr", "resumes", {"page": 1}
    if change == "user":
        user = "ou_other"
    elif change == "resource":
        resource = "hr-context"
    elif change == "args":
        args = {"page": 2}
    elif change == "runtime":
        runtime = SimpleNamespace(prefix="other:feishu", redis=runtime.redis)
    else:
        runtime.redis.set(f"{runtime.prefix}:web-read-generation", "new-version")
    assert read_snapshot(runtime, user, resource, args, lambda: {"value": "fresh"}) == {"value": "fresh"}


def test_equivalent_argument_key_order_has_same_snapshot(runtime):
    read_snapshot(runtime, "ou_hr", "resumes", {"page": 1, "scope": "mine"}, lambda: {"items": []})

    def unexpected():
        raise AssertionError("equivalent arguments should reuse snapshot")

    assert read_snapshot(runtime, "ou_hr", "resumes", {"scope": "mine", "page": 1}, unexpected) == {"items": []}


def test_fresh_always_loads_and_replaces_snapshot(runtime):
    read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 1})
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 2}, fresh=True) == {"value": 2}
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: pytest.fail("cached")) == {"value": 2}


def test_refresh_failure_propagates_without_extending_old_snapshot(runtime):
    read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 1})
    expires = dict(runtime.redis.expiries)
    runtime.redis.clock = 110

    def failure():
        raise ValueError("upstream failure")

    with pytest.raises(ValueError, match="upstream"):
        read_snapshot(runtime, "ou_hr", "resumes", {}, failure, fresh=True)
    assert runtime.redis.expiries == expires and len(runtime.redis.writes) == 1
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: pytest.fail("cached")) == {"value": 1}


def test_none_is_not_cached_and_removes_previous_snapshot_when_fresh(runtime):
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: None) is None
    assert not runtime.redis.writes
    read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 1})
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: None, fresh=True) is None
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 2}) == {"value": 2}


@pytest.mark.parametrize("bad", ["broken-json", "null", "[]"])
def test_corrupt_or_null_snapshot_is_a_cache_miss(runtime, bad):
    read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 1})
    key = runtime.redis.writes[0][0]
    runtime.redis.values[key] = bad
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 2}) == {"value": 2}


@pytest.mark.parametrize("method", ["get", "set", "lock"])
def test_redis_error_propagates_without_returning_old_snapshot(runtime, monkeypatch, method):
    read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 1})

    def fail(*args, **kwargs):
        raise ConnectionError("Redis unavailable")

    monkeypatch.setattr(runtime.redis, method, fail)
    with pytest.raises(ConnectionError):
        read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 2}, fresh=True)


def test_lock_contention_loads_without_caching(runtime):
    runtime.redis.contention = True
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": 1}) == {"value": 1}
    assert not runtime.redis.writes


def test_loader_lock_error_is_not_retried(runtime):
    calls = []

    def failure():
        calls.append(True)
        raise LockError("upstream lock failed")

    with pytest.raises(LockError, match="upstream"):
        read_snapshot(runtime, "ou_hr", "resumes", {}, failure)
    assert len(calls) == 1 and not runtime.redis.writes


def test_concurrent_cold_reads_load_once(runtime):
    ready, started, release = Barrier(5), Event(), Event()
    calls = []

    def load():
        calls.append(True)
        started.set()
        assert release.wait(2)
        return {"items": []}

    def request():
        ready.wait(timeout=2)
        return read_snapshot(runtime, "ou_hr", "resumes", {}, load)

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(request) for _ in range(4)]
        ready.wait(timeout=2)
        assert started.wait(2)
        release.set()
        assert [future.result(timeout=2) for future in futures] == [{"items": []}] * 4
    assert len(calls) == len(runtime.redis.writes) == 1


def test_generation_changed_during_load_never_populates_new_generation(runtime):
    def load_old():
        runtime.redis.set(f"{runtime.prefix}:web-read-generation", "new-version")
        return {"value": "old"}

    read_snapshot(runtime, "ou_hr", "resumes", {}, load_old)
    assert read_snapshot(runtime, "ou_hr", "resumes", {}, lambda: {"value": "new"}) == {"value": "new"}
    keys = [key for key, _, options in runtime.redis.writes if options.get("ex") == 30]
    assert len(set(keys)) == 2


def test_cache_key_is_hashed_and_empty_dictionary_is_valid(runtime):
    assert read_snapshot(runtime, "ou_hr", "resumes", {"q": "候选人姓名"}, lambda: {}) == {}
    key, encoded, _ = runtime.redis.writes[0]
    assert "ou_hr" not in key and "候选人" not in key and json.loads(encoded) == {}
    assert read_snapshot(runtime, "ou_hr", "resumes", {"q": "候选人姓名"}, lambda: pytest.fail("cached")) == {}
