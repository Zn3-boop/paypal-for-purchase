"""待审批订单映射（`_PENDING_ORDERS`）的持久化 + TTL 版本。

为什么需要它
------------
PayPal 回跳只带 `token` / `PayerID`，业务侧的 `session_id`、`local_order_id`、
`approval_url` 全靠 create_order 时登记的 `token -> 上下文` 映射还原。原来这张表是
纯进程内 dict，两个可观测后果：

1. 进程重启（`--reload` / 崩溃 / 滚动发布）后表被清空 —— 用户取消回跳找不到订单，
   订单永久卡在 `paying`；重复点「确认支付」也拿不回上次的 approval_url。
2. 没有过期清理 —— 长跑进程里每笔支付都往 dict 里塞一条，映射只增不减；
   旧的 approval_url 长期可被重放（配合 TTL 才能「过期即不可用」）。

本模块做的事（仍是单进程、零外部依赖，符合演示项目的诚实边界）
--------------------------------------------------------------

* **写穿 JSONL**：`data/pending_orders/pending_orders.jsonl`，append-only，
  同一 token 以**最后一行为准**，删除写墓碑行（`deleted: true`）；
  记录 schema 固化为 `token / stored_at / stored_at_iso / context` + 墓碑行的
  `deleted` 标记（`stored_at` 是**写入时刻**，不是访问时刻 —— 过期不续期）。
* **读时惰性 TTL**：`PENDING_ORDER_TTL_SECONDS`（默认 1 小时；<=0 关闭过期），
  过期记录视为不存在并顺手清理 —— 与 session / 订单过期的「读路径惰性判定」同构，
  不引入常驻定时器（少一个故障点）。
* **按需物理压缩（事件驱动，无定时器）**：惰性清理只过滤内存视图，**旧行仍留在文件里**；
  长跑 Demo 会让 JSONL 堆满过期行 / 墓碑行。因此每追加
  `PENDING_ORDER_COMPACT_INTERVAL`（默认 200，<=0 关闭）条后触发一次压缩：
  重写一份只含存活记录的干净文件并原子替换（`os.replace`），失败只告警并降级
  （脏文件继续走读时过滤，可用性不受影响）。**绝不在回跳路径同步压缩** ——
  回调要快；压缩挂在 `__setitem__` / `__delitem__` 写路径上（当前为同步实现，
  阈值 200 才触发一次，摊薄后可忽略；要移出写路径改成后台 task 即可，接口不变）。
* **MutableMapping 语义**：`paypal_callback` 里的 `_PENDING_ORDERS` 直接换成本对象，
  `[token] = ctx` / `.get(token, {})` / `.pop(token, None)` 全部保持原样。
* **上下文类型约束**：写入前用 `PendingOrderContext`（pydantic，`extra="allow"`）
  规范化已知字段；校验失败**不阻塞支付主链路**，保留原始 dict 并告警
  （可用性 > 严格性，脏上下文只影响可读性，不影响回跳还原）。

⚠️ **单进程前提（强约束）**：append-only 文件 + 每进程一份内存索引。
**NOT multi-process safe** —— gunicorn 多 worker / 多实例部署下：
（1）并发追加会让 JSONL 行交错、文件碎掉；
（2）各进程内存索引互相看不见对方新增的 token。
生产化替换路径：Redis（`SET token ctx EX ttl`，多实例共享）+ 通过
`PENDING_ORDER_TTL_SECONDS` 对齐支付窗口；接口不变，只替换实现。
注意 Redis 是**主动过期**、本实现是**惰性过期**（只有被访问 / 压缩时才发现过期），
对「支付回调」这个访问模式两者等价。

TTL 与 PayPal 授权有效期对齐：`PENDING_ORDER_TTL_SECONDS` 是**业务侧兜底回收**，
**不能替代 PayPal 自身的授权有效期**；应设置为 ≤ PayPal 授权 token 的官方有效期，
否则会出现「业务侧认为还能用、PayPal 侧直接拒绝授权」的困惑（默认 1 小时，
比订单支付窗口 `ORDER_PAYING_TTL_SECONDS=30min` 宽一倍）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterator, MutableMapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field

from app.paths import data_dir

logger = logging.getLogger(__name__)

# 默认 1 小时：比支付窗口（ORDER_PAYING_TTL_SECONDS=30min）宽一倍，
# 既覆盖「用户点了支付去接电话再回来」，又不至于让旧 approval_url 长期可重放。
DEFAULT_PENDING_TTL_SECONDS = 3600.0
# 压缩阈值（事件驱动，非定时器）：每追加 N 条触发一次物理压缩，剔除过期行 / 墓碑行。
# <=0 关闭压缩（代价：JSONL 只增不减，靠读时过滤兜底）。
DEFAULT_COMPACT_INTERVAL = 200
_FILE_NAME = "pending_orders.jsonl"
# JSONL 记录 schema（固化，回放按此解析；墓碑行只有 token / deleted / stored_at）
_FIELD_TOKEN = "token"
_FIELD_STORED_AT = "stored_at"
_FIELD_CONTEXT = "context"
_FIELD_DELETED = "deleted"


class PendingOrderContext(BaseModel):
    """待支付上下文的类型约束（宽松：未知字段保留，已知字段定型）。

    为什么不做成严格模型：回跳还原只依赖 `session_id` / `local_order_id` / `approval_url`
    这几个键，其余字段（`user_email` / `order_session_id` / 未来扩展）不应被 schema 卡死。
    校验失败也不阻塞支付主链路 —— 见 `__setitem__` 的降级路径。
    """

    model_config = {"extra": "allow"}

    session_id: str | None = Field(default=None)
    order_session_id: str | None = Field(default=None)
    local_order_id: str | None = Field(default=None)
    approval_url: str | None = Field(default=None)
    user_email: str | None = Field(default=None)
    paypal_token: str | None = Field(default=None)


def get_pending_ttl_seconds() -> float:
    """待审批映射的存活时长（秒）。`<=0` 表示关闭过期（长演示 / 排障）。"""
    raw = os.getenv("PENDING_ORDER_TTL_SECONDS", str(DEFAULT_PENDING_TTL_SECONDS))
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_PENDING_TTL_SECONDS


def get_compact_interval() -> int:
    """物理压缩的触发阈值（每追加 N 条）。`<=0` 关闭压缩。"""
    raw = os.getenv("PENDING_ORDER_COMPACT_INTERVAL", str(DEFAULT_COMPACT_INTERVAL))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_INTERVAL


def _short(token: str) -> str:
    """日志脱敏：只露 token 前 8 位（PayPal 令牌属于敏感凭证，不整串进日志）。"""
    return (token or "")[:8]


def _normalize_context(context: dict[str, Any], token: str) -> dict[str, Any]:
    """用 `PendingOrderContext` 规范化已知字段；校验失败保留原值（不阻塞支付主链路）。

    严格性的边界：这里只做「定型 + 保留未知字段」，不做「拒绝写入」——
    脏上下文只影响可读性，不影响回跳还原（回跳还原还另有 find_order_by_paypal_token 兜底）。
    """
    if not isinstance(context, dict):
        logger.warning("pending context must be a dict, got %s (token=%s...)", type(context).__name__, _short(token))
        return {}
    try:
        # exclude_none：未提供的可选字段不进 dict（保持「缺键」语义，而不是 None 值，
        # 否则会改变调用方 `ctx.get(key)` / `key in ctx` 的判断结果）。
        return PendingOrderContext(**context).model_dump(exclude_none=True)
    except Exception as exc:  # pydantic ValidationError / 字段类型不兼容
        logger.warning(
            "pending context validation failed (token=%s...): %s; keep raw dict",
            _short(token),
            exc,
        )
        return dict(context)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class PendingOrderStore(MutableMapping[str, dict[str, Any]]):
    """`token -> 支付上下文` 的持久化映射（进程内缓存 + JSONL 落盘 + TTL）。

    线程安全：内部用 RLock 串行化「读缓存 / 追加落盘」，与
    `order_lifecycle._disk_lock` 同一套「单进程演示级」并发模型。
    """

    def __init__(
        self,
        *,
        ttl_seconds: float | None = None,
        path: Path | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ttl_override = ttl_seconds
        self._path_override = path
        self._clock = clock or time.time
        self._cache: dict[str, dict[str, Any]] = {}
        self._stored_at: dict[str, float] = {}
        self._lock = threading.RLock()
        self._loaded = False
        self._appends_since_compact = 0

    # ------------------------------------------------------------------
    # 路径 / TTL / 落盘
    # ------------------------------------------------------------------

    def _path(self) -> Path:
        if self._path_override is not None:
            return self._path_override
        return data_dir("PENDING_ORDER_STORE_DIR", "pending_orders") / _FILE_NAME

    def _ttl(self) -> float:
        return (
            self._ttl_override
            if self._ttl_override is not None
            else get_pending_ttl_seconds()
        )

    def _is_expired(self, token: str, now: float) -> bool:
        ttl = self._ttl()
        if ttl <= 0:
            return False
        stored_at = self._stored_at.get(token)
        if stored_at is None:
            return False
        return (now - stored_at) > ttl

    def _append(self, record: dict[str, Any]) -> None:
        """追加一行 JSONL。落盘失败只告警：支付主链路不能被临时存储拖死。

        写前先在内存里序列化并 `json.loads` 自检 —— 不把半截 / 不可解析的行写进文件
        （机器掉电 / 进程中途被杀仍可能留下坏行，由 `_load` 逐行跳过兜底）。
        """
        try:
            line = json.dumps(record, ensure_ascii=False, default=str)
            json.loads(line)  # 自检：写出去的必须是合法 JSON
        except (TypeError, ValueError) as exc:
            logger.warning("pending order record not serializable, skip persist: %s", exc)
            return
        try:
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as exc:  # pragma: no cover - 磁盘异常
            logger.warning("pending order persist failed: %s", exc)
            return
        self._appends_since_compact += 1
        self._maybe_compact()

    # ------------------------------------------------------------------
    # 物理压缩（事件驱动，无定时器）
    # ------------------------------------------------------------------

    def _maybe_compact(self) -> None:
        """追加计数达到阈值就重写一份干净文件（惰性清理 ≠ 文件瘦身）。

        必须在持锁的写路径里调用（RLock 同线程可重入）。压缩失败只告警并降级：
        脏文件继续靠读时过滤兜底，属于「降级可用」而非故障。**绝不放在回跳路径** ——
        回调要快；压缩只挂在 `__setitem__` / `__delitem__` 这类写路径上。

        诚实边界：当前是**写入路径内的同步压缩**（Demo 量级：重写几百行 < 1ms，
        且阈值 200 才触发一次，摊薄后可忽略）。要彻底移出写路径，改成
        `asyncio.create_task(self._rewrite_clean())` 即可 —— 接口与语义都不变。
        """
        interval = get_compact_interval()
        if interval <= 0 or self._appends_since_compact < interval:
            return
        self._appends_since_compact = 0
        self._rewrite_clean()

    def _rewrite_clean(self) -> int:
        """把文件重写为只含存活记录的干净版本（原子替换），返回写出条数。"""
        path = self._path()
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            now = self._clock()
            with tmp.open("w", encoding="utf-8") as f:
                for token, context in self._cache.items():
                    if self._is_expired(token, now):
                        continue
                    f.write(
                        json.dumps(
                            {
                                _FIELD_TOKEN: token,
                                _FIELD_STORED_AT: self._stored_at.get(token, 0.0),
                                "stored_at_iso": _utc_now_iso(),
                                _FIELD_CONTEXT: dict(context),
                            },
                            ensure_ascii=False,
                            default=str,
                        )
                        + "\n"
                    )
            os.replace(tmp, path)  # 原子替换：读侧要么看到旧文件、要么看到新文件
        except OSError as exc:
            logger.warning("pending order compact failed (degraded to lazy filtering): %s", exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return 0
        logger.info("pending order store compacted: %d live records -> %s", len(self._cache), path.name)
        return len(self._cache)

    def _load(self) -> None:
        """从 JSONL 回放映射（重启后第一次访问时惰性执行）。"""
        path = self._path()
        if not path.exists():
            self._loaded = True
            return
        cache: dict[str, dict[str, Any]] = {}
        stored_at: dict[str, float] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                for lineno, raw_line in enumerate(f, start=1):
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError as exc:
                        # 坏行（掉电 / 进程中途被杀留下的半截 JSON）：跳过 + 告警，
                        # 绝不让整个存储在启动时挂掉（可用性优先，坏行等价于「没写过」）。
                        logger.warning("pending order store: skip corrupt line %d (%s)", lineno, exc)
                        continue
                    if not isinstance(record, dict):
                        logger.warning("pending order store: skip non-object line %d", lineno)
                        continue
                    token = str(record.get(_FIELD_TOKEN) or "")
                    if not token:
                        logger.warning("pending order store: skip line %d without token", lineno)
                        continue
                    if record.get(_FIELD_DELETED):
                        # 墓碑：以最后一行为准，删除已存在的映射（不复活）
                        if token in cache:
                            logger.debug("pending order store: tombstone for token=%s...", _short(token))
                        cache.pop(token, None)
                        stored_at.pop(token, None)
                        continue
                    context = record.get(_FIELD_CONTEXT)
                    if not isinstance(context, dict):
                        logger.warning("pending order store: skip line %d with invalid context", lineno)
                        continue
                    cache[token] = context
                    try:
                        stored_at[token] = float(record.get("stored_at") or 0.0)
                    except (TypeError, ValueError):
                        stored_at[token] = 0.0
        except OSError as exc:  # pragma: no cover - 读失败按空表处理
            logger.warning("pending order load failed: %s", exc)
            cache, stored_at = {}, {}

        self._cache = cache
        self._stored_at = stored_at
        self._loaded = True

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self._load()

    def _prune(self, now: float) -> int:
        expired = [t for t in self._cache if self._is_expired(t, now)]
        for token in expired:
            self._cache.pop(token, None)
            self._stored_at.pop(token, None)
        return len(expired)

    # ------------------------------------------------------------------
    # MutableMapping 接口
    # ------------------------------------------------------------------

    def __getitem__(self, token: str) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            if token not in self._cache:
                raise KeyError(token)
            if self._is_expired(token, self._clock()):
                # 读路径惰性过期：过期即视为不存在（不续期，避免 replay 无限续命）。
                # 命中过期 token 是「回跳太晚」的可观测信号，留一条告警便于对账。
                logger.warning(
                    "pending order expired on read (approval window elapsed): token=%s...",
                    _short(token),
                )
                self._cache.pop(token, None)
                self._stored_at.pop(token, None)
                raise KeyError(token)
            return dict(self._cache[token])

    def __setitem__(self, token: str, context: dict[str, Any]) -> None:
        with self._lock:
            self._ensure_loaded()
            now = self._clock()
            normalized = _normalize_context(context, token)
            self._cache[token] = normalized
            self._stored_at[token] = now
            self._append(
                {
                    _FIELD_TOKEN: token,
                    _FIELD_STORED_AT: now,
                    "stored_at_iso": _utc_now_iso(),
                    _FIELD_CONTEXT: dict(normalized),
                }
            )
            self._prune(now)

    def __delitem__(self, token: str) -> None:
        with self._lock:
            self._ensure_loaded()
            if token not in self._cache:
                raise KeyError(token)
            # 墓碑先行：先把 deleted 行落到磁盘（append-only 原则），再收内存视图。
            # 这样任何时刻崩溃，重启回放都会看到墓碑，已删映射不会被「复活」。
            self._append(
                {_FIELD_TOKEN: token, _FIELD_DELETED: True, _FIELD_STORED_AT: self._clock()}
            )
            self._cache.pop(token, None)
            self._stored_at.pop(token, None)
            logger.info("pending order tombstone written: token=%s...", _short(token))

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            self._ensure_loaded()
            self._prune(self._clock())
            return iter(list(self._cache))

    def __len__(self) -> int:
        with self._lock:
            self._ensure_loaded()
            self._prune(self._clock())
            return len(self._cache)

    def __contains__(self, token: object) -> bool:  # type: ignore[override]
        if not isinstance(token, str):
            return False
        try:
            self[token]
        except KeyError:
            return False
        return True

    # ------------------------------------------------------------------
    # 运维 / 测试辅助
    # ------------------------------------------------------------------

    def prune_expired(self) -> int:
        """主动清理过期映射（启动时调用一次，返回清理条数）。"""
        with self._lock:
            self._ensure_loaded()
            return self._prune(self._clock())

    def compact_now(self) -> int:
        """运维 / 测试入口：立即物理压缩（重写只含存活记录的干净文件），返回写出条数。

        与惰性清理的分工：`prune_expired()` 只收内存视图；本方法才真正回收磁盘空间。
        压缩后内存索引不变（内存本来就是权威视图），无需 reload。
        """
        with self._lock:
            self._ensure_loaded()
            self._prune(self._clock())
            return self._rewrite_clean()

    def reload(self) -> int:
        """强制从磁盘重新回放（启动/测试模拟重启用），返回有效映射条数。"""
        with self._lock:
            self._cache, self._stored_at = {}, {}
            self._loaded = False
            self._load()
            self._prune(self._clock())
            return len(self._cache)

    def clear(self) -> None:
        """清空内存与落盘（测试隔离 / 演示重置）。"""
        with self._lock:
            self._cache.clear()
            self._stored_at.clear()
            self._loaded = True
            try:
                self._path().unlink(missing_ok=True)
            except OSError:  # pragma: no cover
                pass


_store: PendingOrderStore | None = None
_store_lock = threading.Lock()


def get_pending_store() -> PendingOrderStore:
    """进程级单例（与 session / order / audit store 同模式）。"""
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = PendingOrderStore()
    return _store

