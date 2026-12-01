"""PayPal 回跳：归属校验 + 重复回调幂等的集成测试。

两类真实事故：
  1. **跨会话认领**：A 把回跳链接（token + 自己 session_id）转给 B，B 用自己的
     session_id 回跳 —— 不校验的话支付会落在 B 的会话上（张冠李戴）；
  2. **重复回跳**：浏览器刷新 / 用户重复点击 → 不能重复 capture、不能重复记审计。
"""
from __future__ import annotations

from typing import Any

import pytest

from app.api.paypal_callback import _PENDING_ORDERS, paypal_callback
from app.services.group_purchase.audit_log import (
    get_audit_logger,
    log_review_confirmation,
)
from app.services.group_purchase.order_lifecycle import (
    OrderStatus,
    _save,
    attach_paypal_token,
    begin_payment,
    confirm_order,
    create_order_record,
    get_order_record,
)


class _FakeRequest:
    def __init__(self, accept: str = "application/json") -> None:
        self.headers = {"accept": accept}


class _FakeGateway:
    def __init__(self, amount: float = 100.0) -> None:
        self.amount = amount
        self.capture_calls: list[str] = []

    def capture_order(self, order_id: str) -> dict[str, Any]:
        self.capture_calls.append(order_id)
        return {
            "id": order_id,
            "status": "COMPLETED",
            "amount": self.amount,
            "capture_id": "CAP-1",
            "seller_protection": "ELIGIBLE",
        }


def _build_paying_order(session_id: str, total: float = 100.0):
    order = create_order_record(
        session_id=session_id,
        user_id="demo-user",
        total=total,
        items=[{"id": "sku", "name": "Water", "quantity": 1, "unit_price": total}],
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
    attach_paypal_token(order, f"TOKEN-{order.order_id}")
    return order, f"TOKEN-{order.order_id}"


@pytest.mark.asyncio
async def test_cross_session_callback_is_rejected_before_capture(monkeypatch):
    """别人的回跳链接 + 自己的 session_id → 409，且**绝不 capture**。"""
    session_id = "owner-session"
    order, token = _build_paying_order(session_id)
    _PENDING_ORDERS[token] = {
        "session_id": session_id,
        "order_session_id": session_id,
        "local_order_id": order.order_id,
    }

    gateway = _FakeGateway()
    import app.api.paypal_callback as cb

    monkeypatch.setattr(cb, "get_paypal_gateway", lambda: gateway)

    with pytest.raises(Exception) as exc:
        await paypal_callback(
            request=_FakeRequest(),
            token=token,
            PayerID="PAYER-X",
            session_id="attacker-session",
        )
    from fastapi import HTTPException

    assert isinstance(exc.value, HTTPException)
    assert exc.value.status_code == 409
    assert gateway.capture_calls == [], "归属校验失败时绝不能替别人的订单扣款"

    # 受害者会话留下归属冲突证据，攻击者会话什么都不留
    entries = get_audit_logger().get_session_timeline(session_id)
    violations = [e for e in entries if e.event == "order_ownership_violation"]
    assert len(violations) == 1
    assert violations[0].data["claimed_session_id"] == "attacker-session"
    assert violations[0].data["actual_session_id"] == session_id
    assert get_order_record(order.order_id).status == OrderStatus.PAYING

    pc = [
        e
        for e in entries
        if e.event == "payment_completed" and e.data.get("order_id") == order.order_id
    ]
    assert pc == [], "未支付的订单不该有任何支付完成审计"


@pytest.mark.asyncio
async def test_duplicate_callback_is_side_effect_free(monkeypatch):
    """重复回跳：只 capture 一次、只写一条 payment_completed、状态只迁移一次。"""
    session_id = "dup-session"
    order, token = _build_paying_order(session_id)
    _PENDING_ORDERS[token] = {
        "session_id": session_id,
        "order_session_id": session_id,
        "local_order_id": order.order_id,
    }

    gateway = _FakeGateway()
    import app.api.paypal_callback as cb

    monkeypatch.setattr(cb, "get_paypal_gateway", lambda: gateway)

    first = await paypal_callback(
        request=_FakeRequest(), token=token, PayerID="P1", session_id=session_id
    )
    second = await paypal_callback(
        request=_FakeRequest(), token=token, PayerID="P1", session_id=session_id
    )

    assert first.get("success") is True, first
    assert second.get("success") is True, second
    assert second.get("idempotent") is True, "重复回跳应显式返回幂等标记"
    assert len(gateway.capture_calls) == 1, "重复回跳不得重复 capture（重复扣款）"
    assert get_order_record(order.order_id).status == OrderStatus.PAID

    entries = get_audit_logger().get_session_timeline(session_id)
    pc = [
        e
        for e in entries
        if e.event == "payment_completed" and e.data.get("order_id") == order.order_id
    ]
    assert len(pc) == 1, f"payment_completed 必须只写 1 条，实际 {len(pc)}"
    status_changes = [
        e
        for e in entries
        if e.event == "order_status_changed"
        and e.data.get("order_id") == order.order_id
        and e.data.get("to_status") == "paid"
    ]
    assert len(status_changes) == 1
