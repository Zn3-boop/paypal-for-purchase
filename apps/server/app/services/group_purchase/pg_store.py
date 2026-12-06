"""PostgreSQL 存储后端 —— 订单档案与审计日志的结构化落盘（双写模式）。

设计目标（简历可讲、生产可用、演进不破坏现有契约）：
  - **双写**：JSONL 仍保留为审计底稿（追加写、人可读、现有 337 个测试的契约），
    PG 作为可查询的结构化副本。两边同时写，PG 挂了不影响 JSONL 主链路。
  - **配置开关**：`DATABASE_URL` 设置了才启用 PG；未设置（CI/离线测试）时
    所有函数都是 no-op / 返回空 —— 纯 JSONL 模式，行为与改造前完全一致。
  - **读优先 PG**：PG 可用时从 PG 读（支持按 session/event 过滤的 SQL 查询），
    否则回落 JSONL 全量扫盘。
  - **建表幂等**：`CREATE TABLE IF NOT EXISTS`，启动时调用一次即可。

表结构：
  orders        —— 每个 order_id 一行（upsert，最后写入为准），items/transitions 存 JSONB
  audit_events  —— 追加写（id 自增），data/constraint_snapshot/plan_snapshot 存 JSONB
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Iterable

# PG 双写是旁路增强：psycopg 缺失时整模块退化为纯 JSONL（与 audit_log 的旁路
# 约定一致——PG 绝不能反过来卡 JSONL 主链路，也不能让 test collection 因缺驱动
# 而炸成 pytest exit code 2）。psycopg 正常安装时下列名称照常可用。
try:
    from psycopg import connect
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
    _PSYCOPG_AVAILABLE = True
except Exception:  # pragma: no cover - psycopg 未安装时纯 JSONL 模式，不阻断主链路
    connect = None  # type: ignore[assignment, misc]
    dict_row = None  # type: ignore[assignment, misc]
    Jsonb = None  # type: ignore[assignment, misc]
    _PSYCOPG_AVAILABLE = False

logger = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS orders (
    order_id        TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    user_id         TEXT NOT NULL DEFAULT '',
    total           NUMERIC(12, 2) NOT NULL DEFAULT 0,
    currency        TEXT NOT NULL DEFAULT 'USD',
    plan_id         TEXT,
    paypal_token    TEXT,
    items           JSONB NOT NULL DEFAULT '[]',
    status          TEXT NOT NULL DEFAULT 'draft',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    cancelled_reason TEXT,
    transitions     JSONB NOT NULL DEFAULT '[]',
    expires_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_session ON orders (session_id);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status);

CREATE TABLE IF NOT EXISTS audit_events (
    id                  BIGSERIAL PRIMARY KEY,
    timestamp           TEXT NOT NULL,
    round_num           INTEGER,
    event               TEXT NOT NULL,
    session_id          TEXT NOT NULL,
    user_id             TEXT NOT NULL DEFAULT '',
    actor               TEXT NOT NULL DEFAULT '',
    data                JSONB NOT NULL DEFAULT '{}',
    constraint_snapshot JSONB,
    plan_snapshot       JSONB
);
CREATE INDEX IF NOT EXISTS idx_audit_session ON audit_events (session_id);
CREATE INDEX IF NOT EXISTS idx_audit_event ON audit_events (event);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events (timestamp);

-- 幂等下沉为数据库唯一索引（生产级，2026-12-06）：
--   (session_id, event, order_id, from_status, to_status)
-- order_status_changed 按「同订单 + 同 from→to」结构上去重（不再只靠应用层
-- has_event 查询）；from_status/to_status 取自 data JSONB，refund_* 事件这两键为
-- NULL，PG 唯一索引默认 NULLS DISTINCT —— 同一订单多次部分退款的 refund_initiated
-- 不会互相冲突，只有「同订单同 from→to 的重复状态事件」会被数据库层挡住。
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_idempotency
    ON audit_events (
        session_id,
        event,
        (data->>'order_id'),
        (data->>'from_status'),
        (data->>'to_status')
    );

-- 支付/退款证据列（旁路副本补齐，2026-12-06）：让 PG 副本能独立支撑退款对账。
-- 用 ADD COLUMN IF NOT EXISTS 保证对已存在的 orders 表幂等；现有 upsert_order
-- 不动（test_pg_store 锁定其参数位置），证据列由 record_refund_settlement_atomic 写。
ALTER TABLE orders ADD COLUMN IF NOT EXISTS capture_id TEXT;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS captured_amount NUMERIC(12, 2);
ALTER TABLE orders ADD COLUMN IF NOT EXISTS refund_id TEXT;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS refunded_amount NUMERIC(12, 2) NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS refunded_at TEXT;
"""


def get_database_url() -> str | None:
    """返回 DATABASE_URL；未配置时返回 None（纯 JSONL 模式）。"""
    url = os.getenv("DATABASE_URL", "").strip()
    return url or None


def pg_enabled() -> bool:
    """PG 是否启用（配置了 DATABASE_URL 即可用）。"""
    return get_database_url() is not None


def _connect():
    """短连接（数据量小：订单数百行、审计数千行，无需连接池）。"""
    if not _PSYCOPG_AVAILABLE:
        raise RuntimeError("psycopg 未安装，PG 后端不可用（纯 JSONL 模式）")
    url = get_database_url()
    if not url:
        raise RuntimeError("DATABASE_URL 未配置，PG 后端不可用")
    return connect(url, row_factory=dict_row)


def ensure_schema() -> bool:
    """幂等建表。返回是否成功（PG 未配置/连不上 → False，不影响 JSONL 模式）。"""
    if not pg_enabled():
        return False
    try:
        with _connect() as conn:
            conn.execute(_SCHEMA_SQL)
            conn.commit()
        return True
    except Exception as exc:  # pragma: no cover - PG 故障不应阻断启动
        logger.warning("ensure_schema failed: %s", exc)
        return False


# ============================================================
# orders：upsert（同一 order_id 最后写入为准，与 JSONL 语义一致）
# ============================================================


def upsert_order(order: dict[str, Any]) -> bool:
    """把一条订单记录写入 PG（幂等 upsert）。失败只警告，不抛。"""
    if not pg_enabled():
        return False
    try:
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, session_id, user_id, total, currency, plan_id,
                    paypal_token, items, status, created_at, updated_at,
                    cancelled_reason, transitions, expires_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (order_id) DO UPDATE SET
                    session_id = EXCLUDED.session_id,
                    user_id = EXCLUDED.user_id,
                    total = EXCLUDED.total,
                    currency = EXCLUDED.currency,
                    plan_id = EXCLUDED.plan_id,
                    paypal_token = EXCLUDED.paypal_token,
                    items = EXCLUDED.items,
                    status = EXCLUDED.status,
                    created_at = EXCLUDED.created_at,
                    updated_at = EXCLUDED.updated_at,
                    cancelled_reason = EXCLUDED.cancelled_reason,
                    transitions = EXCLUDED.transitions,
                    expires_at = EXCLUDED.expires_at
                """,
                (
                    order["order_id"], order.get("session_id", ""),
                    order.get("user_id", ""), order.get("total", 0),
                    order.get("currency", "USD"), order.get("plan_id"),
                    order.get("paypal_token"), Jsonb(order.get("items") or []),
                    order.get("status", "draft"), order.get("created_at", ""),
                    order.get("updated_at", ""), order.get("cancelled_reason"),
                    Jsonb(order.get("transitions") or []), order.get("expires_at"),
                ),
            )
            conn.commit()
        return True
    except Exception as exc:  # pragma: no cover
        logger.warning("upsert_order failed for %s: %s", order.get("order_id"), exc)
        return False


def load_orders() -> list[dict[str, Any]]:
    """全量读订单（时间正序），供启动恢复。PG 未启用 → 空列表。"""
    if not pg_enabled():
        return []
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY created_at, order_id"
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:  # pragma: no cover
        logger.warning("load_orders failed: %s", exc)
        return []


def load_pending_refund_order_ids() -> list[str] | None:
    """精准查待对账订单 id（status=refund_pending），供定时对账扫 PG 而非全量扫内存。

    阶段1演进（2026-12-06）：对账从「全量扫内存」升级为「PG 精准查」（利用
    idx_orders_status 索引），让 PG 从摆设副本变成有真实职责的组件（对账主源）。

    返回 order_id 列表；PG 未启用 / 查询失败 → **None**（调用方降级全量扫内存，
    demo / 离线行为完全不变）。只查 id、不构造 OrderRecord —— settle_refund 仍
    操作内存注册表的同一对象，保证 transition_order/_save 写内存+JSONL 主链路
    不被绕过（避免 PG 副本与主链路状态分裂）。
    """
    if not pg_enabled():
        return None
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT order_id FROM orders WHERE status = 'refund_pending' "
                "ORDER BY updated_at, order_id"
            ).fetchall()
        return [r["order_id"] for r in rows]
    except Exception as exc:  # pragma: no cover - PG 故障降级，不抛出
        logger.warning("load_pending_refund_order_ids failed: %s", exc)
        return None


# ============================================================
# audit_events：追加写 + 按 session/event 过滤读
# ============================================================


def insert_audit(entry: dict[str, Any]) -> bool:
    """把一条审计事件写入 PG。失败只警告，不抛。"""
    if not pg_enabled():
        return False
    try:
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_events (
                    timestamp, round_num, event, session_id, user_id, actor,
                    data, constraint_snapshot, plan_snapshot
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    entry.get("timestamp", ""), entry.get("round_num", 0),
                    entry.get("event", ""), entry.get("session_id", ""),
                    entry.get("user_id", ""), entry.get("actor", ""),
                    Jsonb(entry.get("data") or {}),
                    Jsonb(entry.get("constraint_snapshot"))
                    if entry.get("constraint_snapshot") is not None else None,
                    Jsonb(entry.get("plan_snapshot"))
                    if entry.get("plan_snapshot") is not None else None,
                ),
            )
            conn.commit()
        return True
    except Exception as exc:  # pragma: no cover
        logger.warning("insert_audit failed: %s", exc)
        return False


def load_audit(
    session_id: str | None = None,
    user_id: str | None = None,
    event_type: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """按条件读审计（时间正序，最近 limit 条）。未启用 → 空列表。"""
    if not pg_enabled():
        return []
    clauses: list[str] = []
    params: list[Any] = []
    if session_id:
        clauses.append("session_id = %s")
        params.append(session_id)
    if user_id:
        clauses.append("user_id = %s")
        params.append(user_id)
    if event_type:
        clauses.append("event = %s")
        params.append(event_type)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    try:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM audit_events {where} ORDER BY timestamp, id LIMIT %s",
                (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:  # pragma: no cover
        logger.warning("load_audit failed: %s", exc)
        return []


def migrate_jsonl_to_pg(records: Iterable[dict[str, Any]]) -> int:
    """把 JSONL 恢复出的对象批量写入 PG（迁移/对账用）。返回成功条数。"""
    if not pg_enabled():
        return 0
    n = 0
    for rec in records:
        if upsert_order(rec):
            n += 1
    return n


def insert_audit_if_absent(entry: dict[str, Any]) -> str:
    """迁移专用幂等审计写入：先查重再插入（重复跑不产生重复行）。

    普通运行时双写走 insert_audit（append-only，无查重开销）；
    这个查重版本只给 scripts/migrate_jsonl_to_pg.py 用，
    保证把同一批 JSONL 迁移两次不会在 audit_events 里出现重复行。

    查重键：timestamp + session_id + event + user_id + actor + data + 两个快照
    —— 快照也必须纳入：同一事件 data 可能相同但 plan/constraint 快照不同，
    漏了会把「带快照的新行」误判成已存在而跳过（数据丢失）。

    返回三态（供迁移脚本分开计数对账）：
      "inserted" —— 新插入
      "exists"   —— 已存在（幂等跳过）
      "failed"   —— 写入失败（PG 不可用 / 异常）
    """
    if not pg_enabled():
        return "failed"
    try:
        with _connect() as conn:
            exists = conn.execute(
                """
                SELECT 1 FROM audit_events
                WHERE timestamp = %s AND session_id = %s AND event = %s
                  AND user_id = %s AND actor = %s AND data = %s
                  AND constraint_snapshot IS NOT DISTINCT FROM %s
                  AND plan_snapshot IS NOT DISTINCT FROM %s
                LIMIT 1
                """,
                (
                    entry.get("timestamp", ""), entry.get("session_id", ""),
                    entry.get("event", ""), entry.get("user_id", ""),
                    entry.get("actor", ""),
                    Jsonb(entry.get("data") or {}),
                    Jsonb(entry.get("constraint_snapshot"))
                    if entry.get("constraint_snapshot") is not None else None,
                    Jsonb(entry.get("plan_snapshot"))
                    if entry.get("plan_snapshot") is not None else None,
                ),
            ).fetchone()
            if exists:
                return "exists"  # 已存在：幂等迁移跳过，不计为失败
            conn.execute(
                """
                INSERT INTO audit_events (
                    timestamp, round_num, event, session_id, user_id, actor,
                    data, constraint_snapshot, plan_snapshot
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    entry.get("timestamp", ""), entry.get("round_num", 0),
                    entry.get("event", ""), entry.get("session_id", ""),
                    entry.get("user_id", ""), entry.get("actor", ""),
                    Jsonb(entry.get("data") or {}),
                    Jsonb(entry.get("constraint_snapshot"))
                    if entry.get("constraint_snapshot") is not None else None,
                    Jsonb(entry.get("plan_snapshot"))
                    if entry.get("plan_snapshot") is not None else None,
                ),
            )
            conn.commit()
        return "inserted"
    except Exception as exc:  # pragma: no cover
        logger.warning("insert_audit_if_absent failed: %s", exc)
        return "failed"


def record_refund_settlement_atomic(
    order: dict[str, Any], audit_entry: dict[str, Any]
) -> bool:
    """把「订单退款终态迁移」+「refund_succeeded 审计」放进同一个 PG 事务。

    生产级原子性（2026-12-06）：JSONL 主链路是两步独立写（先落订单状态、再写审计），
    之间存在崩溃窗口 —— 审计说退款成功、订单仍 refund_pending。PG 启用时本方法用
    单事务消除该窗口：要么订单终态与退款证据同时落库，要么都不写。

    幂等由数据库唯一索引 idx_audit_idempotency 兜底：审计 INSERT 用
    ON CONFLICT DO NOTHING（不带冲突目标 = 任意唯一约束冲突即跳过），
    重复 settle 不会产生重复 refund_succeeded 行。

    PG 未启用（demo / 测试，conftest 删除 DATABASE_URL）→ 返回 False，
    调用方退化为 JSONL 两步写。绝不抛出 —— 旁路失败不阻断退款主链路。
    """
    if not pg_enabled():
        return False
    try:
        with _connect() as conn:
            # 1) 审计证据：唯一索引兜底幂等
            conn.execute(
                """
                INSERT INTO audit_events (
                    timestamp, round_num, event, session_id, user_id, actor,
                    data, constraint_snapshot, plan_snapshot
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING
                """,
                (
                    audit_entry.get("timestamp", ""), audit_entry.get("round_num", 0),
                    audit_entry.get("event", ""), audit_entry.get("session_id", ""),
                    audit_entry.get("user_id", ""), audit_entry.get("actor", ""),
                    Jsonb(audit_entry.get("data") or {}),
                    Jsonb(audit_entry.get("constraint_snapshot"))
                    if audit_entry.get("constraint_snapshot") is not None else None,
                    Jsonb(audit_entry.get("plan_snapshot"))
                    if audit_entry.get("plan_snapshot") is not None else None,
                ),
            )
            # 2) 订单终态 + 退款证据：upsert（同一 order_id 最后写入为准）
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, session_id, user_id, total, currency, plan_id,
                    paypal_token, items, status, created_at, updated_at,
                    cancelled_reason, transitions, expires_at,
                    capture_id, captured_amount, refund_id, refunded_amount, refunded_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (order_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    updated_at = EXCLUDED.updated_at,
                    cancelled_reason = EXCLUDED.cancelled_reason,
                    transitions = EXCLUDED.transitions,
                    capture_id = EXCLUDED.capture_id,
                    captured_amount = EXCLUDED.captured_amount,
                    refund_id = EXCLUDED.refund_id,
                    refunded_amount = EXCLUDED.refunded_amount,
                    refunded_at = EXCLUDED.refunded_at
                """,
                (
                    order.get("order_id", ""), order.get("session_id", ""),
                    order.get("user_id", ""), order.get("total", 0),
                    order.get("currency", "USD"), order.get("plan_id"),
                    order.get("paypal_token"), Jsonb(order.get("items") or []),
                    order.get("status", "draft"), order.get("created_at", ""),
                    order.get("updated_at", ""), order.get("cancelled_reason"),
                    Jsonb(order.get("transitions") or []), order.get("expires_at"),
                    order.get("capture_id"), order.get("captured_amount"),
                    order.get("refund_id"), order.get("refunded_amount", 0),
                    order.get("refunded_at"),
                ),
            )
            conn.commit()
        return True
    except Exception as exc:  # pragma: no cover - PG 故障降级，不抛出
        logger.warning(
            "record_refund_settlement_atomic failed for %s: %s",
            order.get("order_id"), exc,
        )
        return False


def json_dumps(obj: Any) -> str:
    """兼容 JSON 序列化辅助（供迁移脚本/调试使用）。"""
    return json.dumps(obj, ensure_ascii=False)