"""退款异步结算（受理 ≠ 到账）+ 补偿闭环 测试。

生产 async 语义（REFUND_SETTLEMENT=async）：
  - refund_order 受理后停在 refund_pending，refund_id 只作受理证据，不立即迁终态；
  - settle_refund 是 inline / webhook / 对账三入口的唯一收敛点，核验 PayPal 真实终态
    （status=COMPLETED）后才迁 refunded|paid、写 refund_succeeded；
  - PayPal status != COMPLETED → 保持 refund_pending 继续等（不假装成功）；
  - 本地 API 异常（网络/超时）→ 走补偿查询 list_capture_refunds 核对是否已实际受理，
    查到 COMPLETED 则结算，绝不凭「本地没拿到 refund_id」就回退 paid；
  - 重复 settle / webhook 幂等，不重复迁移、不重复记 refund_succeeded。
"""
from __future__ import annotations

from typing import Any

from app.services.group_purchase.audit_log import get_audit_logger
from app.services.group_purchase.order_lifecycle import (
    OrderStatus,
    _save,
    attach_capture,
    attach_paypal_token,
    begin_payment,
    confirm_order,
    create_order_record,
)


def _build_paid_order(session_id: str, total: float = 100.0, capture_id: str = "CAP-1"):
    from app.services.group_purchase.audit_log import log_review_confirmation

    order = create_order_record(
        session_id=session_id,
        user_id="demo-user",
        total=total,
        items=[{"id": "sku-1", "name": "Water", "quantity": 1, "unit_price": total}],
    )
    log_review_confirmation(
        session_id=session_id,
        user_id="demo-user",
        actor="user",
        final_items=order.items,
        final_total=total,
        risks_acknowledged=True,
        order_id=order.order_id,
    )
    confirm_order(order, actor="user")
    begin_payment(order, actor="system")
    attach_paypal_token(order, "TOKEN-1")
    attach_capture(order, capture_id, total)
    order.status = OrderStatus.PAID
    _save(order)
    return order


class _FakeRefundApi:
    def __init__(self, refund_id: str = "R-1") -> None:
        self.calls: list[tuple[str, float, str]] = []
        self.refund_id = refund_id

    def __call__(self, capture_id: str, amount: float, currency: str) -> dict[str, Any]:
        self.calls.append((capture_id, amount, currency))
        return {"refund_id": self.refund_id, "status": "COMPLETED", "amount": amount}


class _ExplodingRefundApi:
    def __call__(self, capture_id: str, amount: float, currency: str) -> dict[str, Any]:
        raise RuntimeError("paypal 5xx simulated")


class _FakeGateway:
    """伪造 PayPal 网关：可控返回 capture 退款列表 / 单笔退款详情。"""

    def __init__(
        self,
        capture_refunds: list[dict] | None = None,
        refund_detail: dict | None = None,
        refund_capture_result: dict | None = None,
    ) -> None:
        self._capture_refunds = capture_refunds or []
        self._refund_detail = refund_detail
        self._refund_capture_result = refund_capture_result or {
            "refund_id": "R-1",
            "status": "COMPLETED",
        }
        self.get_refund_calls: list[str] = []
        self.list_calls: list[str] = []

    def list_capture_refunds(self, capture_id: str) -> list[dict]:
        self.list_calls.append(capture_id)
        return self._capture_refunds

    def get_refund(self, refund_id: str) -> dict:
        self.get_refund_calls.append(refund_id)
        return self._refund_detail or {
            "refund_id": refund_id,
            "status": "COMPLETED",
            "amount": 0.0,
        }

    def refund_capture(self, capture_id: str, amount=None, currency: str = "USD") -> dict:
        """退款 API 端点（orders.refund → _default_refund_api）走它受理。"""
        return dict(self._refund_capture_result)


def _patch_gateway(monkeypatch, gateway: _FakeGateway) -> None:
    import app.services.paypal_gateway as gw

    monkeypatch.setattr(gw, "get_paypal_gateway", lambda: gateway)


# ============================================================
# async 结算语义：受理即停 refund_pending
# ============================================================


def test_async_refund_stays_pending_until_settled(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import refund_order

    order = _build_paid_order("rs-async-pending")
    ok, msg = refund_order(order, refund_api=_FakeRefundApi("R-1"))

    assert ok, msg
    # 受理 ≠ 到账：停在 refund_pending，refund_id 只作受理证据
    assert order.status == OrderStatus.REFUND_PENDING
    assert order.refund_id == "R-1"
    assert order.refunded_amount == 0.0, "未结算前不得累加 refunded_amount"
    events = [
        e.event
        for e in get_audit_logger().get_session_timeline("rs-async-pending")
        if e.data.get("order_id") == order.order_id
    ]
    assert "refund_initiated" in events
    assert "refund_succeeded" not in events, "未确认 PayPal 终态前不得写 refund_succeeded"


def test_settle_refund_completes_after_paypal_confirms(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import refund_order, settle_refund

    order = _build_paid_order("rs-settle-ok")
    refund_order(order, refund_api=_FakeRefundApi("R-1"))
    assert order.status == OrderStatus.REFUND_PENDING

    ok, msg = settle_refund(
        order,
        actor="webhook",
        source="webhook",
        refund_detail={"refund_id": "R-1", "status": "COMPLETED", "amount": 100.0},
    )
    assert ok, msg
    assert order.status == OrderStatus.REFUNDED
    assert order.refunded_amount == 100.0
    succeeded = [
        e
        for e in get_audit_logger().get_session_timeline("rs-settle-ok")
        if e.event == "refund_succeeded"
    ]
    assert len(succeeded) == 1
    assert succeeded[0].data["refund_id"] == "R-1"
    assert succeeded[0].data["capture_id"] == "CAP-1"


def test_settle_refund_keeps_pending_when_not_completed(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import refund_order, settle_refund

    order = _build_paid_order("rs-settle-pending")
    refund_order(order, refund_api=_FakeRefundApi("R-1"))

    ok, msg = settle_refund(
        order,
        actor="webhook",
        source="webhook",
        refund_detail={"refund_id": "R-1", "status": "PENDING", "amount": 100.0},
    )
    assert not ok
    assert order.status == OrderStatus.REFUND_PENDING, "未到账必须保持 refund_pending"
    assert "未到账" in msg
    events = [
        e.event
        for e in get_audit_logger().get_session_timeline("rs-settle-pending")
        if e.data.get("order_id") == order.order_id
    ]
    assert "refund_succeeded" not in events


def test_settle_refund_is_idempotent(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import refund_order, settle_refund

    order = _build_paid_order("rs-settle-idem")
    refund_order(order, refund_api=_FakeRefundApi("R-1"))
    detail = {"refund_id": "R-1", "status": "COMPLETED", "amount": 100.0}

    ok1, _ = settle_refund(order, actor="webhook", source="webhook", refund_detail=detail)
    ok2, msg2 = settle_refund(order, actor="webhook", source="webhook", refund_detail=detail)
    assert ok1 and ok2 and "幂等" in msg2
    assert order.status == OrderStatus.REFUNDED
    succeeded = [
        e
        for e in get_audit_logger().get_session_timeline("rs-settle-idem")
        if e.event == "refund_succeeded"
    ]
    assert len(succeeded) == 1, "重复 settle 不得重复写 refund_succeeded"


# ============================================================
# 补偿闭环：本地 API 异常 → 探测 capture 退款列表核对是否已实际受理
# ============================================================


def test_api_failure_probes_capture_and_settles_when_already_refunded(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import refund_order

    # 本地退款调用网络中断，但 PayPal 实际已受理并 COMPLETED
    _patch_gateway(
        monkeypatch,
        _FakeGateway(capture_refunds=[{"refund_id": "R-X", "status": "COMPLETED"}]),
    )
    order = _build_paid_order("rs-probe-hit")
    ok, msg = refund_order(order, refund_api=_ExplodingRefundApi())

    assert ok, msg
    # 探测到已实际退款 → 走 settle 落终态（绝不凭本地没拿到 refund_id 回退 paid）
    assert order.status == OrderStatus.REFUNDED
    assert "refund_id=R-X" in msg or order.refund_id == "R-X"
    events = [
        e.event
        for e in get_audit_logger().get_session_timeline("rs-probe-hit")
        if e.data.get("order_id") == order.order_id
    ]
    assert "refund_initiated" in events
    assert "refund_failed" not in events, "已实际退款不得判为 refund_failed"
    assert "refund_succeeded" in events


def test_api_failure_probes_capture_and_reverts_when_not_refunded(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import refund_order

    # PayPal 确认该 capture 无任何退款 → 授权仍有效，安全回退 paid 可重试
    _patch_gateway(monkeypatch, _FakeGateway(capture_refunds=[]))
    order = _build_paid_order("rs-probe-miss")
    ok, msg = refund_order(order, refund_api=_ExplodingRefundApi())

    assert not ok
    assert "回退" in msg
    assert order.status == OrderStatus.PAID
    assert not order.refund_id, "未实际退款不得落 refund_id"
    events = [
        e.event
        for e in get_audit_logger().get_session_timeline("rs-probe-miss")
        if e.data.get("order_id") == order.order_id
    ]
    assert "refund_failed" in events
    assert "refund_succeeded" not in events


# ============================================================
# 对账任务：扫描 refund_pending → 核验 PayPal 真实终态 → 结算
# ============================================================


def test_reconcile_pending_refunds_settles_confirmed(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import (
        refund_order,
        reconcile_pending_refunds,
    )

    order = _build_paid_order("rs-reconcile-ok")
    refund_order(order, refund_api=_FakeRefundApi("R-1"))
    assert order.status == OrderStatus.REFUND_PENDING

    settled = reconcile_pending_refunds(
        query_api=lambda rid: {"refund_id": rid, "status": "COMPLETED", "amount": 100.0}
    )
    assert settled == 1
    assert order.status == OrderStatus.REFUNDED
    assert order.refunded_amount == 100.0


def test_reconcile_pending_refunds_keeps_unconfirmed(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import (
        refund_order,
        reconcile_pending_refunds,
    )

    order = _build_paid_order("rs-reconcile-hold")
    refund_order(order, refund_api=_FakeRefundApi("R-1"))

    settled = reconcile_pending_refunds(
        query_api=lambda rid: {"refund_id": rid, "status": "PENDING", "amount": 100.0}
    )
    assert settled == 0
    assert order.status == OrderStatus.REFUND_PENDING, "未到账对账不得强行结算"


def test_reconcile_probes_capture_when_refund_id_missing(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    from app.services.group_purchase.order_lifecycle import refund_order, settle_refund

    # 制造「refund_pending 但 refund_id 为空」的异常态（模拟受理后崩溃丢失 refund_id）
    order = _build_paid_order("rs-reconcile-noid")
    refund_order(order, refund_api=_FakeRefundApi("R-1"))
    settle_refund(  # 先不结算，清空 refund_id 模拟证据丢失
        order,
        actor="x",
        source="reconcile_task",
        refund_detail={"status": "PENDING"},
    )
    order.refund_id = ""
    _save(order)
    assert order.status == OrderStatus.REFUND_PENDING and order.refund_id == ""

    # 对账走 capture 退款列表探测，查到已实际退款
    _patch_gateway(
        monkeypatch,
        _FakeGateway(capture_refunds=[{"refund_id": "R-FOUND", "status": "COMPLETED", "amount": 100.0}]),
    )
    from app.services.group_purchase.order_lifecycle import reconcile_pending_refunds

    settled = reconcile_pending_refunds()
    assert settled == 1
    assert order.status == OrderStatus.REFUNDED
    assert order.refund_id == "R-FOUND", "探测到真实 refund_id 应回填证据"


# ============================================================
# PG 原子落库（record_refund_settlement_atomic）：单事务 + 唯一索引幂等 + 降级
# ============================================================


def test_atomic_refund_persist_single_transaction(monkeypatch) -> None:
    import pytest

    pytest.importorskip("psycopg", reason="PG 双写测试需要 psycopg")
    from app.services.group_purchase import pg_store

    class _Cur:
        def __init__(self):
            self.sqls = []
            self.params = []

        def execute(self, sql, params=None):
            self.sqls.append(sql)
            self.params.append(params)
            return self

    class _Conn:
        def __init__(self):
            self.cursor = _Cur()
            self.commits = 0

        def execute(self, sql, params=None):
            return self.cursor.execute(sql, params)

        def commit(self):
            self.commits += 1

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    conn = _Conn()
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake/fake")
    monkeypatch.setattr(pg_store, "_connect", lambda: conn)

    ok = pg_store.record_refund_settlement_atomic(
        {
            "order_id": "o1",
            "status": "refunded",
            "capture_id": "C-1",
            "refund_id": "R-1",
            "refunded_amount": 100.0,
        },
        {"event": "refund_succeeded", "session_id": "s1"},
    )
    assert ok is True
    assert conn.commits == 1, "订单终态 + 审计必须同一事务提交"
    assert len(conn.cursor.sqls) == 2, "审计 INSERT + 订单 upsert 两条 SQL"
    assert "ON CONFLICT DO NOTHING" in conn.cursor.sqls[0], "审计幂等靠 ON CONFLICT DO NOTHING"
    assert "ON CONFLICT (order_id) DO UPDATE" in conn.cursor.sqls[1]
    order_sql = conn.cursor.sqls[1]
    assert "refund_id" in order_sql and "refunded_amount" in order_sql and "capture_id" in order_sql


def test_atomic_refund_persist_degrades_when_pg_disabled() -> None:
    from app.services.group_purchase import pg_store

    # conftest 已删除 DATABASE_URL（纯 JSONL）→ 降级返回 False，不抛出
    assert pg_store.record_refund_settlement_atomic({"order_id": "o1"}, {"event": "x"}) is False


# ============================================================
# 端到端链路测试（HTTP 入口 → service → 持久化 → 审计）
#   不只测内部函数，覆盖真实调用链，每条都从持久化(get_order_record)读回验证落盘：
#     链路 A：退款 API 受理(async 停 pending) → 退款 webhook 结算 → 落 refunded
#     链路 B：退款 API 受理(async 停 pending) → 对账端点结算 → 落 refunded
#     链路 C：immediate 模式退款 API 单次请求内联结算 → 直接 refunded
#     链路 D：重复 webhook 回调幂等，不重复写 refund_succeeded
# ============================================================


def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def test_chain_a_refund_api_accept_then_webhook_settles(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    gw = _FakeGateway(refund_capture_result={"refund_id": "R-1", "status": "COMPLETED"})
    _patch_gateway(monkeypatch, gw)
    from app.services.group_purchase.order_lifecycle import get_order_record

    order = _build_paid_order("chain-a")
    client = _client()

    # 1) 退款 API 受理：受理即停 refund_pending（响应不得声称已退款金额）
    r1 = client.post(
        f"/api/v1/orders/{order.order_id}/refund", params={"session_id": "chain-a"}
    )
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert body1["ok"] is True
    assert body1["status"] == "refund_pending"
    assert body1["refund_id"] == "R-1"
    assert body1["refunded_amount"] == 0.0, "受理响应不得声称已退款金额"

    # 从持久化读回：状态真实停在 refund_pending、refund_id 落盘
    stored = get_order_record(order.order_id)
    assert stored.status == OrderStatus.REFUND_PENDING
    assert stored.refund_id == "R-1"
    assert stored.refunded_amount == 0.0

    # 2) 退款 webhook：核验 PayPal COMPLETED 后结算（给 get_refund 喂含金额的 COMPLETED）
    monkeypatch.setattr(
        gw,
        "_refund_detail",
        {"refund_id": "R-1", "status": "COMPLETED", "amount": 100.0},
    )
    r2 = client.post(
        "/api/v1/paypal/refund/webhook",
        json={"resource": {"id": "R-1", "capture_id": "CAP-1"}},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["ok"] is True
    assert r2.json()["status"] == "refunded"

    # 从持久化读回：终态与退款金额真实落盘
    stored2 = get_order_record(order.order_id)
    assert stored2.status == OrderStatus.REFUNDED
    assert stored2.refunded_amount == 100.0

    # 审计链路：受理(refund_initiated) 与结算(refund_succeeded) 分离且顺序正确
    timeline = get_audit_logger().get_session_timeline("chain-a")
    events = [e.event for e in timeline if e.data.get("order_id") == order.order_id]
    assert events.index("refund_initiated") < events.index("refund_succeeded")
    succeeded = [e for e in timeline if e.event == "refund_succeeded"]
    assert succeeded[0].data["refund_id"] == "R-1"
    assert succeeded[0].data["capture_id"] == "CAP-1"


def test_chain_b_refund_api_accept_then_reconcile_settles(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    gw = _FakeGateway(
        refund_capture_result={"refund_id": "R-9", "status": "COMPLETED"},
        refund_detail={"refund_id": "R-9", "status": "COMPLETED", "amount": 100.0},
    )
    _patch_gateway(monkeypatch, gw)
    from app.services.group_purchase.order_lifecycle import get_order_record

    order = _build_paid_order("chain-b")
    client = _client()
    r1 = client.post(
        f"/api/v1/orders/{order.order_id}/refund", params={"session_id": "chain-b"}
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "refund_pending"

    r2 = client.post("/api/v1/paypal/refund/reconcile")
    assert r2.status_code == 200, r2.text
    assert r2.json()["ok"] is True
    assert r2.json()["settled"] >= 1

    stored = get_order_record(order.order_id)
    assert stored.status == OrderStatus.REFUNDED
    assert stored.refunded_amount == 100.0


def test_chain_c_immediate_mode_settles_inline_in_single_request(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "immediate")
    gw = _FakeGateway(refund_capture_result={"refund_id": "R-1", "status": "COMPLETED"})
    _patch_gateway(monkeypatch, gw)
    from app.services.group_purchase.order_lifecycle import get_order_record

    order = _build_paid_order("chain-c")
    client = _client()
    r = client.post(
        f"/api/v1/orders/{order.order_id}/refund", params={"session_id": "chain-c"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["status"] == "refunded", "immediate 模式单次请求内联结算直接到 refunded"
    assert body["refunded_amount"] == 100.0

    stored = get_order_record(order.order_id)
    assert stored.status == OrderStatus.REFUNDED
    assert stored.refunded_amount == 100.0
    events = [
        e.event
        for e in get_audit_logger().get_session_timeline("chain-c")
        if e.data.get("order_id") == order.order_id
    ]
    assert "refund_initiated" in events and "refund_succeeded" in events


def test_chain_d_duplicate_webhook_is_idempotent(monkeypatch) -> None:
    monkeypatch.setenv("REFUND_SETTLEMENT", "async")
    gw = _FakeGateway(refund_capture_result={"refund_id": "R-1", "status": "COMPLETED"})
    _patch_gateway(monkeypatch, gw)
    from app.services.group_purchase.order_lifecycle import get_order_record

    order = _build_paid_order("chain-d")
    client = _client()
    client.post(
        f"/api/v1/orders/{order.order_id}/refund", params={"session_id": "chain-d"}
    )
    monkeypatch.setattr(
        gw,
        "_refund_detail",
        {"refund_id": "R-1", "status": "COMPLETED", "amount": 100.0},
    )
    r1 = client.post(
        "/api/v1/paypal/refund/webhook",
        json={"resource": {"id": "R-1", "capture_id": "CAP-1"}},
    )
    assert r1.json()["status"] == "refunded"

    # 重复回调：订单已 refunded，不再是 refund_pending → webhook 找不到目标，不重复结算
    r2 = client.post(
        "/api/v1/paypal/refund/webhook",
        json={"resource": {"id": "R-1", "capture_id": "CAP-1"}},
    )
    assert r2.status_code == 200
    succeeded = [
        e
        for e in get_audit_logger().get_session_timeline("chain-d")
        if e.event == "refund_succeeded"
    ]
    assert len(succeeded) == 1, "重复 webhook 不得重复写 refund_succeeded"
    stored = get_order_record(order.order_id)
    assert stored.status == OrderStatus.REFUNDED