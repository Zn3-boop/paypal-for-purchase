r"""PG 真连集成测试（标记 @pytest.mark.integration）。

前置：本地起一个 PostgreSQL（`docker compose up -d postgres`，端口 5432）。
无 PG 时自动 skip（不阻塞 CI / 离线跑）——与 mock 单元测试 test_pg_store 互补：
本文件打**真实数据库**，验证 pg_store 的真实建表、唯一索引、证据列，以及
record_refund_settlement_atomic 的单事务 + 真机落库，而不是 mock conn。

覆盖（对应 PG 真机验证清单）：
  1. ensure_schema 建库建表（orders / audit_events）
  2. 唯一索引 idx_audit_idempotency 真的建上（\d audit_events 等价断言）
  3. orders 退款证据列（capture_id/refund_id/refunded_*）真的存在
  4. record_refund_settlement_atomic 单事务落库：订单证据 + refund_succeeded 审计
  5. 唯一索引幂等：重复 order_status_changed（from/to 非空）被数据库层挡住

幂等语义（诚实边界）：idx_audit_idempotency 的 from_status/to_status 取自 data JSONB。
refund_* 事件这两键为 NULL，PG 唯一索引默认 NULLS DISTINCT → refund_succeeded 的
重复调用**不会**被唯一索引去重；那是靠 settle_refund 的 status 幂等短路（已 refunded
直接跳过，不重复调 record）保证的。唯一索引真正挡的是 order_status_changed 的
「同订单同 from→to」重复。本文件两条都测，不粉饰。
"""
from __future__ import annotations

import os
import uuid

import pytest

pytestmark = [pytest.mark.integration]

_DB_URL = os.getenv(
    "PG_INTEGRATION_URL", "postgresql://ecv:ecv_demo@localhost:5432/ecv_paypal"
)

# psycopg 缺失时整体 skip（与 test_pg_store 一致：依赖不满足→跳过而非失败）
pytest.importorskip("psycopg", reason="PG 集成测试需要 psycopg")

from app.services.group_purchase import pg_store  # noqa: E402


@pytest.fixture
def real_pg(monkeypatch):
    """连真实 PG 实例并建表；连不上→skip；结束清理测试数据。

    function scope（不是 module）：conftest 的 autouse `_isolate_pg_dual_write`
    也是 function scope，会在每个测试前删除 DATABASE_URL。同 scope 下 autouse 先
    setup、本 fixture 后 setup，因此这里的 monkeypatch.setenv 会**覆盖**删除，让
    PG 真连生效；测试结束 monkeypatch 自动还原（不污染其他测试 / 全量套件）。
    """
    monkeypatch.setenv("DATABASE_URL", _DB_URL)
    try:
        with pg_store._connect() as conn:
            conn.execute("SELECT 1")
    except Exception as exc:
        pytest.skip(f"PG 不可达，跳过集成测试：{exc}")
    assert pg_store.ensure_schema() is True, "ensure_schema 建表失败"
    yield _DB_URL
    with pg_store._connect() as conn:
        conn.execute("DELETE FROM orders WHERE session_id LIKE 'it_pg_%'")
        conn.execute("DELETE FROM audit_events WHERE session_id LIKE 'it_pg_%'")
        conn.commit()


def _uid() -> str:
    return f"it_pg_{uuid.uuid4().hex[:8]}"


def _refund_order_entry(sid: str) -> tuple[dict, dict]:
    """造一份退款结算的 (order, audit_entry)，session 用唯一 uid 隔离。"""
    order = {
        "order_id": f"{sid}_o1",
        "session_id": sid,
        "user_id": "it",
        "total": 100,
        "currency": "USD",
        "status": "refunded",
        "capture_id": "CAP-IT-1",
        "captured_amount": 100,
        "refund_id": "R-IT-1",
        "refunded_amount": 100,
        "refunded_at": "2026-12-06T00:00:00Z",
        "items": [],
        "created_at": "2026-12-06T00:00:00Z",
        "updated_at": "2026-12-06T00:00:00Z",
    }
    entry = {
        "event": "refund_succeeded",
        "session_id": sid,
        "user_id": "it",
        "actor": "it",
        "timestamp": "2026-12-06T00:00:00Z",
        "data": {"order_id": order["order_id"], "refund_id": "R-IT-1"},
    }
    return order, entry


def test_pg_ensure_schema_creates_tables(real_pg) -> None:
    with pg_store._connect() as conn:
        row = conn.execute(
            "SELECT to_regclass('public.orders') IS NOT NULL AS has_orders, "
            "to_regclass('public.audit_events') IS NOT NULL AS has_audit"
        ).fetchone()
    assert row["has_orders"] and row["has_audit"]


def test_pg_idempotency_unique_index_exists(real_pg) -> None:
    with pg_store._connect() as conn:
        rows = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'audit_events'"
        ).fetchall()
    names = {r["indexname"] for r in rows}
    assert "idx_audit_idempotency" in names, f"唯一索引未建上：{names}"


def test_pg_orders_evidence_columns_exist(real_pg) -> None:
    with pg_store._connect() as conn:
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'orders'"
        ).fetchall()
    cols = {r["column_name"] for r in rows}
    for col in (
        "capture_id",
        "captured_amount",
        "refund_id",
        "refunded_amount",
        "refunded_at",
    ):
        assert col in cols, f"orders 缺退款证据列 {col}"


def test_pg_refund_settlement_atomic_persists_evidence(real_pg) -> None:
    sid = _uid()
    order, entry = _refund_order_entry(sid)

    ok = pg_store.record_refund_settlement_atomic(order, entry)
    assert ok is True, "退款结算原子落库失败"

    with pg_store._connect() as conn:
        o = conn.execute(
            "SELECT status, capture_id, refund_id, refunded_amount, refunded_at "
            "FROM orders WHERE order_id = %s",
            (order["order_id"],),
        ).fetchone()
        n = conn.execute(
            "SELECT count(*) AS c FROM audit_events "
            "WHERE session_id = %s AND event = 'refund_succeeded'",
            (sid,),
        ).fetchone()["c"]

    assert o is not None, "订单未落库"
    assert o["status"] == "refunded"
    assert o["capture_id"] == "CAP-IT-1"
    assert o["refund_id"] == "R-IT-1"
    assert float(o["refunded_amount"]) == 100.0
    assert o["refunded_at"] == "2026-12-06T00:00:00Z"
    assert n == 1, f"单次结算应落 1 行 refund_succeeded，实际 {n}"


def test_pg_refund_settlement_atomic_order_upsert_idempotent(real_pg) -> None:
    sid = _uid()
    order, entry = _refund_order_entry(sid)

    # 重复结算：订单 upsert last-wins 应保持 1 行、证据值不变（订单层幂等）
    assert pg_store.record_refund_settlement_atomic(order, entry) is True
    assert pg_store.record_refund_settlement_atomic(order, entry) is True

    with pg_store._connect() as conn:
        rows = conn.execute(
            "SELECT order_id, status, refund_id FROM orders WHERE order_id = %s",
            (order["order_id"],),
        ).fetchall()
    assert len(rows) == 1, f"订单 upsert 应 last-wins 只 1 行，实际 {len(rows)}"
    assert rows[0]["status"] == "refunded" and rows[0]["refund_id"] == "R-IT-1"


def test_pg_idempotency_index_blocks_duplicate_status_change(real_pg) -> None:
    """唯一索引对它设计针对的事件（order_status_changed，from/to 非空）真去重。

    用与 record_refund_settlement_atomic 同形的 INSERT ... ON CONFLICT DO NOTHING
    （不带冲突目标），插两次相同 (session, event, order_id, from, to) —— 第二次命中
    idx_audit_idempotency 冲突被跳过，只落 1 行。这是数据库层幂等的直接证据。
    """
    sid = _uid()
    oid = f"{sid}_o2"
    data = {"order_id": oid, "from_status": "paid", "to_status": "refunding"}
    sql = """
        INSERT INTO audit_events
            (timestamp, event, session_id, user_id, actor, data)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING
    """
    params = ("2026-12-06T00:00:00Z", "order_status_changed", sid, "it", "it", data)

    from psycopg.types.json import Jsonb

    with pg_store._connect() as conn:
        conn.execute(sql, (*params[:-1], Jsonb(params[-1])))
        conn.execute(sql, (*params[:-1], Jsonb(params[-1])))
        conn.commit()
        n = conn.execute(
            "SELECT count(*) AS c FROM audit_events "
            "WHERE session_id = %s AND event = 'order_status_changed'",
            (sid,),
        ).fetchone()["c"]
    assert n == 1, f"唯一索引应挡住重复 order_status_changed，实际 {n} 行"


def test_pg_pending_refund_lookup_filters_by_status(real_pg) -> None:
    """阶段1演进：load_pending_refund_order_ids 精准查 refund_pending（扫 PG 非全量内存）。

    验证对账主源切换的 PG 查询路径：只返回 status=refund_pending 的 order_id，
    不带出 paid/refunded 订单（利用 idx_orders_status 索引精准过滤）。
    """
    sid = _uid()
    with pg_store._connect() as conn:
        for oid, status in ((f"{sid}_p1", "refund_pending"), (f"{sid}_p2", "paid")):
            conn.execute(
                """
                INSERT INTO orders (order_id, session_id, user_id, total, currency,
                                    status, created_at, updated_at, items, transitions)
                VALUES (%s, %s, 'it', 100, 'USD', %s, 't', 't', '[]'::jsonb, '[]'::jsonb)
                """,
                (oid, sid, status),
            )
        conn.commit()

    ids = pg_store.load_pending_refund_order_ids()
    assert ids is not None, "PG 可用时应返回 order_id 列表（非 None）"
    assert f"{sid}_p1" in ids, "应查出 refund_pending 订单"
    assert f"{sid}_p2" not in ids, "不应查出 paid 订单（精准过滤）"