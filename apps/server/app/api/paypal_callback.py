"""PayPal Callback Endpoints for G3 Complete Payment Flow.

PayPal 沙盒流程闭环：
1. 创建订单 -> 返回 approval_url
2. 用户点击 approval_url -> PayPal 批准页面
3. User approves -> PayPal redirects to return_url with token
4. Backend captures order -> status COMPLETED
5. Redirect to frontend with success

Endpoints:
- POST /api/v1/paypal/create_order -> 创建并返回 approval_url
- GET  /api/v1/paypal/callback?token={token}&PayerID={payer_id} -> 处理 PayPal 回调，捕获订单
- GET  /api/v1/paypal/cancel -> 处理用户取消

关键设计（2026-10-31 修复）：
  - session_id 透传：PayPal 回跳只会带回 token/PayerID，不会带业务字段。
    create_order 时把 session_id 拼进 return_url，同时落一份进程内 order_id 映射，
    回调侧双路兜底读取，避免审计链路断在 session_id=None。
  - 审计落地：capture 成功后写 payment_completed 审计事件（此前该函数无调用点，
    种子脚本承诺的审计记录永远不会出现）。
  - 浏览器跳转：Accept 含 text/html 时返回 302 到前端落地页；脚本/curl 调用
    仍返回原 JSON，两种用法互不影响。

P0 HITL 修复 2026-10-31：create_order 不信任前端传入的 amount，强制使用 session 购物车总价。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app.core.config import get_settings
from app.services.paypal_gateway import get_paypal_gateway
from app.services.paypal_pending_store import get_pending_store
from app.services.group_purchase.session_state import get_session, update_session

router = APIRouter(prefix="/paypal", tags=["paypal"])
logger = logging.getLogger(__name__)

# order_id -> 业务上下文（进程内 + JSONL 落盘，带 TTL）
# PayPal 回跳只带 token，业务侧的 session_id / user_email 靠这张表还原。
# 为什么必须落盘：--reload / 崩溃会清空进程内 dict，回跳 URL 只带 token 时
# 只能靠 session.order_id 反查（用户已开始新会话就会丢失）。
# TTL 默认 1h（PENDING_ORDER_TTL_SECONDS）：支付窗口 30m，覆盖「走到一半离开」。
# 生产化替换点：Redis `SET pending:{token} <json> EX 3600`，MutableMapping 接口不变。
_PENDING_ORDERS = get_pending_store()
try:  # 启动时清一次过期上下文；TTL 内的保留（用户可能还在支付流程里）
    _PENDING_ORDERS.prune_expired()
except Exception as exc:  # pragma: no cover - 清理失败不影响启动
    logger.warning("pending order store prune failed: %s", exc)

class CreateOrderRequest(BaseModel):
    amount: float  # 兼容旧客户端，不再信任该字段
    session_id: str
    user_email: str
    item_name: str = "ECV Group Purchase"


class CreateOrderResponse(BaseModel):
    order_id: str
    approval_url: str
    status: str
    message: str = "请前往 PayPal 批准订单"
    idempotent: bool = False


def _with_session(base_url: str, session_id: str) -> str:
    """把 session_id 拼进回跳 URL 的 query，让 PayPal 原样带回。"""
    if not session_id:
        return base_url
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}{urlencode({'session_id': session_id})}"


def _frontend_base() -> str:
    return (get_settings().frontend_base_url or "http://localhost:3000").rstrip("/")


# 浏览器真实 origin（含端口）。为什么要记：dev 前端跑在 **3000**（apps/web/package.json:
# `vite --port 3000`），只要 .env 的 FRONTEND_BASE_URL 写成别的端口（例如 5173），
# PayPal 登录后 302 就会落到一个没人监听的端口 —— 浏览器只显示「无法打开页面」。
# 所以回跳落地优先用「下单时浏览器打过来的 origin」，配置只是兜底。
_FRONTEND_ORIGINS: dict[str, str] = {}


def remember_frontend_origin(session_id: str, request: Request) -> None:
    """记录该会话的浏览器 origin（Origin 头优先，退回 Referer）。"""
    if not session_id:
        return
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        referer = (request.headers.get("referer") or "").strip()
        if referer:
            from urllib.parse import urlsplit

            parts = urlsplit(referer)
            if parts.scheme and parts.netloc:
                origin = f"{parts.scheme}://{parts.netloc}"
    if origin:
        _FRONTEND_ORIGINS[session_id] = origin.rstrip("/")


def _frontend_for(session_id: str) -> str:
    """回跳落地地址：浏览器真实 origin > 配置的 FRONTEND_BASE_URL。"""
    return _FRONTEND_ORIGINS.get(session_id or "") or _frontend_base()


def _wants_html(request: Request) -> bool:
    """浏览器（Accept 含 text/html）需要 302 跳转；脚本调用保持 JSON。"""
    return "text/html" in (request.headers.get("accept") or "").lower()


def _log_payment_completed(
    *, order_id: str, session_id: str, user_id: str, amount: float
) -> None:
    """写 payment_completed 审计事件（失败不阻断支付主链路）。

    幂等：同一订单已存在 payment_completed 时不重复写。这是「至少一次送达」语义
    （浏览器可能重复回跳 / 用户刷新）下的应用层去重；生产化时同一约束下沉为
    数据库唯一索引（session_id + event + order_id）。
    """
    try:
        from app.services.group_purchase.audit_log import (
            get_audit_logger,
            log_payment_completion,
        )

        if get_audit_logger().has_event(session_id, "payment_completed", order_id=order_id):
            logger.info(
                "idempotent: payment_completed already logged for order %s, skip",
                order_id,
            )
            return

        log_payment_completion(
            session_id=session_id or "unknown",
            user_id=user_id or "demo-user",
            actor="paypal_callback",
            order_id=order_id,
            payment_method="paypal_sandbox",
            final_total=float(amount),
            split_details=[],
        )
        logger.info(
            "audit payment_completed written: order_id=%s session_id=%s user=%s amount=%.2f",
            order_id, session_id, user_id, amount,
        )
    except Exception as exc:  # pragma: no cover - 审计失败不阻断支付
        logger.warning("audit payment_completed failed: %s", exc)


def _extract_budget_limit(session) -> float | None:
    """从会话约束中提取组合总价上限（无 total 硬预算返回 None）。

    D2 主门依据：支付前必须显式 check_budget，预算超限不允许创建 PayPal 订单。
    只认 scope="total"：单件预算（per_item）约束每件单价，拿它当总价门槛会把
    「单件 ≤ $240 × 32 双」判成超支并挡住支付（2026-11-13 实测）。
    """
    from app.services.group_purchase.constraints import total_budget_cap

    return total_budget_cap(getattr(session, "constraints", None))


def _get_or_create_order(session, user_id: str, total: float, items: list[dict]):
    """复用会话进行中的订单；不存在则创建新的 draft 订单记录（H1 接入）。

    复用范围只覆盖未终结状态（draft / confirmed / paying）：
      - 已取消（cancelled）的订单允许重新建单，否则用户取消后永远无法再次支付
        （session.order_id 会一直指向那条终态订单，后续 create_order 直接被 409 拒绝）。
      - 已过期（expired）的订单同样允许重新建单：支付窗口已过，需要新的订单号；
        旧单保留在订单档案里，作为「这一单确实过期了」的证据。
      - 已支付（paid）的订单仍复用，由调用方返回 409 阻止重复支付（防重复扣款）。
    """
    from app.services.group_purchase.order_lifecycle import (
        create_order_record,
        get_order_record,
        OrderStatus,
    )

    if session.order_id:
        existing = get_order_record(session.order_id)
        if existing is not None and existing.status not in (
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
        ):
            return existing

    plan_id = None
    if getattr(session, "selected_plan", None) is not None:
        plan_id = getattr(session.selected_plan, "plan_id", None)
    order = create_order_record(
        session_id=session.session_id,
        user_id=user_id,
        total=total,
        items=items,
        plan_id=plan_id,
    )

    # 新建订单立即回挂会话，避免重试时反复建单（例如预算守卫拦截后用户反复点击）。
    try:
        session.order_id = order.order_id
        session.order_status = order.status.value
        update_session(session)
    except Exception as exc:  # pragma: no cover - 回挂失败不影响建单
        logger.warning("session order link failed: %s", exc)

    return order


async def _enforce_offer_recheck(
    req: CreateOrderRequest,
    settings,
    cart_items: list[Any],
    cart_total: float,
) -> None:
    """P1-1 支付前 offer 实时回源校验（在预算主门之后、建 PayPal 订单之前）。

    为什么在这里而不是检索时：检索时点的快照对未来支付时刻没有约束力，
    缺货/改价发生在「检索→支付」窗口里，唯一能把关的时机就是支付之前。

    语义（与 budget_violated 分开成独立审计事件，Q&A 可复算）：
      - 缺货/下架（availability != InStock）→ offer_unavailable + 拦截
      - 单件涨幅 > 阈值 或 整篮涨幅 > 阈值 → offer_price_changed + 拦截
      - 全部一致 → offer_revalidated + 放行（放行也要留痕：证明核对过）
      - 回源本身失败 → 默认 fail-closed 拦截（无法确认 ≠ 没涨价）；
        显式配 FAIL_OPEN 才放行（并把 fail_open 写进审计，供事后对账）
    """
    from app.services.channel3.offer_recheck import (
        REASON_PRICE_CHANGED,
        REASON_UNAVAILABLE,
        recheck_cart_items,
    )
    from app.services.group_purchase.audit_log import (
        log_offer_price_changed,
        log_offer_recheck_failed,
        log_offer_revalidated,
        log_offer_unavailable,
    )

    user_id = req.user_email or "demo-user"
    try:
        from app.services.channel3.client import get_channel3_client

        client = get_channel3_client()
        verdict = await recheck_cart_items(
            cart_items,
            fetch=client.lookup_product_offer,
            max_single_rise=settings.channel3_offer_recheck_max_single_rise,
            max_basket_rise=settings.channel3_offer_recheck_max_basket_rise,
        )
    except Exception as exc:  # 回源失败：网络 / 证书 / 超时
        fail_open = bool(settings.channel3_offer_recheck_fail_open)
        log_offer_recheck_failed(
            session_id=req.session_id,
            user_id=user_id,
            actor="paypal_callback",
            error=f"{type(exc).__name__}: {exc}",
            fail_open=fail_open,
            message=(
                "回源失败但已配置 FAIL_OPEN，继续按快照价创建 PayPal 订单"
                if fail_open
                else "回源失败，拦截支付（fail-closed）"
            ),
        )
        if not fail_open:
            raise HTTPException(
                status_code=400,
                detail={
                    "status": "offer_recheck_failed",
                    "message": (
                        "🚧 支付前校验失败：暂时无法确认商品最新价格/库存，"
                        "已拦截本次支付，避免按过期价格扣款。请稍后重试。"
                    ),
                },
            )
        logger.warning(
            "P1-1 offer recheck failed but FAIL_OPEN: session=%s", req.session_id
        )
        return

    if verdict.ok:
        log_offer_revalidated(
            session_id=req.session_id,
            user_id=user_id,
            actor="paypal_callback",
            item_count=len(verdict.items),
            snapshot_total=verdict.snapshot_total,
            live_total=verdict.live_total,
            items=[
                {
                    "id": s.id,
                    "name": s.name,
                    "snapshot_price": s.snapshot_price,
                    "live_price": s.live_price,
                    "availability": s.availability,
                }
                for s in verdict.items
            ],
        )
        logger.info("P1-1 offer recheck passed: session=%s", req.session_id)
        return

    if verdict.reason == REASON_UNAVAILABLE:
        blocked = [s for s in verdict.items if s.blocked]
        log_offer_unavailable(
            session_id=req.session_id,
            user_id=user_id,
            actor="paypal_callback",
            item_ids=[s.id for s in blocked],
            item_names=[s.name for s in blocked],
            cart_total=cart_total,
        )
        raise HTTPException(
            status_code=400,
            detail={"status": "offer_unavailable", "message": verdict.message},
        )

    # price_changed（含单件超阈值与整篮超阈值）：审计记全量变动，便于复算
    changes = [
        {
            "id": s.id,
            "name": s.name,
            "snapshot_price": s.snapshot_price,
            "live_price": s.live_price,
            "single_rise_pct": s.single_rise_pct,
        }
        for s in verdict.items
        if s.blocked or s.single_rise_pct is not None
    ]
    log_offer_price_changed(
        session_id=req.session_id,
        user_id=user_id,
        actor="paypal_callback",
        changes=changes,
        snapshot_total=verdict.snapshot_total,
        live_total=verdict.live_total,
        basket_rise_pct=verdict.basket_rise_pct,
        max_single_rise=settings.channel3_offer_recheck_max_single_rise,
        max_basket_rise=settings.channel3_offer_recheck_max_basket_rise,
        cart_total=cart_total,
    )
    raise HTTPException(
        status_code=400,
        detail={"status": "offer_price_changed", "message": verdict.message},
    )


@router.get("/cart/total", tags=["paypal"])
async def get_cart_total(session_id: str = Query(...)):
    """返回当前购物车总价（用于前端展示，不可用于创建订单）。"""
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    
    cart_items = session.cart_items or []
    total = sum(item.price * item.quantity for item in cart_items)
    
    return {
        "session_id": session_id,
        "items_count": len(cart_items),
        "total": round(total, 2),
        "currency": "USD"
    }


@router.post("/create_order", response_model=CreateOrderResponse)
async def create_order(req: CreateOrderRequest, request: Request):
    # 记下浏览器真实 origin：PayPal 回跳按它落地，避免端口写错导致白页。
    remember_frontend_origin(req.session_id, request)
    """创建 PayPal 订单并返回 approval_url（用户需在此批准）。

    P0 HITL 完整性修复：只使用 session 购物车计算总价，忽略前端传入的 amount。
    """
    try:
        settings = get_settings()

        # HITL 完整性：金额必须来自 session 购物车
        session = get_session(req.session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        
        cart_items = session.cart_items or []
        if not cart_items:
            raise HTTPException(
                status_code=400,
                detail="购物车为空，无法创建支付订单。请先添加商品。"
            )
        
        # 强制使用购物车总价，忽略前端传入的 amount
        cart_total = sum(item.price * item.quantity for item in cart_items)
        
        # 如果前端传了错误 amount，记录警告便于审计
        if abs(req.amount - cart_total) > 0.01:
            logger.warning(
                "HITL violation: frontend requested %.2f but cart total is %.2f. "
                "Using cart total (%.2f) for order creation. Session: %s",
                req.amount, cart_total, cart_total, req.session_id
            )

        # 记录购物车快照到待处理订单，供审计使用
        cart_snapshot = [
            {
                "id": item.id,
                "name": item.name,
                "price": item.price,
                "quantity": item.quantity,
                "category": item.category,
            }
            for item in cart_items
        ]
        
        # ============ H1 状态机 + D2 预算主门（在调用 PayPal API 之前） ============
        # 复用会话订单，否则创建 draft 订单记录
        from app.services.group_purchase.order_lifecycle import (
            OrderStatus,
            attach_paypal_token,
            begin_payment,
            cancel_order,
            confirm_order,
            refresh_order_snapshot,
        )
        order = _get_or_create_order(
            session, req.user_email or "demo-user", cart_total, cart_snapshot
        )

        # 终态订单禁止再次发起支付（幂等/异常保护）
        if order.status == OrderStatus.PAID:
            raise HTTPException(status_code=409, detail="订单已支付，禁止重复创建支付订单")
        if order.status == OrderStatus.PAYING:
            # 幂等复用：同一会话正在支付中，重复点击“确认支付”不应再造一个 PayPal 订单。
            # 返回上一次的 approval_url（内存登记表里仍保留），前端可继续跳转批准。
            token = order.paypal_token or ""
            pending = _PENDING_ORDERS.get(token, {})
            if token and pending.get("approval_url"):
                return CreateOrderResponse(
                    order_id=token,
                    approval_url=pending["approval_url"],
                    status="CREATED",
                    message="订单已创建，请继续在 PayPal 页面完成批准（未新建 PayPal 订单）",
                    idempotent=True,
                )
            raise HTTPException(status_code=409, detail="支付已在进行中，请先完成当前 PayPal 批准或取消")

        # 订单进入 paying 前，以当前购物车刷新金额与快照
        if order.status in (OrderStatus.DRAFT, OrderStatus.CONFIRMED):
            refresh_order_snapshot(order, total=cart_total, items=cart_snapshot)

        # draft → confirmed：先写 review_confirmed 审计（HITL 信号），再按守卫转移
        # 守卫要求存在匹配该订单的 review_confirmed 事件——没有 review 记录进不了 paying。
        if order.status == OrderStatus.DRAFT:
            try:
                selected_plan_id = None
                if session.selected_plan is not None:
                    selected_plan_id = session.selected_plan.plan_id

                from app.services.group_purchase.audit_log import log_review_confirmation
                log_review_confirmation(
                    session_id=req.session_id,
                    user_id=req.user_email or "demo-user",
                    actor="user",
                    final_items=cart_snapshot,
                    final_total=cart_total,
                    split_preview=[],
                    risks_acknowledged=True,
                    order_id=order.order_id,
                    plan_id=selected_plan_id,
                )
                logger.info(
                    "audit review_confirmed written: order_id=%s plan_id=%s total=%.2f",
                    order.order_id, selected_plan_id, cart_total,
                )
            except Exception as audit_err:
                logger.warning("audit review_confirmed failed: %s", audit_err)

            ok, msg = confirm_order(order, actor="user")
            if not ok:
                raise HTTPException(status_code=409, detail=msg)

        # D2 主门：confirmed → paying 的转移守卫 = check_budget PASS。
        # 预算超限时不创建 PayPal 订单，直接走 J 兜底分支（budget_violated + fallback）。
        budget_limit = _extract_budget_limit(session)
        budget_check = None
        if budget_limit is not None:
            from app.services.group_purchase.budget_guardrail import check_budget
            budget_check = check_budget(cart_snapshot, budget_limit, allow_substitute=True)

            if not budget_check["ok"]:
                from app.services.group_purchase.audit_log import (
                    log_budget_violation,
                    log_fallback_trigger,
                )
                log_budget_violation(
                    session_id=req.session_id,
                    user_id=req.user_email or "demo-user",
                    actor="paypal_callback",
                    budget_limit=budget_limit,
                    actual_total=cart_total,
                    resolution=budget_check["resolution"],
                )
                log_fallback_trigger(
                    session_id=req.session_id,
                    user_id=req.user_email or "demo-user",
                    actor="paypal_callback",
                    reason=f"支付前预算守卫拦截:{cart_total:.2f} > {budget_limit:.2f}",
                    suggested_action=budget_check["resolution"],
                )
                raise HTTPException(
                    status_code=400,
                    detail={
                        "status": "budget_violated",
                        "message": f"🚨 预算守卫拦截支付：{budget_check['resolution']}",
                        "overage": budget_check["overage"],
                        "cart_total": cart_total,
                        "budget_limit": budget_limit,
                        "fallback": budget_check["resolution"],
                    },
                )

        # P1-1 支付前 offer 实时回源（预算主门之后、建 PayPal 订单之前）：
        # 快照价是「检索时点」的事实，缺货/改价发生在「检索→支付」窗口里没有兜底。
        # 开启配置后，对 Channel3 商品按 offer_url 回源一次；缺货/价差超阈值即拦截。
        # 回源失败默认 fail-closed（无法确认 ≠ 没涨价）。
        if settings.channel3_offer_recheck_enabled:
            await _enforce_offer_recheck(req, settings, cart_items, cart_total)

        # confirmed → paying：守卫 = check_budget PASS（budget_check=None 表示未设硬预算→放行）
        ok, msg = begin_payment(order, actor="system", budget_check=budget_check)
        if not ok:
            raise HTTPException(status_code=409, detail=msg)

        # ============ 调用 PayPal API（预算已 PASS） ============
        gateway = get_paypal_gateway()
        return_url = _with_session(settings.paypal_return_url, req.session_id)
        cancel_url = _with_session(settings.paypal_cancel_url, req.session_id)
        try:
            result = gateway.create_order(
                cart_total, req.item_name, return_url=return_url, cancel_url=cancel_url
            )
        except Exception as exc:
            # 网关失败必须回滚状态机：否则订单停在 paying 且没有 token，
            # 用户重试只会拿到 409「支付已在进行中」，整条支付链路卡死。
            cancel_order(
                order,
                actor="paypal_callback",
                reason=f"PayPal 创建订单失败:{exc}",
            )
            logger.error(
                "PayPal create_order failed, order %s rolled back to cancelled: %s",
                order.order_id, exc,
            )
            raise HTTPException(status_code=502, detail=f"PayPal 创建订单失败：{exc}")

        # 绑定网关令牌 + 登记待处理订单（带业务订单号，回调侧还原）
        attach_paypal_token(order, result["order_id"])
        _PENDING_ORDERS[result["order_id"]] = {
            "session_id": req.session_id,
            # 归属校验用：订单真实归属的会话（回跳 URL 里的 session_id 是「声称者」）
            "order_session_id": order.session_id,
            "business_order_id": order.order_id,
            "user_email": req.user_email,
            "item_name": req.item_name,
            "amount": cart_total,
            "cart_snapshot": cart_snapshot,
            "local_order_id": order.order_id,
            "approval_url": result["approval_url"],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        logger.info(
            "PayPal order created: order_id=%s business_order=%s cart_total=%.2f items=%d session_id=%s",
            result["order_id"], order.order_id, cart_total, len(cart_items), req.session_id,
        )

        return CreateOrderResponse(
            order_id=result["order_id"],
            approval_url=result["approval_url"],
            status=result["status"],
            message="订单已创建，请批准"
        )
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Create order failed: %s", e)
        raise HTTPException(status_code=500, detail=f"创建订单失败：{e}")


@router.get("/callback")
async def paypal_callback(
    request: Request,
    token: str = Query(..., description="PayPal 返回的支付令牌"),
    PayerID: Optional[str] = Query(None, description="PayPal 买家 ID"),
    session_id: Optional[str] = Query(None, description="ECV 会话 ID（用于审计）"),
    flow: Optional[str] = Query(None, description="支付业务类型：个人支付 / 团购"),
):
    """共用 PayPal 回跳入口；按创建订单时登记的业务类型分派。"""
    ctx = _PENDING_ORDERS.get(token, {})
    if flow == "payment" or ctx.get("flow") == "payment":
        from app.api.payment import complete_payer_return

        try:
            result = await complete_payer_return(session_id=session_id or "", token=token)
        except Exception as exc:  # pragma: no cover - 捕获失败不应把浏览器留在 500 白页
            # 「PayPal 登录后无法打开页面」的历史成因之一：捕获阶段抛错时 FastAPI 直接回
            # 500 JSON/纯文本，浏览器看到的就是一堵打不开的墙。这里统一 302 回前端落地页
            # 并带上 status=error，让用户看到可读的失败说明（前端 /payment/review 会渲染）。
            logger.exception("agentic paypal callback failed: %s", exc)
            if _wants_html(request):
                query = urlencode({
                    "tab": "shop",
                    "session_id": session_id or "",
                    "payment_status": "error",
                    "reason": str(exc)[:160],
                })
                return RedirectResponse(f"{_frontend_for(session_id or "")}/?{query}", status_code=302)
            raise
        if _wants_html(request):
            query = urlencode({
                "tab": "orders",
                "payment_status": result.payment.get("status", ""),
                "paypal_token": token,
            })
            return RedirectResponse(f"{_frontend_for(session_id or "")}/?{query}", status_code=302)
        return result

    # 团购回跳：捕获订单并推进状态机 paying → paid。
    # D2 副门校验捕获金额；paid 订单重复回跳不重复 capture / 审计。

    session_id = session_id or ctx.get("session_id") or ""
    local_order_id = ctx.get("local_order_id") or ""

    try:
        from app.services.group_purchase.order_lifecycle import (
            OrderStatus,
            attach_capture,
            cancel_order,
            complete_payment,
            find_order_by_paypal_token,
            get_order_record,
        )

        order = get_order_record(local_order_id) if local_order_id else None

        # 进程重启（--reload / 崩溃）会清空 _PENDING_ORDERS：优先按 paypal_token 反查
        # 订单档案（服务端写入的绑定，与「谁在回跳」无关）；仍找不到再用 session_id 兜底。
        if order is None:
            order = find_order_by_paypal_token(token)
            if order is not None:
                local_order_id = order.order_id
                logger.info("callback recovered order %s by paypal_token (pending map lost)", order.order_id)

        if order is None and session_id:
            session = get_session(session_id)
            candidate = getattr(session, "order_id", None) if session else None
            if candidate:
                record = get_order_record(candidate)
                if record is not None and record.paypal_token == token:
                    order = record
                    local_order_id = record.order_id
                    logger.info("callback recovered order %s from session (pending map lost)", candidate)

        if order is None:
            raise HTTPException(status_code=409, detail="未找到对应的业务订单记录（local_order_id 缺失）")

        # ---- 归属校验（H2）：回跳 URL 里的 session_id 只是「声称者」，必须与订单真实归属一致 ----
        # 攻击场景：A 把回跳链接（含 token + 自己的 session_id）转发给 B，B 用自己的
        # session_id 回跳 → 不校验的话，支付会落在 B 的会话上（张冠李戴）。
        # 唯一可信来源：create_order 时服务端写入的 order.session_id（回跳 URL 可被改）。
        claimed_session_id = session_id or ctx.get("session_id") or ""
        owner_session_id = ctx.get("order_session_id") or order.session_id
        if claimed_session_id and owner_session_id and claimed_session_id != owner_session_id:
            from app.services.group_purchase.audit_log import log_ownership_violation

            log_ownership_violation(
                session_id=owner_session_id,
                user_id=order.user_id,
                actor="paypal_callback",
                order_id=order.order_id,
                claimed_session_id=claimed_session_id,
                actual_session_id=owner_session_id,
                surface="paypal_callback",
                paypal_token=token,
            )
            # 拒绝在 capture 之前：绝不替别人的订单扣款，也不把归属信息泄漏给声称者
            raise HTTPException(
                status_code=409,
                detail="订单归属校验失败：该订单不属于当前会话",
            )
        # 归属校验通过后，用可信的归属会话规范化后续审计写入（claimed == owner 时两者相同）
        session_id = owner_session_id or session_id

        # 以订单记录为准还原用户身份，避免 _PENDING_ORDERS 丢失后审计写到 demo-user。
        user_id = ctx.get("user_email") or order.user_id or "demo-user"

        # 幂等：已支付订单收到重复回调 → 直接成功返回，不重复 capture / 不重复记审计
        if order.status == OrderStatus.PAID:
            logger.info("idempotent callback: order %s already paid, skip capture", order.order_id)
            if _wants_html(request):
                return RedirectResponse(
                    f"{_frontend_for(session_id or "")}/?tab=orders&order_id={order.order_id}&session_id={session_id}",
                    status_code=302,
                )
            return {
                "success": True,
                "order_id": order.order_id,
                "paypal_token": token,
                "status": "COMPLETED",
                "amount": order.total,
                "idempotent": True,
                "message": "订单已支付（幂等返回）",
            }

        # 已取消订单的迟到回调：返回取消状态
        if order.status == OrderStatus.CANCELLED:
            logger.info("late callback for cancelled order %s, ignore", order.order_id)
            if _wants_html(request):
                return RedirectResponse(
                    f"{_frontend_for(session_id or "")}/?tab=shop&session_id={session_id}&status=cancelled",
                    status_code=302,
                )
            return {"success": False, "order_id": order.order_id, "status": "CANCELLED", "message": "订单已取消"}

        # 本地已判 expired：仍继续 capture —— 外部事实优先。
        # 若 PayPal 侧 COMPLETED，complete_payment 会走 expired → paid，并在审计 reason 写明原因；
        # 若未完成，保持 expired（比「假装还在支付中」更接近事实）。
        if order.status == OrderStatus.EXPIRED:
            logger.info(
                "order %s locally expired (expires_at=%s), callback proceeds: external fact decides",
                order.order_id,
                order.expires_at,
            )

        # 细节 1：幂等判断必须保持在 callback 入口最前（在任何 capture / 审计写入之前）。
        # 若放在中间，重复回调会走到 payment_completed 已写入之后才被拦截，
        # 审计计数又开始不可信——H1 修好的问题会被顺序调整重新打开。
        # 顺序：幂等拦截 → D2 副门金额校验 → PASS 则 payment_completed → complete_payment
        gateway = get_paypal_gateway()
        order_id = token
        capture_result = gateway.capture_order(order_id)

        if capture_result["status"] == "COMPLETED":
            captured_amount = float(capture_result["amount"])
            # 记录捕获证据（capture_id / 实扣金额）：退款守卫的第一前提 + 对账键
            try:
                attach_capture(
                    order, capture_result.get("capture_id"), captured_amount
                )
            except Exception as exc:  # pragma: no cover - 证据登记失败不阻断支付
                logger.warning("attach_capture failed for %s: %s", order.order_id, exc)
            logger.info(
                "PayPal payment completed: order_id=%s business_order=%s, amount=%.2f, session_id=%s",
                order_id, order.order_id, captured_amount, session_id
            )

            # D2 副门：paying → paid 守卫 = captured_amount == 订单金额（纵深防御）。
            # 守卫失败 → 告警 + 回退 cancelled（金额 不符时绝不落 paid）。
            # golden path 审计顺序：payment_completed 先落，mark paid 再推进——
            #   先显式跑守卫（不转移状态），通过后写 payment_completed，
            #   最后 complete_payment 内部再跑一次守卫并翻状态（幂等，双保险）。
            from app.services.group_purchase.order_lifecycle import guard_amount_matched

            guard_ok, guard_msg = guard_amount_matched(captured_amount, order.total)
            if not guard_ok:
                logger.warning("AMOUNT_MISMATCH GUARD: %s (order=%s token=%s)", guard_msg, order.order_id, token)
                # 细节 2：D2 副门失败 != budget_violated。写独立的 payment_amount_mismatch 告警审计，
                # 带 captured_amount / expected_amount / paypal_token，保证金额篡改在审计里可见；
                # 否则静默取消就会形成审计盲区。随后 cancel_order 会再写 order_status_changed(paying→cancelled)。
                from app.services.group_purchase.audit_log import log_payment_amount_mismatch
                log_payment_amount_mismatch(
                    session_id=session_id,
                    user_id=user_id,
                    actor="paypal_callback",
                    order_id=order.order_id,
                    captured_amount=captured_amount,
                    expected_amount=order.total,
                    paypal_token=token,
                )
                cancel_order(
                    order,
                    actor="paypal_callback",
                    reason=f"金额不符告警:{captured_amount:.2f} != {order.total:.2f}",
                )
                if _wants_html(request):
                    return RedirectResponse(
                        f"{_frontend_for(session_id or "")}/?tab=shop&session_id={session_id}"
                        f"&status=cancelled&reason=amount_mismatch",
                        status_code=302,
                    )
                return {
                    "success": False,
                    "order_id": order.order_id,
                    "status": "CANCELLED",
                    "reason": "amount_mismatch",
                    "message": f"金额校验失败：{guard_msg}",
                }

            # 守卫通过 → 先落 payment_completed（“支付完成”这个事实），
            # 再推进状态机 paying → paid —— 时间线顺序与 golden path 剧本一致：
            #   payment_completed → order_status_changed(paying→paid)
            #
            # 细节 3：payment_completed 写完 → complete_payment 执行之间存在崩溃窗口。
            # 若在此窗口内进程崩溃，会出现"审计事实已落盘（payment_completed）但订单状态仍 paying"的悬挂。
            # audit_log 是 append-only，不能回滚已写事件。demo 项目先接受该窗口：
            # 在 order_lifecycle.py 启动时做一次对账（reconcile_sessions_on_startup：
            # 扫描 payment_completed 有但订单仍 paying 的，触发补偿转移到 paid），
            # 未来生产化时再换成分布式事务/两阶段提交。
            # 绝不把 payment_completed 塞回 complete_payment 内部靠时间戳维持语义——那等于绕回原点。
            _log_payment_completed(
                order_id=order.order_id,
                session_id=session_id,
                user_id=user_id,
                amount=captured_amount,
            )

            ok, msg = complete_payment(order, captured_amount, expected_total=order.total)
            if not ok:
                # 理论不可达：上一步守卫刚通过。防御性记录，不改变状态机结果。
                logger.warning("complete_payment 二次守卫异常（应已在上面拦截）: %s", msg)

            success_url = (
                f"{_frontend_for(session_id or "")}/?tab=orders&order_id={order.order_id}"
                f"&session_id={session_id}"
                f"&amount={captured_amount:.2f}"
                f"&paypal_token={order_id}"
            )

            if _wants_html(request):
                return RedirectResponse(success_url, status_code=302)

            return {
                "success": True,
                "order_id": order.order_id,
                "paypal_token": order_id,
                "status": "COMPLETED",
                "amount": captured_amount,
                "seller_protection": capture_result["seller_protection"],
                "redirect_url": success_url,
                "message": "支付成功，订单已创建"
            }
        else:
            raise HTTPException(status_code=400, detail="支付未完成")

    except HTTPException as exc:
        # 浏览器回跳（Accept: text/html）不该看到 4xx/5xx 裸页面：统一落到前端复核页，
        # 把 detail 放进 query 供页面展示。脚本调用仍保留原始状态码。
        if _wants_html(request):
            query = urlencode({
                "status": "error",
                "session_id": session_id or "",
                "reason": str(exc.detail)[:160],
            })
            return RedirectResponse(f"{_frontend_for(session_id or "")}/payment/review?{query}", status_code=302)
        raise
    except Exception as e:
        logger.error("PayPal callback failed: %s", e)
        if _wants_html(request):
            query = urlencode({
                "status": "error",
                "session_id": session_id or "",
                "reason": str(e)[:160],
            })
            return RedirectResponse(f"{_frontend_for(session_id or "")}/payment/review?{query}", status_code=302)
        raise HTTPException(status_code=500, detail=f"支付处理失败：{e}")


@router.get("/cancel")
async def paypal_cancel(
    request: Request,
    session_id: Optional[str] = Query(None),
    token: Optional[str] = Query(None, description="PayPal 取消时带回的订单令牌")
):
    """用户在 PayPal 页面点击 Cancel，返回前端。状态机：paying → cancelled。"""
    ctx = _PENDING_ORDERS.get(token or "", {})
    claimed_session_id = session_id or ctx.get("session_id") or ""
    local_order_id = ctx.get("local_order_id") or ""

    # H1：推进状态机 paying → cancelled（幂等：已 cancelled 则跳过）
    try:
        from app.services.group_purchase.audit_log import log_ownership_violation
        from app.services.group_purchase.order_lifecycle import (
            OrderStatus,
            cancel_order,
            find_order_by_paypal_token,
            get_order_record,
        )
        order = get_order_record(local_order_id) if local_order_id else None
        # pending 映射丢失（重启）时按 paypal_token 反查订单档案（服务端写入的绑定）
        if order is None:
            order = find_order_by_paypal_token(token or "")
        # 再按 session_id 兜底找回订单，否则用户取消后订单会一直挂在 paying，
        # 订单档案页也会被 4s 轮询拖住。
        if order is None and claimed_session_id:
            session = get_session(claimed_session_id)
            candidate = getattr(session, "order_id", None) if session else None
            order = get_order_record(candidate) if candidate else None

        if order is not None:
            # 归属校验：不能让别人凭 token 取消属于 A 的订单（撤销他人支付窗口）
            owner_session_id = order.session_id
            if claimed_session_id and owner_session_id and claimed_session_id != owner_session_id:
                log_ownership_violation(
                    session_id=owner_session_id,
                    user_id=order.user_id,
                    actor="paypal_cancel",
                    order_id=order.order_id,
                    claimed_session_id=claimed_session_id,
                    actual_session_id=owner_session_id,
                    surface="paypal_cancel",
                    paypal_token=token or "",
                )
                logger.warning(
                    "cancel rejected: order %s belongs to %s not %s",
                    order.order_id, owner_session_id, claimed_session_id,
                )
            elif order.status in (
                OrderStatus.DRAFT,
                OrderStatus.CONFIRMED,
                OrderStatus.PAYING,
            ):
                ok, msg = cancel_order(
                    order, actor="paypal_callback", reason="用户在 PayPal 页面取消"
                )
                logger.info(
                    "PayPal cancel state machine: order=%s ok=%s msg=%s",
                    order.order_id, ok, msg,
                )
    except Exception as exc:  # pragma: no cover - 取消不应因状态机异常而失败
        logger.warning("paypal_cancel state machine failed: %s", exc)

    # 取消回跳的落地会话：用声称者的 session_id（取消是用户自己的浏览器操作）
    session_id = claimed_session_id

    cancel_url = (
        f"{_frontend_for(session_id or "")}/?tab=shop&session_id={session_id}"
        f"&status=cancelled&token={token or ''}"
    )

    logger.info("PayPal payment cancelled: token=%s session_id=%s", token, session_id)

    if _wants_html(request):
        return RedirectResponse(cancel_url, status_code=302)

    return {
        "success": False,
        "status": "CANCELLED",
        "message": "用户取消支付",
        "redirect_url": cancel_url
    }


@router.post("/refund/webhook")
async def paypal_refund_webhook(request: Request):
    """退款 webhook：核验 PayPal 真实终态后结算 refund_pending 订单。

    生产 async 结算语义的三个入口之一（另两个：refund_order 内联 settle、
    reconcile_pending_refunds 对账任务），三者收敛到 order_lifecycle.settle_refund。

    异步语义：PayPal 退款受理（200 + refund_id）≠ 到账，本端点不信任 webhook 自带的
    status 字段，而是把 refund_id 交给 settle_refund —— 后者会向 PayPal GET refund
    详情二次核验，只有远端 status=COMPLETED 才迁移 refunded|paid。

    生产验签（2026-12-06 已实现）：设 PAYPAL_WEBHOOK_VERIFY=true + PAYPAL_WEBHOOK_ID
    后，本端点会调 PayPal /v1/notifications/verify-webhook-signature 校验
    paypal-transmission-* 签名头，验签失败直接 401，只信验签通过后的 payload。
    默认关闭（demo / 现有测试兼容），mock 模式强制放行。

    纵深防御（验签之外的第二道）：无论验签开关，settle_refund 结算前必向 PayPal
    二次查证真实终态（get_refund，只认 COMPLETED）。伪造回调最多触发一次「查证」
    ——查不到 COMPLETED 就不会结算，无法凭空把未退款订单变成 refunded，资损为零。
    生产仍建议再叠 IP allowlist。
    """
    raw = await request.body()
    try:
        payload = json.loads(raw.decode())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无效 JSON:{exc}")

    # ---- webhook 签名校验（生产开启 PAYPAL_WEBHOOK_VERIFY=true）----
    # 只信验签通过的 payload。验签关闭（demo / 现有测试）时放行，但纵深防御仍在：
    # settle_refund 结算前必向 PayPal 二次查证真实终态，伪造回调最多触发一次无害查询，
    # 资损为零。生产上线前补 PAYPAL_WEBHOOK_ID + PAYPAL_WEBHOOK_VERIFY=true 即可启用。
    settings = get_settings()
    mode = (getattr(settings, "paypal_mode", "") or "").lower()
    verify_on = bool(getattr(settings, "paypal_webhook_verify", False)) and bool(
        getattr(settings, "paypal_webhook_id", "")
    )
    if verify_on and mode != "mock":
        gateway = get_paypal_gateway()
        verified, verify_status = gateway.verify_webhook_signature(
            raw, dict(request.headers.items()), webhook_id=settings.paypal_webhook_id
        )
        if not verified:
            logger.warning(
                "refund webhook signature verify FAILED (%s) refund_id=%s",
                verify_status,
                (payload.get("resource") or {}).get("id", ""),
            )
            raise HTTPException(
                status_code=401,
                detail={
                    "status": "invalid_webhook_signature",
                    "verification_status": verify_status,
                    "message": "webhook 签名校验失败，拒绝处理",
                },
            )
        logger.info("refund webhook signature verified (%s)", verify_status)
    else:
        logger.info(
            "refund webhook signature check skipped (verify=%s mode=%s)",
            getattr(settings, "paypal_webhook_verify", False),
            mode,
        )

    resource = payload.get("resource") or {}
    refund_id = str(resource.get("id") or payload.get("refund_id") or "")
    capture_id = str(resource.get("capture_id") or payload.get("capture_id") or "")
    if not refund_id:
        raise HTTPException(status_code=400, detail="缺少 refund id（resource.id）")

    from app.services.group_purchase.order_lifecycle import (
        OrderStatus,
        list_order_records,
        settle_refund,
    )

    # 反查 refund_pending 订单：优先 capture_id 匹配，回退 refund_id（受理时已落订单）
    order = None
    for candidate in list_order_records():
        if candidate.status != OrderStatus.REFUND_PENDING:
            continue
        if capture_id and candidate.capture_id == capture_id:
            order = candidate
            break
        if not capture_id and candidate.refund_id == refund_id:
            order = candidate
            break
    if order is None:
        return {
            "ok": False,
            "refund_id": refund_id,
            "reason": "no matching refund_pending order",
            "message": "未找到匹配的退款处理中订单（可能已结算或不属本实例）",
        }

    ok, msg = settle_refund(
        order,
        actor="paypal_webhook",
        source="webhook",
        refund_id=refund_id,
    )
    logger.info(
        "refund webhook settle: order=%s refund_id=%s ok=%s msg=%s",
        order.order_id, refund_id, ok, msg,
    )
    return {
        "ok": ok,
        "order_id": order.order_id,
        "status": order.status.value,
        "refund_id": refund_id,
        "message": msg,
    }


@router.post("/refund/reconcile")
async def paypal_refund_reconcile():
    """手动触发退款对账：扫描 refund_pending 订单，向 PayPal 核验真实终态后结算。

    对账任务的 HTTP 入口（生产用 cron / scheduler 定时调；这里暴露成端点便于
    演示与人工兜底）。返回结算成功数，未到账 / 查询失败的订单保持 refund_pending。
    """
    from app.services.group_purchase.order_lifecycle import reconcile_pending_refunds

    settled = reconcile_pending_refunds()
    return {
        "ok": True,
        "settled": settled,
        "message": f"退款对账完成，结算 {settled} 笔",
    }