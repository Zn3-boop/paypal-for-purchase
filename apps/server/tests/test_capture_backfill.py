"""已付订单缺 capture 证据的远端回填（历史订单补偿）测试。

背景：`attach_capture` 上线（b069853）之前付款的订单只有 status=paid、capture_id=None，
退款守卫会正确 fail-closed 拒绝。回填的唯一合法途径是查 PayPal 权威 capture
（`GET /v2/checkout/orders/{token}` → purchase_units[].payments.captures[0]），
确认远端 COMPLETED 才写本地 —— 绝不凭空造证据。全部离线，用 fake 网关注入 PayPal 响应。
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
    _extract_remote_capture,
    _save,
    attach_paypal_token,
    backfill_capture_from_remote,
    begin_payment,
    confirm_order,
    create_order_record,
    get_order_record,
)


def _paypal_order_payload(capture_id: str | None, *, amount: str = "69.99", status: str = "COMPLETED") -> dict[str, Any]:
    """构造 PayPal GET order 返回形态（captures 挂在 purchase_units[0].payments 下）。"""
    captures: list[dict[str, Any]] = []
    if capture_id is not None:
        captures = [{"id": capture_id, "amount": {"value": amount, "currency_code": "USD"}}]
    return {
        "id": "TOKEN-LEGACY",
        "status": status,
        "purchase_units": [{"payments": {"captures": captures}}],
    }


class _FakeGateway:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[str] = []

    def get_order(self, order_id: str) -> dict[str, Any]:
        self.calls.append(order_id)
        return self.payload


def _build_legacy_paid_order(session_id: str):
    """复刻线上 ord_5c15e55b：paid 但 capture_id=None（capture 证据没落到订单上），token 仍在。"""
    order = create_order_record(
        session_id=session_id,
        user_id="demo-user",
        total=69.99,
        items=[{"id": "sku-1", "name": "Headset", "quantity": 1, "unit_price": 69.99}],
    )
    log_review_confirmation(
        session_id=session_id,
        user_id="demo-user",
        actor="user",
        final_items=order.items,
        final_total=69.99,
        risks_acknowledged=True,
        order_id=order.order_id,
    )
    confirm_order(order, actor="user")
    begin_payment(order, actor="system")
    attach_paypal_token(order, "TOKEN-LEGACY")
    order.status = OrderStatus.PAID  # 旧回调直接落 paid，没调 attach_capture
    _save(order)
    return order


def test_extract_remote_capture_parses_first_capture():
    cid, amount = _extract_remote_capture(_paypal_order_payload("CAP-XYZ", amount="12.34"))
    assert cid == "CAP-XYZ"
    assert amount == 12.34


def test_extract_remote_capture_returns_empty_when_no_captures():
    cid, amount = _extract_remote_capture(_paypal_order_payload(None))
    assert cid == ""
    assert amount is None


def test_backfill_succeeds_and_persists(monkeypatch):
    order = _build_legacy_paid_order("backfill-ok")
    gw = _FakeGateway(_paypal_order_payload("CAP-BACKFILL", amount="69.99"))
    monkeypatch.setattr("app.services.paypal_gateway.get_paypal_gateway", lambda: gw)

    ok, msg = backfill_capture_from_remote(order)

    assert ok, msg
    assert "CAP-BACKFILL" in msg
    assert order.capture_id == "CAP-BACKFILL"
    assert order.captured_amount == 69.99
    assert get_order_record(order.order_id).capture_id == "CAP-BACKFILL"
    assert gw.calls == ["TOKEN-LEGACY"]


def test_backfill_is_idempotent_when_capture_present(monkeypatch):
    order = _build_legacy_paid_order("backfill-idem")
    order.capture_id = "CAP-ALREADY"
    _save(order)
    gw = _FakeGateway(_paypal_order_payload("CAP-OTHER"))
    monkeypatch.setattr("app.services.paypal_gateway.get_paypal_gateway", lambda: gw)

    ok, msg = backfill_capture_from_remote(order)

    assert not ok
    assert "已有 capture_id" in msg
    assert order.capture_id == "CAP-ALREADY", "已补过不得被覆盖"
    assert gw.calls == [], "无需回填就不该打 PayPal"


def test_backfill_refuses_non_paid(monkeypatch):
    order = create_order_record(
        session_id="backfill-unpaid",
        user_id="demo-user",
        total=10.0,
        items=[{"id": "sku", "quantity": 1, "unit_price": 10.0}],
    )
    attach_paypal_token(order, "T")
    gw = _FakeGateway(_paypal_order_payload("CAP-X"))
    monkeypatch.setattr("app.services.paypal_gateway.get_paypal_gateway", lambda: gw)

    ok, msg = backfill_capture_from_remote(order)
    assert not ok and "paid" in msg
    assert gw.calls == []


def test_backfill_refuses_without_token(monkeypatch):
    order = _build_legacy_paid_order("backfill-notoken")
    order.paypal_token = None
    _save(order)
    gw = _FakeGateway(_paypal_order_payload("CAP-X"))
    monkeypatch.setattr("app.services.paypal_gateway.get_paypal_gateway", lambda: gw)

    ok, msg = backfill_capture_from_remote(order)
    assert not ok and "paypal_token" in msg
    assert gw.calls == []


def test_backfill_refuses_when_remote_not_completed(monkeypatch):
    order = _build_legacy_paid_order("backfill-notcomplete")
    gw = _FakeGateway(_paypal_order_payload("CAP-X", status="APPROVED"))
    monkeypatch.setattr("app.services.paypal_gateway.get_paypal_gateway", lambda: gw)

    ok, msg = backfill_capture_from_remote(order)
    assert not ok
    assert "APPROVED" in msg
    assert order.capture_id is None, "远端未确认捕获完成，绝不补录"


def test_backfill_refuses_when_completed_but_no_capture_detail(monkeypatch):
    order = _build_legacy_paid_order("backfill-nodetail")
    gw = _FakeGateway({"id": "TOKEN-LEGACY", "status": "COMPLETED", "purchase_units": []})
    monkeypatch.setattr("app.services.paypal_gateway.get_paypal_gateway", lambda: gw)

    ok, msg = backfill_capture_from_remote(order)
    assert not ok
    assert "capture_id" in msg
    assert order.capture_id is None


@pytest.mark.asyncio
async def test_reconcile_endpoint_backfills_and_cross_session_is_403(monkeypatch):
    from fastapi import HTTPException

    from app.api.orders import reconcile_order_capture

    order = _build_legacy_paid_order("reconcile-owner")
    gw = _FakeGateway(_paypal_order_payload("CAP-API"))
    monkeypatch.setattr("app.services.paypal_gateway.get_paypal_gateway", lambda: gw)

    with pytest.raises(HTTPException) as exc:
        await reconcile_order_capture(order.order_id, session_id="attacker-session")
    assert exc.value.status_code == 403
    violations = [
        e
        for e in get_audit_logger().get_session_timeline("reconcile-owner")
        if e.event == "order_ownership_violation"
    ]
    assert len(violations) == 1
    assert violations[0].data["surface"] == "orders_capture_reconcile_api"

    res = await reconcile_order_capture(order.order_id, session_id="reconcile-owner")
    assert res["ok"] is True
    assert res["capture_id"] == "CAP-API"
    assert get_order_record(order.order_id).capture_id == "CAP-API"

    # 回填本身留痕：capture_backfilled 出现在时间轴，与之前的 order_ownership_violation 形成对照。
    backfills = [
        e
        for e in get_audit_logger().get_session_timeline("reconcile-owner")
        if e.event == "capture_backfilled"
    ]
    assert len(backfills) == 1
    assert backfills[0].data["order_id"] == order.order_id
    assert backfills[0].data["capture_id"] == "CAP-API"
    assert backfills[0].data["captured_amount"] == 69.99
