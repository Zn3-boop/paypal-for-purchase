"""订单生命周期状态机（H1 模块）+ 订单档案库（H2/H3 数据底座）。

    draft ──▶ confirmed ──▶ paying ──▶ paid ──▶ refund_pending ──▶ refunded
                  │            │           ▲            │
                  │            ├──▶ expired ┘           └──▶ paid（退款失败/部分退款完成）
                  └──▶ cancelled ◀──┘
                                （paid 也允许直接 → refunded：全额退款即时成功）

转移守卫（Guard，违反则结构上无法转移）：
  - draft → confirmed  ：审计链必须存在匹配该订单的 review_confirmed 事件
                         （HITL 从「前端按钮顺序」升级为「后端强制」——
                          没有 review 记录，进不了 paying）
  - confirmed → paying ：check_budget(session_total) PASS
                         （D2 主门以状态机转移守卫的形态落地）
  - paying → paid      ：capture 成功 且 captured_amount == 订单金额
                         （D2 副门：金额一致性纵深防御）
  - paying → cancelled ：用户取消 / PayPal 回调 cancelled / 金额不符告警
  - paying → expired   ：读路径发现已过 expires_at（本地推断，见 expire_if_stale）
  - expired → paid     ：外部事实优先 —— PayPal capture 已 COMPLETED 时推翻本地过期判定
  - paid → refund_pending / refunded：必须存在 capture_id（钱确实扣过），
                         且退款金额 ≤ 已支付金额（部分退款累计 ≤ capture 金额）

关键设计：
  - 幂等：目标状态 == 当前状态时返回成功但不重复记审计，PayPal 回调重试安全。
  - 每次成功转移写第 9 个审计事件 order_status_changed（from/to/order_id/reason）。
  - 业务订单号（ord_xxx）贯穿全生命周期；paypal_token 仅是网关侧令牌。
  - 退款（refund）是逆向资金流：README 只在 paid 之后开放，语义不与 cancelled 混用。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from decimal import Decimal, ROUND_HALF_UP
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from app.paths import data_dir
from app.services.group_purchase.audit_log import (
    get_audit_logger,
    log_order_status_changed,  # 第 9 个审计埋点
)
from app.services.group_purchase.session_state import get_session, update_session

# PG 结构化副本为旁路写入：psycopg 缺失 / DATABASE_URL 未配置 / 连不上时，
# 哨兵置 None，订单退化为纯 JSONL —— PG 绝不能反过来卡支付/订单主链路。
try:
    from app.services.group_purchase.pg_store import upsert_order
except Exception:  # pragma: no cover
    upsert_order = None

logger = logging.getLogger(__name__)


class OrderStatus(str, Enum):
    """订单状态枚举（H1 状态机节点）。"""

    DRAFT = "draft"            # 已创建订单记录，等待人工复核
    CONFIRMED = "confirmed"    # 人工复核通过（review_confirmed 事件已落审计）
    PAYING = "paying"          # 已向 PayPal 发起支付，等待回跳
    PAID = "paid"              # 支付完成（资金已到账；可退款）
    CANCELLED = "cancelled"    # 未付款即取消 / 金额不符告警（终态）
    EXPIRED = "expired"        # 支付窗口已过（本地推断；可被支付事实推翻）
    # 逆向资金流（2026-12-01）：退款是异步操作，PayPal 受理 ≠ 退款到账，
    # 因此中间过渡态 refund_pending 与终态 refunded 分开，避免「提交即成功」的假象。
    REFUND_PENDING = "refund_pending"  # 已提交退款请求，等待 PayPal 结果
    REFUNDED = "refunded"              # 退款完成（全额）


# 合法转移表：key = 当前状态，value = 允许到达的状态集合
_ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.DRAFT: {OrderStatus.CONFIRMED, OrderStatus.CANCELLED},
    OrderStatus.CONFIRMED: {OrderStatus.PAYING, OrderStatus.CANCELLED},
    OrderStatus.PAYING: {OrderStatus.PAID, OrderStatus.CANCELLED, OrderStatus.EXPIRED},
    # 外部事实优先：迟到的成功回跳可以推翻本地「过期」推断（金额守卫仍然生效）
    OrderStatus.EXPIRED: {OrderStatus.PAID},
    # paid 之后只能退款：全额即时成功可直接落 refunded，异步退款先落 refund_pending。
    # 不允许 paid → cancelled —— 语义混淆：审计/对账分不清「没付钱取消」和「付完钱退款」。
    OrderStatus.PAID: {OrderStatus.REFUND_PENDING, OrderStatus.REFUNDED},
    # 退款被拒 / 部分退款完成 → 回到 paid（剩余可退金额仍在 refunded_amount 里记录）
    OrderStatus.REFUND_PENDING: {OrderStatus.REFUNDED, OrderStatus.PAID},
    OrderStatus.REFUNDED: set(),
    OrderStatus.CANCELLED: set(),
}


@dataclass
class OrderRecord:
    """业务订单记录：order_id 为本地业务订单号，贯穿 draft → paid 全程。

    items 为创建时的购物车快照（list[dict]），与审计 plan_snapshot 同构。
    """

    order_id: str
    session_id: str
    user_id: str
    total: float = 0.0
    currency: str = "USD"
    plan_id: str | None = None
    paypal_token: str | None = None
    items: list[dict[str, Any]] = field(default_factory=list)
    status: OrderStatus = OrderStatus.DRAFT
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    cancelled_reason: str | None = None
    transitions: list[dict[str, Any]] = field(default_factory=list)
    # paying 的支付窗口截止时间（ISO8601）。None = 未进入 paying / 老数据（不判超时）。
    expires_at: str | None = None
    # ---- 支付/退款证据（2026-12-01）----
    # capture_id：PayPal 捕获单号，证明钱确实扣过 —— 退款守卫的第一前提。
    capture_id: str | None = None
    captured_amount: float | None = None
    # refund_id：PayPal 退款单号（对账逆向流水的业务键）。
    refund_id: str | None = None
    refunded_amount: float = 0.0
    refunded_at: str | None = None
    # 乐观锁版本号：每次落盘 +1。单进程演示只用于审计追踪；
    # 多实例改造时作为 `UPDATE ... WHERE version = ?` 的并发控制依据。
    version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "session_id": self.session_id,
            "user_id": self.user_id,
            "total": self.total,
            "currency": self.currency,
            "plan_id": self.plan_id,
            "paypal_token": self.paypal_token,
            "items_count": len(self.items),
            "items": self.items,
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "cancelled_reason": self.cancelled_reason,
            "transitions": self.transitions,
            "expires_at": self.expires_at,
            "capture_id": self.capture_id,
            "captured_amount": self.captured_amount,
            "refund_id": self.refund_id,
            "refunded_amount": self.refunded_amount,
            "refunded_at": self.refunded_at,
            "version": self.version,
        }

    def brief(self) -> dict[str, Any]:
        """轻量视图（列表页 / 轮询用，不含商品明细）。"""
        return {
            "order_id": self.order_id,
            "session_id": self.session_id,
            "status": self.status.value,
            "total": self.total,
            "currency": self.currency,
            "plan_id": self.plan_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "cancelled_reason": self.cancelled_reason,
            "expires_at": self.expires_at,
            "refunded_amount": self.refunded_amount,
            "refund_id": self.refund_id,
        }


# ============================================================
# 进程内订单注册表（内存演示级，与 session_state 同模式）
# ============================================================

_orders: dict[str, OrderRecord] = {}
_orders_lock = threading.Lock()


def _new_order_id() -> str:
    return f"ord_{uuid.uuid4().hex[:8]}"


# ============================================================
# 订单档案落盘（JSONL 追加写）：重启后「📦 订单档案」不丢
#   - 每条状态变化追加一行完整记录，同一 order_id 以最后一行为准
#   - 用 ORDER_STORE_DIR 覆盖存储目录（测试/部署可用）
# ============================================================

_ORDERS_FILE_NAME = "orders.jsonl"
_disk_lock = threading.Lock()


def get_orders_store_dir() -> Path:
    return data_dir("ORDER_STORE_DIR", "orders")


def get_orders_file_path() -> Path:
    store_dir = get_orders_store_dir()
    store_dir.mkdir(parents=True, exist_ok=True)
    return store_dir / _ORDERS_FILE_NAME


def _append_to_disk(order: OrderRecord) -> None:
    try:
        with _disk_lock:
            with open(get_orders_file_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps(order.to_dict(), ensure_ascii=False) + "\n")
    except Exception as exc:  # pragma: no cover - 落盘失败不应阻断支付主链路
        logger.warning("order persist failed for %s: %s", order.order_id, exc)

    # 双写：PG 结构化副本（旁路写入，失败静默降级，JSONL 仍是主链路）。
    # 订单语义是 upsert（同一 order_id 以最后一行为准），与审计 append-only 分开。
    if upsert_order is not None:
        try:
            upsert_order(order.to_dict())
        except Exception as exc:  # pragma: no cover - PG 绝不动摇订单主链路
            logger.warning("PG order upsert failed for %s: %s", order.order_id, exc)


def order_from_dict(data: dict[str, Any]) -> OrderRecord:
    """把 JSONL 中的一行还原为 OrderRecord（缺字段时使用安全默认值）。"""
    raw_status = str(data.get("status") or OrderStatus.DRAFT.value)
    try:
        status = OrderStatus(raw_status)
    except ValueError:
        status = OrderStatus.DRAFT
    now = datetime.now(timezone.utc).isoformat()
    return OrderRecord(
        order_id=str(data["order_id"]),
        session_id=str(data["session_id"]),
        user_id=str(data.get("user_id") or "demo-user"),
        total=float(data.get("total") or 0.0),
        currency=str(data.get("currency") or "USD"),
        plan_id=data.get("plan_id"),
        paypal_token=data.get("paypal_token"),
        items=list(data.get("items") or []),
        status=status,
        created_at=str(data.get("created_at") or now),
        updated_at=str(data.get("updated_at") or now),
        cancelled_reason=data.get("cancelled_reason"),
        transitions=list(data.get("transitions") or []),
        expires_at=data.get("expires_at"),
        capture_id=data.get("capture_id"),
        captured_amount=(
            float(data["captured_amount"]) if data.get("captured_amount") is not None else None
        ),
        refund_id=data.get("refund_id"),
        refunded_amount=float(data.get("refunded_amount") or 0.0),
        refunded_at=data.get("refunded_at"),
        version=int(data.get("version") or 0),
    )


def load_orders_from_disk() -> int:
    """从 JSONL 恢复订单档案（进程重启后调用）。返回恢复的订单条数。

    只做增量补齐（setdefault）：已在内存中的订单以运行时状态为准，
    避免磁盘上的旧行覆盖正在支付的订单。
    """
    path = get_orders_file_path()
    if not path.exists():
        return 0

    latest: dict[str, OrderRecord] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = order_from_dict(json.loads(line))
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue
                latest[record.order_id] = record  # 追加写：后出现的行为准
    except OSError as exc:  # pragma: no cover
        logger.warning("order store read failed: %s", exc)
        return 0

    if not latest:
        return 0

    with _orders_lock:
        for order_id, record in latest.items():
            _orders.setdefault(order_id, record)

    logger.info("order store restored %d records from %s", len(latest), path)
    return len(latest)


def get_order_record(order_id: str) -> OrderRecord | None:
    with _orders_lock:
        order = _orders.get(order_id)
    # 读路径惰性判定：必须在释放 _orders_lock 之后（转移内部会再次加锁写盘）
    if order is not None:
        expire_if_stale(order)
    return order


def list_order_records(session_id: str | None = None) -> list[OrderRecord]:
    with _orders_lock:
        records = list(_orders.values())
    if session_id:
        records = [r for r in records if r.session_id == session_id]
    # 读路径惰性判定（锁已释放）：超时的 paying 在列表里直接呈现为 expired
    for record in records:
        expire_if_stale(record)
    records.sort(key=lambda r: r.created_at, reverse=True)
    return records


def _save(order: OrderRecord) -> None:
    """持久化订单记录：内存注册表 + JSONL 追加写（重启后可恢复）。

    `version` 每次落盘 +1：既能在审计/档案里看到「这条订单被写过几次」，
    也是将来多实例乐观锁（`UPDATE ... WHERE version = ?`）的版本来源。
    """
    order.version += 1
    order.updated_at = datetime.now(timezone.utc).isoformat()
    with _orders_lock:
        _orders[order.order_id] = order
    _append_to_disk(order)


# ============================================================
# 支付窗口（惰性过期）
#   进入 paying 写 expires_at；读路径发现超时 → expired（本地推断）
#   不引入定时器：没有常驻循环，也就没有新的故障点
# ============================================================

ORDER_PAYING_TTL_SECONDS = 1800  # 30 分钟；录制 3 分钟不会自然过期


def get_paying_ttl_seconds() -> int:
    """支付窗口时长（秒）。

    环境变量 ORDER_PAYING_TTL_SECONDS 可覆盖（测试用短 TTL，演示/生产用 30 分钟）。
    """
    raw = os.getenv("ORDER_PAYING_TTL_SECONDS", str(ORDER_PAYING_TTL_SECONDS))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return ORDER_PAYING_TTL_SECONDS


def payment_window_closed(order: OrderRecord, now: datetime | None = None) -> bool:
    """paying 且已越过 expires_at → True。

    expires_at 缺失（老数据 / 尚未进入 paying）一律视为「没有窗口」，不误杀。
    """
    if order.status != OrderStatus.PAYING or not order.expires_at:
        return False
    try:
        deadline = datetime.fromisoformat(order.expires_at)
    except ValueError:
        return False
    if deadline.tzinfo is None:  # 兼容历史上可能写入的 naive 时间
        deadline = deadline.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) > deadline


def expire_if_stale(
    order: OrderRecord,
    *,
    actor: str = "lazy_expiry",
    now: datetime | None = None,
) -> tuple[bool, str]:
    """读路径惰性过期：paying + 超时 → expired，并写 order_status_changed。

    返回 (是否发生转移, 描述)。幂等：非 paying / 未超时 / 已过期都返回 false。
    「过期」只是本地推断，PayPal 回跳 COMPLETED 时可以 expired → paid 推翻。
    """
    if not payment_window_closed(order, now):
        return False, ""
    return transition_order(
        order,
        OrderStatus.EXPIRED,
        actor=actor,
        reason=(
            f"支付窗口已过（expires_at={order.expires_at}"
            f"，TTL={get_paying_ttl_seconds()}s）：本地推断，支付事实可推翻"
        ),
    )


# ============================================================
# 转移守卫（Guard）
# ============================================================


def guard_review_confirmed(order: OrderRecord) -> tuple[bool, str]:
    """draft → confirmed 守卫：审计链必须有匹配该订单的 review_confirmed 事件。

    即使有人绕过前端直接调用支付 API，没有 review 记录也进不了 paying。
    """
    try:
        logs = get_audit_logger().get_session_timeline(order.session_id)
        for entry in logs:
            if entry.event == "review_confirmed" and entry.data.get("order_id") == order.order_id:
                return True, "review_confirmed 审计事件存在"
    except Exception as exc:  # 审计查询失败按 fail-closed 处理
        logger.warning("guard_review_confirmed query failed: %s", exc)
    return (
        False,
        f"拒绝转移:未找到匹配该订单({order.order_id})的 review_confirmed 审计事件,"
        "请先在复核面板完成人工确认",
    )


def guard_budget_passed(budget_check: dict[str, Any] | None) -> tuple[bool, str]:
    """confirmed → paying 守卫：带 check_budget 结果时校验 PASS。

    budget_check 为 None 表示会话未设置硬预算，跳过（无上限则无从超支）。
    """
    if budget_check is None:
        return True, "会话未设置硬预算，跳过预算守卫"
    if not budget_check.get("ok", False):
        return (
            False,
            f"预算守卫未通过:{budget_check.get('resolution', '超支')}"
            "（未创建 PayPal 订单，请调整购物车或提高预算）",
        )
    return True, "预算检查通过"


def _amount_to_cents(value: Any) -> int:
    """将金额转为分整数，避免 float 比较和容差放行问题。"""
    amount = Decimal(str(value))
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# ============================================================
# 启动对账：扫 payment_completed 有但订单仍 paying → 补偿转移到 paid
# ============================================================

def reconcile_sessions_on_startup() -> int:
    """启动对账：先恢复订单档案，再补偿「审计已有 payment_completed 但订单仍 paying」。

    返回补偿次数，便于日志观察。
    """
    from app.services.group_purchase.audit_log import get_audit_logger, log_order_status_changed

    restored = load_orders_from_disk()
    if restored:
        logger.info("startup: restored %d order records from disk", restored)

    comp_count = 0
    # 注意：这里必须读「原始」注册表，不能走 list_order_records()——
    # 后者带惰性过期判定，会把「审计已有 payment_completed」的订单先标成 expired。
    # 对账优先级：外部/审计事实 > 本地时间推断。
    with _orders_lock:
        pending = list(_orders.values())  # 无 session_id 过滤，遍历全库
    for order in pending:
        if order.status != OrderStatus.PAYING:
            continue
        # 查该 session 审计链是否存在 payment_completed 且 order_id 匹配
        try:
            logs = get_audit_logger().get_session_timeline(order.session_id)
            found = any(
                e.event == "payment_completed" and e.data.get("order_id") == order.order_id
                for e in logs
            )
        except Exception:  # pragma: no cover
            found = False
        if not found:
            continue
        # 补偿：直接转移 paid（不再走 guard_amount_matched，因为审计事实已落盘）
        order.status = OrderStatus.PAID
        order.updated_at = datetime.now(timezone.utc).isoformat()
        order.transitions.append({
            "from": OrderStatus.PAYING.value,
            "to": OrderStatus.PAID.value,
            "at": order.updated_at,
            "actor": "startup_reconcile",
            "reason": "对账补偿：审计已有 payment_completed，订单仍 paying，强制迁至 paid",
        })
        _save(order)
        # 写一次补录审计（幂等：同一订单同一 session 只补一次）
        try:
            log_order_status_changed(
                session_id=order.session_id,
                user_id=order.user_id,
                actor="startup_reconcile",
                order_id=order.order_id,
                from_status=OrderStatus.PAYING.value,
                to_status=OrderStatus.PAID.value,
                reason="对账补偿：审计已有 payment_completed，订单仍 paying，强制迁至 paid",
            )
        except Exception:  # pragma: no cover
            logger.warning("reconcile write order_status_changed failed for %s", order.order_id)
        comp_count += 1
    return comp_count



def guard_amount_matched(
    captured_amount: float,
    expected_total: float,
) -> tuple[bool, str]:
    """paying → paid 守卫：PayPal 实扣金额必须与订单金额严格一致（D2 副门）。

    PayPal 返回的金额通常是字符串；比较前统一转换为“分”整数。
    因此 26.00 与 26.01 会被严格区分，不依赖 float 容差。
    """
    captured_cents = _amount_to_cents(captured_amount)
    expected_cents = _amount_to_cents(expected_total)
    if captured_cents != expected_cents:
        return (
            False,
            f"金额不一致告警:PayPal 实扣 {captured_cents / 100:.2f},订单金额 {expected_cents / 100:.2f},"
            "已阻止进入 paid 并回退 cancelled",
        )
    return True, f"实扣金额与订单金额一致（{captured_cents / 100:.2f}）"


# ============================================================
# 状态转移核心
# ============================================================


def transition_order(
    order: OrderRecord,
    target: OrderStatus,
    *,
    actor: str,
    reason: str | None = None,
    reason_code: str | None = None,
    guard: Callable[[], tuple[bool, str]] | None = None,
) -> tuple[bool, str]:
    """执行一次状态转移。

    返回 (ok, message)：
      - 幂等：target == 当前状态 → (True, "幂等跳过")，不重复记审计
      - 非法：不在迁移表     → (False, 错误信息)，状态不变
      - 守卫失败             → (False, 错误信息)，状态不变
      - 成功               → (True, 转移描述)，记 order_status_changed 审计

    reason_code：机器可读的原因码（如 expired→paid 的
    ``remote_completed_after_local_expiry``），随审计事件落盘，Q&A 可 grep 复算。
    """
    if order.status == target:
        return True, f"订单已是 {target.value}，幂等跳过（不重复记账）"

    if target not in _ALLOWED_TRANSITIONS.get(order.status, set()):
        return False, f"非法转移:{order.status.value} → {target.value}"

    if guard is not None:
        ok, msg = guard()
        if not ok:
            return False, msg

    prev = order.status
    order.status = target
    order.cancelled_reason = reason if target == OrderStatus.CANCELLED else None
    order.transitions.append(
        {
            "from": prev.value,
            "to": target.value,
            "at": datetime.now(timezone.utc).isoformat(),
            "actor": actor,
            "reason": reason,
            "reason_code": reason_code,
        }
    )
    _save(order)

    # 同步会话侧的 order_id / order_status（旧字段兼容）
    try:
        session = get_session(order.session_id)
        if session is not None:
            session.order_id = order.order_id
            session.order_status = order.status.value
            update_session(session)
    except Exception as exc:  # pragma: no cover - 不应阻断转移
        logger.warning("session order_status sync failed: %s", exc)

    # 第 9 个审计事件:order_status_changed
    # 幂等写审计：同一订单的同一「from→to」转移只记一次。
    # 为什么不能只按 order_id 去重：一个订单一生会有多次合法转移
    # （paying→paid / paid→refund_pending），按 order_id 去重会把后续转移也吞掉。
    already_logged = False
    try:
        timeline = get_audit_logger().get_session_timeline(order.session_id)
        already_logged = any(
            entry.event == "order_status_changed"
            and entry.data.get("order_id") == order.order_id
            and entry.data.get("from_status") == prev.value
            and entry.data.get("to_status") == target.value
            for entry in timeline
        )
    except Exception as exc:  # pragma: no cover - 去重查询失败时按「未写过」处理
        logger.warning("audit dedupe query failed for %s: %s", order.order_id, exc)
    if already_logged:
        logger.info(
            "idempotent: order_status_changed(%s→%s) already logged for %s",
            prev.value, target.value, order.order_id,
        )
        return True, f"订单状态:{prev.value} → {target.value}（幂等：审计已存在，不重复记账）"

    try:
        log_order_status_changed(
            session_id=order.session_id,
            user_id=order.user_id,
            actor=actor,
            order_id=order.order_id,
            from_status=prev.value,
            to_status=target.value,
            reason=reason,
            reason_code=reason_code,
        )
    except Exception as exc:  # pragma: no cover - 审计失败不阻断主链路
        logger.warning("audit order_status_changed failed: %s", exc)

    return True, f"订单状态:{prev.value} → {target.value}"


# ============================================================
# 领域转移封装
# ============================================================


def create_order_record(
    session_id: str,
    user_id: str,
    *,
    total: float,
    items: list[dict[str, Any]],
    plan_id: str | None = None,
    currency: str = "USD",
) -> OrderRecord:
    """创建订单记录（初始状态 draft）。"""
    order = OrderRecord(
        order_id=_new_order_id(),
        session_id=session_id,
        user_id=user_id,
        total=round(float(total), 2),
        currency=currency,
        plan_id=plan_id,
        items=items,
        status=OrderStatus.DRAFT,
    )
    _save(order)
    return order


def confirm_order(order: OrderRecord, actor: str = "user") -> tuple[bool, str]:
    """draft → confirmed。守卫：存在匹配该订单的 review_confirmed 事件。"""
    return transition_order(
        order,
        OrderStatus.CONFIRMED,
        actor=actor,
        reason="人工复核通过",
        guard=lambda: guard_review_confirmed(order),
    )


def begin_payment(
    order: OrderRecord,
    actor: str = "system",
    *,
    budget_check: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """confirmed → paying。守卫：check_budget PASS（D2 主门）。

    进入 paying 的同时开支付窗口（expires_at）。幂等：已在 paying 且已开窗时不延长，
    避免「反复点支付 / 回调重试」把过期时间无限续下去。
    """
    ok, msg = transition_order(
        order,
        OrderStatus.PAYING,
        actor=actor,
        reason="发起 PayPal 支付",
        guard=lambda: guard_budget_passed(budget_check),
    )
    if ok and order.status == OrderStatus.PAYING and not order.expires_at:
        order.expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=get_paying_ttl_seconds())
        ).isoformat()
        _save(order)
    return ok, msg


def complete_payment(
    order: OrderRecord,
    captured_amount: float,
    actor: str = "paypal_callback",
    *,
    expected_total: float | None = None,
    reason: str | None = None,
) -> tuple[bool, str]:
    """paying / expired → paid。守卫：captured_amount == 订单金额（D2 副门）。

    expired → paid 是「外部事实优先」的唯一入口：本地时间推断被 PayPal 的
    capture COMPLETED 推翻时，审计 reason 必须写明原因，便于回放复核。
    """
    expected = expected_total if expected_total is not None else order.total
    default_reason = f"PayPal capture 成功，金额 {float(captured_amount):.2f}"
    if reason is None and order.status == OrderStatus.EXPIRED:
        default_reason = (
            f"本地判定已过期，但 PayPal capture 已完成（金额 {float(captured_amount):.2f}），"
            "以支付事实为准"
        )
    reason_code = (
        "remote_completed_after_local_expiry"
        if order.status == OrderStatus.EXPIRED
        else None
    )
    return transition_order(
        order,
        OrderStatus.PAID,
        actor=actor,
        reason=reason or default_reason,
        reason_code=reason_code,
        guard=lambda: guard_amount_matched(captured_amount, expected),
    )


def cancel_order(
    order: OrderRecord,
    actor: str = "user",
    *,
    reason: str = "用户取消",
) -> tuple[bool, str]:
    """draft / confirmed / paying → cancelled（paid 之后不可取消；expired 也不可取消）。"""
    if order.status == OrderStatus.EXPIRED:
        return False, "订单已超时过期（expired），不可取消；若收到支付成功回跳将以支付事实为准"
    return transition_order(
        order,
        OrderStatus.CANCELLED,
        actor=actor,
        reason=reason,
    )


def attach_paypal_token(order: OrderRecord, token: str) -> None:
    """绑定网关侧 PayPal 令牌（进入 paying 后写入）。"""
    order.paypal_token = token
    _save(order)


def refresh_order_snapshot(
    order: OrderRecord,
    *,
    total: float,
    items: list[dict[str, Any]],
) -> None:
    """订单进入 paying 前，以当前购物车刷新金额与快照（draft/confirmed 阶段允许）。"""
    order.total = round(float(total), 2)
    order.items = items
    _save(order)


# ============================================================
# 支付事实 / 退款（逆向资金流）
# ============================================================


def find_order_by_paypal_token(token: str) -> OrderRecord | None:
    """按 PayPal token 反查业务订单 —— `_PENDING_ORDERS` 丢失后的持久化兜底。

    回跳 URL 只保证带 token / session_id；进程重启后内存映射可能为空，
    而 session.order_id 也可能被后续新订单覆盖。订单档案里的
    `paypal_token` 是**唯一由服务端写入**的绑定，用它反查比信任 URL 参数更可靠。
    """
    if not token:
        return None
    with _orders_lock:
        candidates = list(_orders.values())
    for record in candidates:
        if record.paypal_token == token:
            expire_if_stale(record)
            return record
    return None


def attach_capture(
    order: OrderRecord,
    capture_id: str | None,
    captured_amount: float | None = None,
) -> None:
    """记录 PayPal 捕获证据（capture_id / 实扣金额）。

    为什么必须在 paid 之前写入：退款守卫的第一前提是「钱确实扣过」，
    没有 capture_id 就发起退款等于凭空退款；同时 capture_id 也是
    `POST /v2/payments/captures/{capture_id}/refund` 的路径参数。
    """
    changed = False
    if capture_id and order.capture_id != capture_id:
        order.capture_id = str(capture_id)
        changed = True
    if captured_amount is not None:
        order.captured_amount = round(float(captured_amount), 2)
        changed = True
    if changed:
        _save(order)


def _extract_remote_capture(remote: dict[str, Any]) -> tuple[str, float | None]:
    """从 PayPal `GET /v2/checkout/orders/{id}` 的返回里解析捕获证据。

    之前 `get_order` 只回 `{order_id, status}`，capture_id 明明在
    `purchase_units[0].payments.captures[0].id` 却被丢掉 —— 已付但缺 capture 证据的
    历史订单因此无法自救。这里把 capture_id 和实扣金额抠出来（取第一个 purchase_unit）。
    """
    units = (remote or {}).get("purchase_units") or []
    for unit in units:
        payments = unit.get("payments") or {}
        captures = payments.get("captures") or []
        if captures:
            capture = captures[0]
            capture_id = str(capture.get("id") or "")
            amount = None
            try:
                amount = float((capture.get("amount") or {}).get("value"))
            except (TypeError, ValueError):
                amount = None
            return capture_id, amount
    return "", None


def backfill_capture_from_remote(order: OrderRecord) -> tuple[bool, str]:
    """已付订单缺 capture 证据时的**唯一补偿入口**（幂等，读远端一次 + 写本地）。

    背景：`attach_capture` 是 2026-12-01 b069853 才加到回跳回调里的；在此之前付款的订单
    只有 `status=paid`、`capture_id=None`（capture 证据没落到订单上）。退款守卫会正确地
    fail-closed 拒绝这类订单 —— 但钱确实扣过，应该能补回证据。

    前提：order 已 paid 且 capture_id 为空，且仍有 paypal_token。查一次 PayPal 拿权威
    capture，确认远端确实 COMPLETED 才写本地（绝不凭空造证据）。已补过 / 没 token /
    远端不是 COMPLETED → 明确返回不动作原因。
    """
    if order.status != OrderStatus.PAID:
        return False, f"仅在 paid 订单上补 capture（当前 {order.status.value}）"
    if order.capture_id:
        return False, "订单已有 capture_id，无需补录"
    if not order.paypal_token:
        return False, "订单没有 paypal_token，无法向 PayPal 查询捕获证据"

    from app.services.paypal_gateway import get_paypal_gateway

    try:
        remote = get_paypal_gateway().get_order(order.paypal_token)
    except Exception as exc:
        return False, f"查询 PayPal 失败：{type(exc).__name__}: {exc}"

    if str((remote or {}).get("status") or "") != "COMPLETED":
        return False, f"远端状态为 {(remote or {}).get('status')}，未确认捕获完成，不补录"

    capture_id, captured_amount = _extract_remote_capture(remote)
    if not capture_id:
        return False, "远端 COMPLETED 但响应里没有 captures 明细，无法取得 capture_id"

    attach_capture(order, capture_id, captured_amount)
    # 回填本身要留痕：和当初那次 refund_failed（守卫 fail-closed）在时间轴上形成前后对照。
    from app.services.group_purchase.audit_log import log_capture_backfilled

    log_capture_backfilled(
        session_id=order.session_id,
        user_id=order.user_id,
        actor="user",
        order_id=order.order_id,
        capture_id=capture_id,
        captured_amount=captured_amount,
        paypal_token=order.paypal_token or "",
    )
    return True, f"已从 PayPal 回填 capture_id={capture_id}"


def _paid_amount(order: OrderRecord) -> float:
    """该订单实际支付金额（老数据没有 captured_amount 时退回 order.total）。"""
    return (
        float(order.captured_amount)
        if order.captured_amount is not None
        else float(order.total)
    )


def guard_refundable(order: OrderRecord, refund_amount: float) -> tuple[bool, str]:
    """退款守卫（迁移条件，缺一不可）：

    1. 存在合法 capture_id —— 证明这笔钱在 PayPal 侧确实扣成功；
    2. 退款金额 > 0；
    3. 退款金额 ≤ 未退余额（原支付金额 - 已退金额），防超额退款 / 重复退款；
    4. 已全额退款（refunded）由调用方幂等短路，不重复调用退款 API。
    """
    if not order.capture_id:
        return (
            False,
            "拒绝退款:订单缺少 capture_id（没有捕获证据，无法证明资金已扣）",
        )
    paid_cents = _amount_to_cents(_paid_amount(order))
    refunded_cents = _amount_to_cents(order.refunded_amount)
    remaining_cents = paid_cents - refunded_cents
    if remaining_cents <= 0:
        return False, "拒绝退款:该订单已全额退款，无可退余额"
    request_cents = _amount_to_cents(refund_amount)
    if request_cents <= 0:
        return False, f"拒绝退款:退款金额必须大于 0（收到 {refund_amount}）"
    if request_cents > remaining_cents:
        return (
            False,
            f"退款金额超限:申请 {request_cents / 100:.2f}，"
            f"剩余可退 {remaining_cents / 100:.2f}"
            f"（原支付 {paid_cents / 100:.2f}，已退 {refunded_cents / 100:.2f}）",
        )
    return True, f"可退款 {remaining_cents / 100:.2f}"


def _default_refund_api(capture_id: str, amount: float, currency: str) -> dict[str, Any]:
    """默认退款出口（PayPal `POST /v2/payments/captures/{capture_id}/refund`）。

    单独抽成模块级函数：单元测试 monkeypatch 它即可完整验证状态机/审计，
    不需要真实凭据或网络。
    """
    from app.services.paypal_gateway import get_paypal_gateway

    return get_paypal_gateway().refund_capture(
        capture_id, amount=amount, currency=currency
    )


def refund_order(
    order: OrderRecord,
    *,
    amount: float | None = None,
    actor: str = "user",
    reason: str = "",
    refund_api: Callable[[str, float, str], dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """对已支付订单发起退款（全额 / 部分），驱动 paid → refund_pending → refunded|paid。

    幂等语义（防重复退款，判断顺序在调用 PayPal **之前**）：
      - 已 refunded        → 直接成功，不重复调用退款 API；
      - 已 refund_pending  → 直接成功，视为「退款处理中」，不重复提交；
      - 其他状态           → 拒绝（只有 paid 能退款；cancelled 不等于已付款）。

    金额安全守卫：refund_amount ≤ 原支付金额 - 已退金额（超额/重复退款在本地就挡住，
    不依赖 PayPal 的 422 兜底）。

    异步语义：PayPal 受理 ≠ 到账。本 Demo 把「API 返回 refund_id」视为成功并落
    refunded；生产应停在 refund_pending，等退款 webhook / 定时对账确认后再迁移。
    """
    from app.services.group_purchase.audit_log import log_refund_event

    if order.status == OrderStatus.REFUNDED:
        return True, "订单已全额退款（幂等返回，不重复调用退款 API）"
    if order.status == OrderStatus.REFUND_PENDING:
        return True, "退款已在处理中（refund_pending），不重复提交（避免重复退款）"
    if order.status != OrderStatus.PAID:
        return (
            False,
            f"拒绝退款:订单状态为 {order.status.value}，只有 paid 订单可退款"
            "（未付款的取消是 cancelled，语义与退款不同）",
        )

    paid_amount = _paid_amount(order)
    remaining = round(paid_amount - float(order.refunded_amount or 0.0), 2)
    refund_amount = round(float(amount if amount is not None else remaining), 2)

    ok, msg = guard_refundable(order, refund_amount)
    if not ok:
        # 守卫拒绝（超额 / 无 capture 证据 / 已无可退余额）= 值得单独盯的事故信号：
        # 有人试图把不该退的钱退出去。本地挡住了 ≠ 不留痕，写 refund_failed 说明
        # 「这次退款尝试被守卫拒绝」，对账时才对得上「为什么没有对应的 PayPal 流水」。
        log_refund_event(
            session_id=order.session_id,
            user_id=order.user_id,
            actor=actor,
            event="refund_failed",
            order_id=order.order_id,
            amount=refund_amount,
            capture_id=order.capture_id or "",
            refunded_total=order.refunded_amount,
            reason=f"本地守卫拒绝退款:{msg}",
        )
        return False, msg

    partial = _amount_to_cents(refund_amount) < _amount_to_cents(remaining)
    capture_id = order.capture_id or ""

    # 1) 先落「已提交」证据，再动状态机：即使后续 PayPal 调用超时，
    #    审计里也能看到这次退款尝试（不知道结果 ≠ 没发生过）。
    log_refund_event(
        session_id=order.session_id,
        user_id=order.user_id,
        actor=actor,
        event="refund_initiated",
        order_id=order.order_id,
        amount=refund_amount,
        capture_id=capture_id,
        refunded_total=round(float(order.refunded_amount or 0.0) + refund_amount, 2),
        reason=reason or "用户申请退款",
        partial=partial,
    )

    ok, msg = transition_order(
        order,
        OrderStatus.REFUND_PENDING,
        actor=actor,
        reason=reason or f"提交退款 {refund_amount:.2f}",
        reason_code="refund_submitted",
    )
    if not ok:
        log_refund_event(
            session_id=order.session_id,
            user_id=order.user_id,
            actor=actor,
            event="refund_failed",
            order_id=order.order_id,
            amount=refund_amount,
            capture_id=capture_id,
            reason=msg,
        )
        return False, msg

    # 2) 调用 PayPal 退款 API —— 受理（200 + refund_id）≠ 到账。
    #    本地状态停在 refund_pending，终态迁移与金额累加统一交给 settle_refund
    #    （确认 PayPal 真实终态后进行），避免「提交即成功」的假象。
    api = refund_api or _default_refund_api
    try:
        result = api(capture_id, refund_amount, order.currency)
    except Exception as exc:
        failure_reason = f"PayPal 退款调用失败:{type(exc).__name__}: {exc}"
        # 网络/超时/5xx：无法确定 PayPal 是否已受理。绝不凭「本地没拿到 refund_id」
        # 就回退 paid —— 资金可能已退。走补偿闭环：查该 capture 的退款列表核对。
        accepted = _probe_remote_refund_accepted(order, capture_id)
        if accepted is not None:
            accepted_amount = float(accepted.get("amount") or refund_amount)
            log_refund_event(
                session_id=order.session_id,
                user_id=order.user_id,
                actor=actor,
                event="refund_initiated",
                order_id=order.order_id,
                amount=accepted_amount,
                capture_id=capture_id,
                refund_id=str(accepted.get("refund_id") or ""),
                refunded_total=round(
                    float(order.refunded_amount or 0.0) + accepted_amount, 2
                ),
                reason="补偿核对:本地退款调用异常，但 PayPal 已受理退款，转入结算",
                partial=partial,
            )
            ok, settle_msg = settle_refund(
                order,
                actor=actor,
                source="reconcile_probe",
                refund_detail=accepted,
                refund_amount=refund_amount,
            )
            return ok, settle_msg or failure_reason
        # 确认未受理（或查询失败）→ 回退 paid（资金仍在，可再次申请）+ 留 refund_failed
        log_refund_event(
            session_id=order.session_id,
            user_id=order.user_id,
            actor=actor,
            event="refund_failed",
            order_id=order.order_id,
            amount=refund_amount,
            capture_id=capture_id,
            reason=failure_reason,
            partial=partial,
        )
        transition_order(
            order,
            OrderStatus.PAID,
            actor=actor,
            reason=failure_reason,
            reason_code="refund_failed",
        )
        return (
            False,
            failure_reason
            + "；PayPal 确认未受理退款，已回退 paid（资金仍在，可再次申请）",
        )

    refund_id = str((result or {}).get("refund_id") or "")

    # 3) 受理证据：refund_id 落到订单（逆向对账业务键）。这只代表「PayPal 已受理」，
    #    不代表资金到账 —— 终态迁移与金额累加在 settle_refund 确认真实终态后进行。
    if refund_id:
        order.refund_id = refund_id
        _save(order)

    # 4) 结算语义分派（三个入口收敛到 settle_refund）：
    #    immediate（demo/sandbox）—— 同进程内联 settle，把刚拿到的 PayPal result 作为
    #                               已确认终态直接结算，行为等价旧「即时落 refunded」。
    #    async（生产）           —— 受理即止，停在 refund_pending，等退款 webhook /
    #                               定时对账核验 PayPal 终态后再结算。
    if get_refund_settlement_mode() == "immediate":
        ok, settle_msg = settle_refund(
            order,
            actor=actor,
            source="inline_settlement",
            refund_id=refund_id,
            refund_detail=result,
            refund_amount=refund_amount,
        )
        return ok, settle_msg

    return (
        True,
        f"退款已受理（refund_id={refund_id or 'N/A'}），"
        "等待 PayPal 终态核验（webhook/对账）后结算",
    )


# ============================================================
# 远端事实探测（只观测，绝不迁移状态）
# ============================================================


def probe_remote_state(order: OrderRecord) -> dict[str, Any]:
    """按需向 PayPal 查询订单远端状态，用于人工核对「卡在 paying」的订单。

    三条铁律：
      1. **只读**：不 capture、不改状态、不动金额。唯一能进 paid 的路径仍然是
         回跳回调里的 capture + 金额守卫（D2 双门）。
      2. **不放在轮询热路径**：PayPal 有速率限制，15s 轮询会打爆配额；
         只在用户显式请求 reconcile 时调用。
      3. **失败可观测**：异常写 remote_probe_failed 审计，不影响订单状态。
    """
    from app.services.group_purchase.audit_log import (
        log_remote_order_probe,
        log_remote_probe_failed,
    )

    result: dict[str, Any] = {
        "checked": True,
        "ok": False,
        "matched": False,
        "remote_status": None,
        "local_status": order.status.value,
        "hint": "",
        "error": "",
    }
    if not order.paypal_token:
        result.update(checked=False, hint="订单没有 paypal_token，无法查询远端")
        return result

    try:
        from app.services.paypal_gateway import get_paypal_gateway

        remote = get_paypal_gateway().get_order(order.paypal_token)
        remote_status = str((remote or {}).get("status") or "")
        result.update(ok=True, remote_status=remote_status)
    except Exception as exc:
        result.update(error=f"{type(exc).__name__}: {exc}")
        log_remote_probe_failed(
            session_id=order.session_id,
            user_id=order.user_id,
            actor="user",
            order_id=order.order_id,
            error=result["error"],
        )
        return result

    # 本地状态与远端状态的一致性判断（仅用于提示，不触发任何补偿动作）
    if remote_status == "COMPLETED":
        matched = order.status in (
            OrderStatus.PAID,
            OrderStatus.REFUND_PENDING,
            OrderStatus.REFUNDED,
        )
        hint = (
            "远端已完成且本地一致"
            if matched
            else "远端已 COMPLETED 但本地仍未 paid：等待回跳 capture 落地（不会自动补单）"
        )
    elif remote_status == "APPROVED":
        matched = order.status == OrderStatus.PAYING
        hint = "远端已获买家批准，等待回跳执行 capture"
    elif remote_status in ("CREATED", "PAYER_ACTION_REQUIRED", "SAVED"):
        matched = order.status in (OrderStatus.PAYING, OrderStatus.EXPIRED)
        hint = "买家尚未完成支付"
    elif remote_status in ("VOIDED", "PAYER_ACTION_REQUIRED_CANCELLED"):
        matched = order.status in (OrderStatus.CANCELLED, OrderStatus.EXPIRED)
        hint = "远端订单已作废/取消"
    else:
        matched = False
        hint = f"未知远端状态：{remote_status}"

    result.update(matched=matched, hint=hint)
    log_remote_order_probe(
        session_id=order.session_id,
        user_id=order.user_id,
        actor="user",
        order_id=order.order_id,
        local_status=order.status.value,
        remote_status=remote_status,
        matched=matched,
        detail=hint,
    )
    return result


# ============================================================
# 退款结算（settlement）：受理 ≠ 到账，终态迁移统一入口
#   三个入口收敛到 settle_refund：
#     1. inline  —— refund_order 在 immediate 模式下同进程内联调用
#     2. webhook —— 退款 webhook 核验 PayPal 终态后调用
#     3. 对账任务 —— reconcile_pending_refunds 扫描 refund_pending 后调用
# ============================================================


def get_refund_settlement_mode() -> str:
    """退款结算语义开关：immediate（demo 内联结算）| async（生产等 webhook/对账）。

    优先读环境变量（测试可 monkeypatch / 部署可覆盖），回退集中配置，默认 immediate
    （demo/sandbox：沙盒 webhook 常不可靠，停在 refund_pending 会让演示卡死）。
    """
    raw = os.getenv("REFUND_SETTLEMENT", "").strip().lower()
    if raw in ("immediate", "async"):
        return raw
    try:
        from app.core.config import get_settings

        value = (get_settings().refund_settlement or "").strip().lower()
    except Exception:
        value = ""
    return value if value in ("immediate", "async") else "immediate"


def _probe_remote_refund_accepted(
    order: OrderRecord, capture_id: str
) -> dict[str, Any] | None:
    """API 异常后向 PayPal 查该 capture 的退款列表，核对是否已实际受理。

    「refund_initiated 有、refund_id 无」补偿闭环的查询落点：本地调用网络中断 /
    进程崩溃拿不到 refund_id 时，绝不凭「本地没拿到」就断定未退款 —— 资金可能已退。
    返回匹配的 COMPLETED 退款详情（dict），未受理 / 查询失败返回 None。
    """
    if not capture_id:
        return None
    try:
        from app.services.paypal_gateway import get_paypal_gateway

        refunds = get_paypal_gateway().list_capture_refunds(capture_id)
    except Exception as exc:
        logger.warning("probe capture refunds failed for %s: %s", order.order_id, exc)
        return None
    for item in refunds or []:
        if str(item.get("status") or "").upper() == "COMPLETED":
            return item
    return None


def _atomic_refund_persist(order: OrderRecord, audit_entry: Any) -> None:
    """PG 启用时把「订单退款终态 + refund_succeeded 审计」原子落库。

    消除崩溃窗口：JSONL 主链路已在 transition_order（订单）与 log_refund_event
    （审计）分别落盘；这里只补 PG 旁路副本的原子性，让副本里状态与证据同事务可见。
    PG 未启用（demo/测试）为 no-op。
    """
    try:
        from app.services.group_purchase.pg_store import (
            record_refund_settlement_atomic,
        )
    except Exception:
        return
    try:
        record_refund_settlement_atomic(order.to_dict(), audit_entry.to_dict())
    except Exception as exc:
        logger.warning("atomic refund persist failed for %s: %s", order.order_id, exc)


def settle_refund(
    order: OrderRecord,
    *,
    actor: str,
    source: str,
    refund_id: str = "",
    refund_amount: float | None = None,
    refund_detail: dict[str, Any] | None = None,
    query_api: Callable[[str], dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """退款终态结算：核验 PayPal 真实终态后迁移 refund_pending → refunded|paid。

    这是 inline / webhook / 对账三个入口的**唯一收敛点**：
      - refund_detail 提供（inline 内联刚拿到 API result）→ 直接采信；
      - 否则按 refund_id 向 PayPal 查询退款详情（webhook / 对账）。

    异步语义：PayPal status != COMPLETED 视为「未到账」，保持 refund_pending 继续等
    （受理 ≠ 到账）。只有确认 COMPLETED 才累加 refunded_amount、迁移终态、写
    refund_succeeded，并在 PG 启用时原子落库。

    幂等：已 refunded / 已按部分退款回 paid → 直接成功跳过，不重复迁移或记账。
    """
    from app.services.group_purchase.audit_log import log_refund_event

    if order.status == OrderStatus.REFUNDED:
        return True, "订单已全额退款（settle 幂等跳过）"
    if order.status == OrderStatus.PAID:
        return True, "订单已按部分退款回到 paid（settle 幂等跳过）"
    if order.status != OrderStatus.REFUND_PENDING:
        return (
            False,
            f"无法结算:订单状态为 {order.status.value}，只有 refund_pending 可结算",
        )

    # 确定退款详情：优先调用方传入（inline），否则按 refund_id 查 PayPal（webhook/对账）
    detail = refund_detail
    if detail is None and refund_id:
        try:
            if query_api is not None:
                detail = query_api(refund_id)
            else:
                from app.services.paypal_gateway import get_paypal_gateway

                detail = get_paypal_gateway().get_refund(refund_id)
        except Exception as exc:
            return False, f"查询 PayPal 退款终态失败:{type(exc).__name__}: {exc}"
    if detail is None:
        return False, "无法结算:缺少 refund_id 且未提供退款详情，无法核验 PayPal 终态"

    remote_status = str((detail or {}).get("status") or "").upper()
    rid = str((detail or {}).get("refund_id") or refund_id or "")
    # PayPal 未到账（受理 ≠ 到账）→ 不结算，保持 refund_pending 继续等待
    if remote_status and remote_status != "COMPLETED":
        return (
            False,
            f"退款未到账（PayPal status={remote_status}），保持 refund_pending 继续等待",
        )

    # 金额：优先 PayPal 返回的实退金额，回退调用方传入
    amount = refund_amount
    if (detail or {}).get("amount"):
        try:
            amount = float(detail["amount"])
        except (TypeError, ValueError):
            pass
    if amount is None or amount <= 0:
        return False, "无法结算:退款金额缺失或非法，拒绝落终态"

    paid_amount = _paid_amount(order)
    total_refunded = round(float(order.refunded_amount or 0.0) + amount, 2)
    capture_id = order.capture_id or ""
    partial = _amount_to_cents(total_refunded) < _amount_to_cents(paid_amount)

    # 更新退款证据（transition_order 内部 _save 会一并落盘）
    order.refund_id = rid or order.refund_id
    order.refunded_amount = total_refunded
    order.refunded_at = datetime.now(timezone.utc).isoformat()

    if partial:
        target = OrderStatus.PAID
        reason_code = "partial_refund_completed"
        shift_reason = (
            f"部分退款到账 {amount:.2f}（累计已退 {total_refunded:.2f} / "
            f"原支付 {paid_amount:.2f}），剩余可退 "
            f"{round(paid_amount - total_refunded, 2):.2f}（settle via {source}）"
        )
    else:
        target = OrderStatus.REFUNDED
        reason_code = "refund_succeeded"
        shift_reason = (
            f"退款到账 {amount:.2f}，refund_id={rid or 'N/A'}（settle via {source}）"
        )

    ok, shift_msg = transition_order(
        order,
        target,
        actor=actor,
        reason=shift_reason,
        reason_code=reason_code,
    )
    if not ok:
        log_refund_event(
            session_id=order.session_id,
            user_id=order.user_id,
            actor=actor,
            event="refund_failed",
            order_id=order.order_id,
            amount=amount,
            capture_id=capture_id,
            refund_id=rid,
            reason=f"退款已到账但状态迁移失败:{shift_msg}",
            partial=partial,
        )
        return False, shift_msg

    # transition_order 已写 order_status_changed 审计（from=refund_pending），
    # 这里只补资金流事件 refund_succeeded（refund_id 是逆向对账业务键）。
    entry = log_refund_event(
        session_id=order.session_id,
        user_id=order.user_id,
        actor=actor,
        event="refund_succeeded",
        order_id=order.order_id,
        amount=amount,
        capture_id=capture_id,
        refund_id=rid,
        refunded_total=total_refunded,
        reason=shift_reason,
        partial=partial,
    )
    # PG 启用时把订单终态 + refund_succeeded 审计放进同一事务（消除崩溃窗口）
    _atomic_refund_persist(order, entry)
    return True, shift_reason


def _load_pending_refund_ids_from_pg() -> list[str] | None:
    """PG 可用时精准查待对账订单 id；否则返回 None（调用方降级全量扫内存）。

    阶段1演进的对账主源切换（2026-12-06）：定时对账从「全量扫内存」升级为「PG 精准查」
    （真实生产形态：定时任务扫数据库）。只返回 order_id 列表，settle 仍操作内存
    OrderRecord —— 不破坏 JSONL 主链路。PG 未启用/查询失败一律返回 None 降级。
    """
    try:
        from app.services.group_purchase.pg_store import (
            load_pending_refund_order_ids,
            pg_enabled,
        )

        if not pg_enabled():
            return None
        return load_pending_refund_order_ids()
    except Exception as exc:
        logger.warning(
            "pg pending-refund lookup failed, falling back to memory scan: %s", exc
        )
        return None


def reconcile_pending_refunds(
    *, query_api: Callable[[str], dict[str, Any]] | None = None
) -> int:
    """对账任务：扫描 refund_pending 订单，向 PayPal 核验真实终态后 settle。

    补偿闭环入口（可挂在启动对账 / 定时任务 / 手动触发）：
      - 有 refund_id → 按 id 查 PayPal 退款详情核验；
      - refund_initiated 有但 refund_id 无 → 查 capture 退款列表核对是否已实际退款。
    返回成功结算的订单数。查询失败 / 未到账的订单保持 refund_pending（不假装成功）。
    """
    # 对账主源（阶段1演进）：PG 可用时精准查待对账订单（定时任务扫数据库，生产形态）；
    # PG 不可用/查询失败 → 降级全量扫内存（demo/离线行为不变）。
    pending_ids = _load_pending_refund_ids_from_pg()
    with _orders_lock:
        if pending_ids is not None:
            # PG 主源：只结算 PG 报告的 pending 订单，从内存注册表取同一对象，
            # 保证 settle_refund 操作主链路 OrderRecord（transition_order/_save 写 JSONL）。
            pending = [_orders[oid] for oid in pending_ids if oid in _orders]
        else:
            # 降级：无 PG（demo/离线/PG 故障）→ 全量扫内存，与改造前行为一致
            pending = [
                o for o in _orders.values() if o.status == OrderStatus.REFUND_PENDING
            ]

    settled = 0
    for order in pending:
        rid = order.refund_id or ""
        detail: dict[str, Any] | None = None
        if rid:
            try:
                if query_api is not None:
                    detail = query_api(rid)
                else:
                    from app.services.paypal_gateway import get_paypal_gateway

                    detail = get_paypal_gateway().get_refund(rid)
            except Exception as exc:
                logger.warning(
                    "reconcile get_refund failed for %s: %s", order.order_id, exc
                )
                continue
        else:
            # refund_id 缺失：查 capture 退款列表，核对 PayPal 是否已实际退款
            detail = _probe_remote_refund_accepted(order, order.capture_id or "")
            if detail is None:
                continue
            rid = str(detail.get("refund_id") or "")

        ok, _msg = settle_refund(
            order,
            actor="reconcile_task",
            source="reconcile_task",
            refund_id=rid,
            refund_detail=detail,
            query_api=query_api,
        )
        if ok:
            settled += 1
    return settled


