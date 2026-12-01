"""Redis 后端（生产实现）与 JSONL 后端（演示实现）的**接口契约一致性**测试。

核心论点：`MutableMapping[str, dict]` 契约一旦稳定，换后端不需要改业务代码。
做法：**同一组契约测试**用 `@pytest.mark.parametrize` 分别跑两个后端
（Redis 用 in-process `_FakeRedis` 替身，不依赖真实 Redis、不联网）。
"""
from __future__ import annotations

import fnmatch
import sys

import pytest

from app.services.paypal_pending_store import PendingOrderStore
from app.services.pending_store_impl.redis_store import RedisPendingStore

BACKENDS = ["jsonl", "redis"]


class _FakeRedis:
    """in-process Redis 替身：只实现本存储用到的命令。

    关键语义：**主动过期** —— `setex` 记录到期时刻，任何命令（含 `exists` / `scan_iter`）
    都会在读到过期 key 时立刻删除它，模拟 Redis 服务端回收，与 JSONL 的惰性过期形成对照。
    """

    def __init__(self, clock) -> None:
        self._clock = clock
        self._data: dict[str, tuple[str, float | None]] = {}

    def set(self, key: str, value: str) -> None:
        self._data[key] = (value, None)

    def setex(self, key: str, seconds: int, value: str) -> None:
        self._data[key] = (value, self._clock() + seconds)

    def get(self, key: str):
        item = self._data.get(key)
        if item is None:
            return None
        value, expires_at = item
        if expires_at is not None and self._clock() > expires_at:
            del self._data[key]  # 服务端主动过期
            return None
        return value

    def exists(self, key: str) -> int:
        return 1 if self.get(key) is not None else 0

    def delete(self, key: str) -> None:
        self._data.pop(key, None)

    def scan_iter(self, match: str | None = None):
        pattern = match or "*"
        for key in list(self._data):
            if fnmatch.fnmatch(key, pattern) and self.get(key) is not None:
                yield key


def _build(backend: str, tmp_path, clock):
    if backend == "jsonl":
        return PendingOrderStore(path=tmp_path / "p.jsonl", clock=clock)
    return RedisPendingStore(client=_FakeRedis(clock), clock=clock)


@pytest.mark.parametrize("backend", BACKENDS)
def test_contract_set_get_pop_contains(backend, tmp_path):
    """`[t]=ctx` / `[t]` / `.get` / `.pop` / `in` 在两个后端上行为完全一致。"""
    store = _build(backend, tmp_path, lambda: 1000.0)
    ctx = {"session_id": "s1", "approval_url": "https://paypal/approve"}

    store["T1"] = ctx
    assert "T1" in store
    assert store["T1"] == ctx
    assert store.get("missing", {}) == {}
    assert store.pop("T1", None) == ctx
    assert "T1" not in store
    assert store.pop("T1", None) is None


@pytest.mark.parametrize("backend", BACKENDS)
def test_contract_ttl_expiry_blocks_replay(backend, tmp_path):
    """TTL 过期即不可读（JSONL=惰性判定；Redis=服务端主动过期），且不续期。"""
    now = {"t": 1000.0}
    store = _build(backend, tmp_path, lambda: now["t"])

    store["T"] = {"session_id": "s1"}
    assert "T" in store  # TTL 内可见

    now["t"] += 7200  # 前进 2 小时（默认 TTL 1 小时）
    assert "T" not in store
    assert store.get("T", {}) == {}
    assert store.pop("T", None) is None


@pytest.mark.parametrize("backend", BACKENDS)
def test_contract_len_iter_and_ops_entrypoints(backend, tmp_path):
    """`len` / `iter` 一致；运维入口（reload/prune/compact）同名同签名，调用点无需分支。"""
    store = _build(backend, tmp_path, lambda: 10.0)
    store["A"] = {"session_id": "s1"}
    store["B"] = {"session_id": "s2"}

    assert set(iter(store)) == {"A", "B"}
    assert len(store) == 2
    assert store.reload() == 2           # JSONL=回放条数；Redis=存活条数
    assert store.prune_expired() in (0, -1)
    assert store.compact_now() in (2, -1)  # JSONL=压缩后存活条数；Redis=-1（不适用）


@pytest.mark.parametrize("backend", BACKENDS)
def test_contract_context_normalization_parity(backend, tmp_path):
    """两个后端共用同一套上下文定型规则：未知字段保留；已知字段类型不合法时保留原 dict。"""
    store = _build(backend, tmp_path, lambda: 10.0)

    store["GOOD"] = {"session_id": "s1", "user_email": "a@b.com", "future_field": "v"}
    assert store["GOOD"] == {"session_id": "s1", "user_email": "a@b.com", "future_field": "v"}

    store["BAD"] = {"session_id": 123, "future_field": "v"}  # session_id 类型不合法
    assert store["BAD"]["session_id"] == 123, "校验失败应保留原值（可用性 > 严格性）"
    assert store["BAD"]["future_field"] == "v"


def test_fake_redis_expiry_is_server_side():
    """Redis 替身验证：过期是服务端主动回收（不存在惰性残留），scan 也扫不到。"""
    now = {"t": 0.0}
    redis = _FakeRedis(lambda: now["t"])
    redis.setex("pending:order:T", 10, '{"context": {}, "stored_at": 0}')

    now["t"] = 11
    assert redis.get("pending:order:T") is None
    assert list(redis.scan_iter(match="pending:order:*")) == []


def test_redis_backend_without_client_gives_actionable_error(monkeypatch):
    """未装 redis 依赖且未注入客户端 → 报「可操作」错误，而不是裸 ImportError。"""
    monkeypatch.setitem(sys.modules, "redis", None)  # 强制 `import redis` 失败
    store = RedisPendingStore(ttl_seconds=10)

    with pytest.raises(RuntimeError, match="pip install redis"):
        store["X"] = {"session_id": "s1"}


def test_redis_backend_multi_instance_contract(tmp_path):
    """多实例场景：两个 RedisPendingStore 共享同一 client → 互相可见（JSONL 做不到）。"""
    now = {"t": 10.0}
    shared = _FakeRedis(lambda: now["t"])
    worker_a = RedisPendingStore(client=shared, clock=lambda: now["t"])
    worker_b = RedisPendingStore(client=shared, clock=lambda: now["t"])

    worker_a["TOKEN-A"] = {"session_id": "s1"}
    assert worker_b["TOKEN-A"]["session_id"] == "s1", "多 worker 共享 Redis key 空间"
    assert len(worker_b) == 1

