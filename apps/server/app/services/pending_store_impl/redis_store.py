"""待支付上下文存储的**生产实现**（Redis 后端），与 JSONL 演示实现接口契约完全一致。

为什么要有两个实现
------------------
`app.services.paypal_pending_store.PendingOrderStore`（append-only JSONL + 惰性 TTL）是
**演示实现**：零外部依赖、可 grep、可回放，但有两个结构性边界：
（1）**NOT multi-process safe** —— append-only 文件 + 每进程一份内存索引，多 worker 会行交错；
（2）惰性过期 —— 只有被访问 / 压缩时才发现过期，磁盘靠物理压缩回收。

本模块是**生产实现**：同一份 `MutableMapping[str, dict]` 契约，底层换成 Redis：

| 维度 | JSONL（演示） | Redis（生产） |
|---|---|---|
| 多实例 | 不支持（单进程强约束） | 支持（共享 key 空间） |
| 过期方式 | 惰性（读时判定） | 主动（服务端 `EX`） |
| 墓碑行 | 需要（append-only 不能真删） | 不需要（`DEL` 即真删） |
| 物理压缩 | 需要（重写干净文件） | 不需要（服务端自动回收） |
| 重启恢复 | `reload()` 回放 | 无需（数据在 Redis） |

**接口契约（两个实现都必须满足）**：
`[token] = ctx` / `[token]` / `.get(token, default)` / `.pop(token, default)` /
`token in store` / `len(store)` / `iter(store)` —— 业务调用点零改动即可切换。
上下文都经过同一个 `PendingOrderContext` 宽松定型（`extra="allow"`，校验失败保留原 dict），
保证「写入什么、读回什么」在两个后端上一致。

用法（不部署也能跑测试：测试用 in-process fake Redis 客户端）::

    from app.services.pending_store_impl.redis_store import RedisPendingStore
    import redis
    store = RedisPendingStore(client=redis.Redis.from_url("redis://localhost:6379/0"),
                              ttl_seconds=3600)
    store[token] = {"session_id": ..., "approval_url": ...}   # 与 JSONL 版用法完全相同
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterator, MutableMapping
from typing import Any, Callable

from app.services.paypal_pending_store import (
    DEFAULT_PENDING_TTL_SECONDS,
    PendingOrderContext,
)

logger = logging.getLogger(__name__)

_KEY_PREFIX_DEFAULT = "pending:order:"
_FIELD_CONTEXT = "context"
_FIELD_STORED_AT = "stored_at"


def _normalize_context(context: dict[str, Any], token: str) -> dict[str, Any]:
    """与 JSONL 实现共用同一套上下文定型规则（契约一致性的关键点之一）。"""
    if not isinstance(context, dict):
        logger.warning(
            "pending context must be a dict, got %s (token=%s...)",
            type(context).__name__, token[:8],
        )
        return {}
    try:
        # exclude_none：未提供的可选字段不进 dict（保持「缺键」语义，而不是 None 值）
        return PendingOrderContext(**context).model_dump(exclude_none=True)
    except Exception as exc:  # pydantic ValidationError / 字段类型不兼容
        logger.warning(
            "pending context validation failed (token=%s...): %s; keep raw dict",
            token[:8], exc,
        )
        return dict(context)


class RedisPendingStore(MutableMapping[str, dict[str, Any]]):
    """`token -> 支付上下文` 的 Redis 映射（生产实现，接口与 JSONL 版完全一致）。

    线程安全：Redis 单命令本身原子；这里再用 `RLock` 串行化「读-判定-删」的复合操作，
    与 JSONL 版同一套并发模型。TTL 直接交给 Redis（`SET ... EX`）—— **主动过期**，
    因此不需要墓碑行 / 物理压缩 / `reload()`。
    """

    def __init__(
        self,
        *,
        client: Any | None = None,
        key_prefix: str | None = None,
        ttl_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._client = client
        self._key_prefix = key_prefix or os.getenv(
            "PENDING_ORDER_REDIS_PREFIX", _KEY_PREFIX_DEFAULT
        )
        self._ttl_override = ttl_seconds
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 依赖装配
    # ------------------------------------------------------------------

    def _redis(self) -> Any:
        """惰性建连：只在第一次真正读写时 import redis（未安装时给出可操作报错）。"""
        if self._client is None:
            try:
                import redis  # type: ignore
            except ImportError as exc:  # pragma: no cover - 未安装依赖
                raise RuntimeError(
                    "RedisPendingStore 需要 redis 依赖（pip install redis）；"
                    "演示环境请继续使用 paypal_pending_store.PendingOrderStore（JSONL）"
                ) from exc
            url = os.getenv("PENDING_ORDER_REDIS_URL", "redis://localhost:6379/0")
            self._client = redis.Redis.from_url(url, decode_responses=True)
        return self._client

    def _key(self, token: str) -> str:
        return f"{self._key_prefix}{token}"

    def _ttl(self) -> float:
        if self._ttl_override is not None:
            return self._ttl_override
        raw = os.getenv("PENDING_ORDER_TTL_SECONDS", str(DEFAULT_PENDING_TTL_SECONDS))
        try:
            return float(raw)
        except (TypeError, ValueError):
            return DEFAULT_PENDING_TTL_SECONDS


    # ------------------------------------------------------------------
    # MutableMapping 接口（契约与 JSONL 版逐条对齐）
    # ------------------------------------------------------------------

    def __setitem__(self, token: str, context: dict[str, Any]) -> None:
        with self._lock:
            normalized = _normalize_context(context, token)
            payload = json.dumps(
                {_FIELD_CONTEXT: normalized, _FIELD_STORED_AT: self._clock()},
                ensure_ascii=False,
                default=str,
            )
            key = self._key(token)
            ttl = self._ttl()
            client = self._redis()
            if ttl > 0:
                # TTL 交给 Redis：主动过期，业务侧不再做惰性判定（与 JSONL 版最大的语义差异）
                client.setex(key, int(ttl), payload)
            else:
                client.set(key, payload)  # ttl <= 0 = 不过期（长演示 / 排障）

    def __getitem__(self, token: str) -> dict[str, Any]:
        with self._lock:
            raw = self._redis().get(self._key(token))
            if raw is None:
                raise KeyError(token)
            try:
                record = json.loads(raw)
            except (TypeError, ValueError) as exc:
                # Redis 里出现坏 payload（人为写入 / 版本不兼容）：等价于「没有这条」，不 crash
                logger.warning("pending order redis payload corrupt (token=%s...): %s", token[:8], exc)
                raise KeyError(token) from exc
            context = record.get(_FIELD_CONTEXT)
            return dict(context) if isinstance(context, dict) else {}

    def __delitem__(self, token: str) -> None:
        with self._lock:
            client = self._redis()
            key = self._key(token)
            if not client.exists(key):
                raise KeyError(token)
            client.delete(key)  # 真删：Redis 不需要墓碑行

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            prefix_len = len(self._key_prefix)
            for key in self._redis().scan_iter(match=f"{self._key_prefix}*"):
                yield key[prefix_len:]

    def __len__(self) -> int:
        return sum(1 for _ in iter(self))

    def __contains__(self, token: object) -> bool:  # type: ignore[override]
        if not isinstance(token, str):
            return False
        with self._lock:
            return bool(self._redis().exists(self._key(token)))

    # ------------------------------------------------------------------
    # 运维 / 测试辅助（与 JSONL 版同名同签名，调用点无需分支）
    # ------------------------------------------------------------------

    def prune_expired(self) -> int:
        """兼容 JSONL 版的运维入口。

        Redis 侧过期由服务端主动回收，这里无需清理；返回 -1 表示「不适用」，
        调用方（`main.py` 启动逻辑）不需要为 Redis 后端写特殊分支。
        """
        return -1

    def reload(self) -> int:
        """兼容 JSONL 版的运维入口：Redis 数据常驻，无需回放；返回当前存活条数。"""
        return len(self)

    def compact_now(self) -> int:
        """兼容 JSONL 版的运维入口：Redis 无需物理压缩（服务端自动回收）；返回 -1。"""
        return -1

