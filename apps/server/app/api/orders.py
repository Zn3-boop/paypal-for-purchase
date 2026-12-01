"""订单档案 API（H2/H3 模块）。

Endpoints（H2 四个就够 + 退款）：
  - GET  /api/v1/orders?session_id=...   → 档案页列表
  - GET  /api/v1/orders/{order_id}       → 详情（状态 + 金额 + 商品快照 + 关联审计事件）
  - GET  /api/v1/orders/{order_id}/status→ 轻量轮询（状态 + 转移轨迹；?reconcile=true 加一次远端探测）
  - POST /api/v1/orders/{order_id}/cancel→ 取消订单（paid 之前可取消）
  - POST /api/v1/orders/{order_id}/refund→ 退款（paid 之后开放；逆向资金流，README 只展示不宣传）

H4 提示（批 3）：order_id 查询接口设计成可独立调用，自然语言查单（query_order）
直接复用 GET /orders/{order_id}/status，Agent 无需关心状态机内部。

远端探测为什么放在 status 且默认关闭：PayPal 查单有速率限制，4s 轮询会打爆配额；
所以 reconcile 是**按需触发**（用户点「核对支付状态」），并且只读——远端 COMPLETED 但本地
仍 paying 时，唯一能落 paid 的路径仍是回跳 capture + 金额守卫，查单接口绝不顺带扣款。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.services.group_purchase.audit_log import get_audit_logger, log_ownership_violation
from app.services.group_purchase.order_query import answer_order_query, is_order_query
from app.services.group_purchase.order_lifecycle import (
    OrderStatus,
    backfill_capture_from_remote,
    cancel_order,
    get_order_record,
    list_order_records,
    probe_remote_state,
    refund_order,
)

router = APIRouter(prefix="/orders", tags=["orders"])


@router.get("")
async def list_orders(session_id: str = Query(..., description="按会话过滤订单档案")):
    """订单档案列表（H3 档案页数据源）；session_id 必填。"""
    records = list_order_records(session_id=session_id)
    return {
        "orders": [r.brief() for r in records],
        "count": len(records),
    }


class OrderQueryRequest(BaseModel):
    text: str


@router.post("/query")
async def query_orders(payload: OrderQueryRequest, session_id: str = Query(...)):
    """H4 自然语言查单：只读；session_id 由服务端/Agent 注入，强制本会话归属。

    请求体只接受自然语言 `text`（不接受 order_id 越权参数）；显式单号也必须属于该会话。
    """
    result = answer_order_query(session_id, payload.text)
    result["intent"] = "query_order" if is_order_query(payload.text) else "unknown"
    return result


@router.get("/{order_id}")
async def get_order_detail(order_id: str, session_id: str = Query(...)):
    """订单详情：状态 + 金额 + 商品快照 + 关联审计事件。"""
    order = get_order_record(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单不存在：{order_id}")
    if order.session_id != session_id:
        raise HTTPException(status_code=403, detail="无权访问该订单")

    detail = order.to_dict()

    # 关联该订单的审计事件：order_status_changed，或 data.order_id 指向本订单
    try:
        logs = get_audit_logger().get_session_timeline(order.session_id)
        related = [
            entry.to_dict()
            for entry in logs
            if entry.event == "order_status_changed"
            or str(entry.data.get("order_id", "")) == order.order_id
        ]
        related.sort(key=lambda e: e.get("timestamp", ""))
        detail["audit_events"] = related
        detail["audit_count"] = len(related)
    except Exception as exc:  # pragma: no cover - 审计查询失败不阻断详情
        detail["audit_events"] = []
        detail["audit_error"] = str(exc)

    return detail


@router.get("/{order_id}/status")
async def get_order_status(
    order_id: str,
    session_id: str = Query(...),
    reconcile: bool = Query(
        False, description="按需向 PayPal 查询远端状态（只观测，不迁移本地状态）"
    ),
):
    """轻量轮询：status + updated_at + 转移轨迹（H4 自然语言查单直接复用）。

    `reconcile=true` 才做一次远端探测：用于「我明明付了钱为什么还显示 paying」的
    人工核对。探测结果只进响应与审计（remote_order_probe / remote_probe_failed），
    绝不在这里 capture 或改状态 —— 支付事实的唯一入口仍是回跳 capture + 金额守卫。
    """
    order = get_order_record(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单不存在：{order_id}")
    if order.session_id != session_id:
        raise HTTPException(status_code=403, detail="无权访问该订单")
    result = {
        "order_id": order.order_id,
        "session_id": order.session_id,
        "status": order.status.value,
        "total": order.total,
        "currency": order.currency,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
        "cancelled_reason": order.cancelled_reason,
        "transitions": order.transitions,
        # 支付窗口截止时间（paying 阶段才有值；过期判定由服务层惰性完成）
        "expires_at": order.expires_at,
        # 逆向资金流（退款）可见字段
        "refunded_amount": order.refunded_amount,
        "refund_id": order.refund_id,
        "refunded_at": order.refunded_at,
        "capture_id": order.capture_id,
    }
    if reconcile:
        try:
            result["remote"] = probe_remote_state(order)
        except Exception as exc:  # pragma: no cover - 探测异常不影响轮询本身
            result["remote"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return result


class RefundRequest(BaseModel):
    """退款请求体：amount=None 表示退剩余可退全额（全额退款）。"""

    amount: float | None = Field(
        default=None,
        description="退款金额（部分退款用）；留空表示退完剩余可退金额",
        gt=0,
    )
    reason: str = Field(default="", max_length=500, description="退款原因（写入审计）")


@router.post("/{order_id}/refund")
async def refund_existing_order(
    order_id: str,
    session_id: str = Query(...),
    payload: RefundRequest | None = None,
):
    """退款订单：仅 paid 之后开放（README 明确只在 paid 之后展示退款按钮）。

    幂等：已 refunded / refund_pending 的订单重复退款 → 直接返回成功 + idempotent=True，
    **不再调用 PayPal 退款 API**（防重复退款）。
    cancelled ≠ 已付款退款：未付款的取消语义与退款不同，状态机也不允许
    paid → cancelled（否则审计/对账分不清「没付钱取消」和「付完钱退款」）。
    """
    order = get_order_record(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单不存在：{order_id}")
    if order.session_id != session_id:
        # 跨会话退款 = 越权资金操作，按归属冲突留痕（写在订单真实归属的会话上）
        log_ownership_violation(
            session_id=order.session_id,
            user_id=order.user_id,
            actor="user",
            order_id=order.order_id,
            claimed_session_id=session_id,
            actual_session_id=order.session_id,
            surface="orders_refund_api",
        )
        raise HTTPException(status_code=403, detail="无权操作该订单")

    if order.status == OrderStatus.REFUNDED:
        return {
            "ok": True,
            "order_id": order.order_id,
            "status": order.status.value,
            "refunded_amount": order.refunded_amount,
            "refund_id": order.refund_id,
            "idempotent": True,
            "message": "订单已全额退款（幂等返回，不重复调用退款 API）",
        }
    if order.status == OrderStatus.REFUND_PENDING:
        return {
            "ok": True,
            "order_id": order.order_id,
            "status": order.status.value,
            "refunded_amount": order.refunded_amount,
            "refund_id": order.refund_id,
            "idempotent": True,
            "message": "退款已在处理中（refund_pending），不重复提交",
        }
    if order.status != OrderStatus.PAID:
        raise HTTPException(
            status_code=409,
            detail=(
                f"拒绝退款:订单状态为 {order.status.value}，只有 paid 订单可退款"
                "（未付款的取消是 cancelled，语义与退款不同）"
            ),
        )

    amount = payload.amount if payload is not None else None
    reason = payload.reason if payload is not None else ""
    ok, msg = refund_order(
        order,
        amount=amount,
        actor="user",
        reason=reason,
    )
    return {
        "ok": ok,
        "order_id": order.order_id,
        "status": order.status.value,
        "refunded_amount": order.refunded_amount,
        "refund_id": order.refund_id,
        "message": msg,
    }


@router.post("/{order_id}/capture/reconcile")
async def reconcile_order_capture(
    order_id: str,
    session_id: str = Query(...),
):
    """回填已付订单缺失的 capture 证据（历史订单补偿，幂等）。

    场景：`attach_capture` 上线（b069853）之前付款的订单只有 status=paid、capture_id=None，
    退款守卫会正确 fail-closed 拒绝。这里向 PayPal 查一次权威 capture（用订单上服务端写入的
    paypal_token），确认远端 COMPLETED 才把 capture_id / 实扣金额补到本地 —— 绝不凭空造证据。
    跨会话访问按归属校验拒（403），与其他资金入口一致。
    """
    order = get_order_record(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单不存在：{order_id}")
    if order.session_id != session_id:
        from app.services.group_purchase.audit_log import log_ownership_violation

        log_ownership_violation(
            session_id=order.session_id,
            user_id=order.user_id,
            actor="user",
            order_id=order.order_id,
            claimed_session_id=session_id,
            actual_session_id=order.session_id,
            surface="orders_capture_reconcile_api",
        )
        raise HTTPException(status_code=403, detail="无权操作该订单")

    ok, msg = backfill_capture_from_remote(order)
    return {
        "ok": ok,
        "order_id": order.order_id,
        "status": order.status.value,
        "capture_id": order.capture_id,
        "captured_amount": order.captured_amount,
        "message": msg,
    }


@router.post("/{order_id}/cancel")
async def cancel_existing_order(
    order_id: str,
    session_id: str = Query(...),
    reason: str = "用户取消",
):
    """取消订单：仅 draft / confirmed / paying 可取消；paid 之后拒绝。"""
    order = get_order_record(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单不存在：{order_id}")
    if order.session_id != session_id:
        raise HTTPException(status_code=403, detail="无权操作该订单")

    if order.status == OrderStatus.PAID:
        raise HTTPException(status_code=409, detail="订单已支付，无法取消")
    if order.status == OrderStatus.EXPIRED:
        raise HTTPException(
            status_code=409,
            detail="订单已超时过期（expired），不可取消；若随后收到支付成功回跳，将以支付事实为准转为 paid",
        )
    if order.status == OrderStatus.CANCELLED:
        return {
            "ok": True,
            "order_id": order.order_id,
            "status": "cancelled",
            "idempotent": True,
            "message": "订单已处于取消状态",
        }

    ok, msg = cancel_order(order, actor="user", reason=reason)
    return {
        "ok": ok,
        "order_id": order.order_id,
        "status": order.status.value,
        "message": msg,
    }