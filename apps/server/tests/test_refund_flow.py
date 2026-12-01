"""退款（逆向资金流）+ 归属校验的集成测试。

退款是唯一会「往外打钱」的操作，所以守卫必须本地先行（不依赖 PayPal 422 兜底）：
  - 只有 paid 可退；cancelled 是「没付钱取消」，语义与退款不同；
  - 退款金额 ≤ 已支付金额 − 已退金额（防超额 / 重复退款）；
  - refunded / refund_pending 直接幂等短路，**不再调用 PayPal 退款 API**。
"""
from __future__ import annotations

from typing import Any

import pytest

from app.services.group_purchase.audit_log import (
    get_audit_logger,
    log_review_confirmation,
)
from app.services.group_purchase.order_lifecycle import (
    OrderStatus,
    _save,
    attach_capture,
    attach_paypal_token,
    begin_payment,
    confirm_order,
    create_order_record,
    get_order_record,
    refund_order,
)


class _FakeRefundApi:
    """记录调用次数的伪退款 API（返回 PayPal 形态的 refund payload）。"""

    def __init__(self, refund_id: str = "R-1") -> None:
        self.calls: list[tuple[str, float, str]] = []
        self.refund_id = refund_id

    def __call__(self, capture_id: str, amount: float, currency: str) -> dict[str, Any]:
        self.calls.append((capture_id, amount, currency))
        return {"refund_id": self.refund_id, "status": "COMPLETED", "amount": amount}


class _ExplodingRefundApi:
    def __call__(self, capture_id: str, amount: float, currency: str) -> dict[str, Any]:
        raise RuntimeError("paypal 5xx simulated")


def _build_paid_order(session_id: str, total: float = 100.0, capture_id: str = "CAP-1"):
    """造一个已支付订单（带 capture 证据），返回 OrderRecord。"""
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


def test_refund_full_happy_path():
    order = _build_paid_order("refund-happy")
    api = _FakeRefundApi("R-99")

    ok, msg = refund_order(order, refund_api=api)

    assert ok, msg
    assert order.status == OrderStatus.REFUNDED
    assert order.refunded_amount == 100.0
    assert order.refund_id == "R-99"
    assert api.calls == [("CAP-1", 100.0, "USD")], api.calls

    entries = get_audit_logger().get_session_timeline("refund-happy")
    events = [e.event for e in entries if e.data.get("order_id") == order.order_id]
    assert "refund_initiated" in events
    assert "refund_succeeded" in events
    assert "order_status_changed" in events
    # 退款资金流证据：refund_id 必须落库（对账逆向流水的业务键）
    succeeded = [e for e in entries if e.event == "refund_succeeded"][0]
    assert succeeded.data["refund_id"] == "R-99"
    assert succeeded.data["capture_id"] == "CAP-1"


def test_refund_is_idempotent_no_second_api_call():
    order = _build_paid_order("refund-idem")
    api = _FakeRefundApi()

    ok, _ = refund_order(order, refund_api=api)
    assert ok
    ok2, msg2 = refund_order(order, refund_api=api)
    assert ok2 and "幂等" in msg2
    assert len(api.calls) == 1, "已 refunded 的订单重复退款不得再次调用退款 API"

    succeeded = [
        e
        for e in get_audit_logger().get_session_timeline("refund-idem")
        if e.event == "refund_succeeded"
    ]
    assert len(succeeded) == 1, "重复退款不得重复写 refund_succeeded"


def test_partial_refund_then_full_refund():
    order = _build_paid_order("refund-partial")
    api = _FakeRefundApi("R-P")

    ok, _ = refund_order(order, amount=30.0, refund_api=api)
    assert ok
    # 部分退款：钱退了一部分，订单仍在 paid，剩余可退继续由守卫控制
    assert order.status == OrderStatus.PAID
    assert order.refunded_amount == 30.0

    ok2, _ = refund_order(order, amount=70.0, refund_api=api)
    assert ok2
    assert order.status == OrderStatus.REFUNDED
    assert order.refunded_amount == 100.0
    assert [c[1] for c in api.calls] == [30.0, 70.0]


def test_refund_over_amount_is_rejected_locally():
    order = _build_paid_order("refund-over")
    api = _FakeRefundApi()

    ok, msg = refund_order(order, amount=1000.0, refund_api=api)

    assert not ok
    assert "超限" in msg
    assert order.status == OrderStatus.PAID, "超额退款不得改变订单状态"
    assert api.calls == [], "本地守卫就该挡住，不能把超额请求发给 PayPal"
    failed = [
        e
        for e in get_audit_logger().get_session_timeline("refund-over")
        if e.event == "refund_failed"
    ]
    assert failed, "超额退款必须留 refund_failed 审计证据"


def test_refund_failure_returns_order_to_paid():
    order = _build_paid_order("refund-fail")
    ok, msg = refund_order(order, refund_api=_ExplodingRefundApi())

    assert not ok
    assert order.status == OrderStatus.PAID, "退款失败资金仍在，订单应回到 paid 可重试"
    timeline = get_audit_logger().get_session_timeline("refund-fail")
    assert any(e.event == "refund_failed" for e in timeline)
    # 失败后可以重新发起退款
    api = _FakeRefundApi("R-retry")
    ok2, _ = refund_order(order, refund_api=api)
    assert ok2 and order.status == OrderStatus.REFUNDED


def test_refund_rejected_for_unpaid_order():
    order = create_order_record(
        session_id="refund-unpaid",
        user_id="demo-user",
        total=50.0,
        items=[{"id": "sku", "quantity": 1, "unit_price": 50.0}],
    )
    ok, msg = refund_order(order, refund_api=_FakeRefundApi())
    assert not ok
    assert "只有 paid" in msg


def test_refund_rejected_without_capture_evidence():
    order = _build_paid_order("refund-nocap", capture_id="CAP-1")
    order.capture_id = None
    _save(order)

    ok, msg = refund_order(order, refund_api=_FakeRefundApi())
    assert not ok
    assert "capture_id" in msg, "没有捕获证据就不能退款（凭空退款）"


@pytest.mark.asyncio
async def test_refund_api_cross_session_is_403_and_audited():
    """跨会话退款 = 越权资金操作：403 + order_ownership_violation 审计。"""
    from app.api.orders import refund_existing_order
    from fastapi import HTTPException

    order = _build_paid_order("refund-owner")

    with pytest.raises(HTTPException) as exc:
        await refund_existing_order(order.order_id, session_id="attacker-session")
    assert exc.value.status_code == 403

    entries = get_audit_logger().get_session_timeline("refund-owner")
    violations = [e for e in entries if e.event == "order_ownership_violation"]
    assert len(violations) == 1
    assert violations[0].data["claimed_session_id"] == "attacker-session"
    assert violations[0].data["actual_session_id"] == "refund-owner"
    # 受害者订单未被改动
    assert get_order_record(order.order_id).status == OrderStatus.PAID
