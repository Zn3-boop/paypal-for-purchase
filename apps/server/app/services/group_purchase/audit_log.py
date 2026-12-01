"""决策审计日志 —— 记录所有采购决策的完整轨迹。

对应执行清单 I 模块：
  I1 日志 schema
  I2 五个埋点（装饰器形式）
  I3 审计台账 UI（前端调用此 API 读取）

持久化：基于文件的 JSONL 格式（每行一条日志），便于查询和分析。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from app.paths import data_dir

# PG 结构化副本为旁路写入：psycopg 缺失 / DATABASE_URL 未配置时，
# 哨兵置 None，审计日志退化为纯 JSONL —— PG 绝不能反过来卡审计主链路。
try:
    from app.services.group_purchase.pg_store import insert_audit
except Exception:  # pragma: no cover
    insert_audit = None

logger = logging.getLogger(__name__)

AuditEventType = Literal[
    "constraint_changed",       
    "plan_generated",           
    "cart_modified",            
    "review_confirmed",         
    "payment_completed",        
    "conflict_detected",        
    "budget_violated",          
    "fallback_triggered",       
    "order_status_changed",     
    "payment_amount_mismatch",
    # 统一入口 / 支付 Agent 链路事件（单人 & 团购共用同一套时间轴）：
    #   intent_submitted —— 用户在同一个 Agent 提问框提交需求（含 Channel3 检索关键词）
    #   payment_started  —— 支付 Agent 已向 PayPal 建单（订单号 / 金额 / 来源）
    #   payment_failed   —— 支付 Agent 建单或捕获失败（失败也要留痕，不能静默消失）
    "intent_submitted",
    "payment_started",
    "payment_failed",
    # P1-1 支付前 offer 重校验（2026-11-14）：三态 + 失败态独立成事件，
    #   不混入 budget_violated —— 价差/缺货是「外部事实」，预算超支是「内部约束」，
    #   审计时间线必须能区分「商家改价被拦截」与「预算不够被拦截」。
    "offer_revalidated",     # 回源成功且价差/库存均 OK → 放行（留证据）
    "offer_unavailable",     # 回源后发现缺货/下架 → 拦截（外部事实）
    "offer_price_changed",   # 回源后发现价差超阈值 → 拦截（外部事实）
    "offer_recheck_failed",  # 回源本身失败（网络/证书）→ 默认拦截，配 FAIL_OPEN 才放行
    # P1-3 检索限流（2026-11-15）：Channel3 返回 429 或被限流冷却拦截 → 降级本地目录。
    # 独立成事件，区别于 fallback_triggered —— 429 是「上游忙」的可恢复节流，不是故障
    "channel3_rate_limited",
    # P0 订单归属（2026-12-01）：PayPal 回跳携带的 session_id 与订单归属不一致 →
    # 拒绝 capture 并留痕。攻击场景：拿到别人的审批链接试图认领他人订单。
    "order_ownership_violation",
    # 退款链路（2026-12-01）：paid → refund_pending → refunded 的完整证据。
    #   refund_initiated —— 已向 PayPal 提交退款请求（含 capture_id / 金额）
    #   refund_succeeded —— 退款成功（含 refund_id / 实际退款金额）
    #   refund_failed    —— 退款失败/被拒（订单回退 paid，可再次申请）
    "refund_initiated",
    "refund_succeeded",
    "refund_failed",
    # 用户主动查单时按需拉取远端事实（不改变本地状态，只留观测证据）
    "remote_order_probe",
    "remote_probe_failed",
    # 历史订单补偿（2026-12-01）：已付但 capture_id 缺失的订单，从 PayPal 权威 capture 回填。
    # 只补证据、不改状态机，且必须在远端确认 COMPLETED 后才落库 —— 证据恢复，不是凭空造。
    "capture_backfilled",
]


@dataclass
class AuditLogEntry:
    """单条审计日志。
    
    I1: 日志 schema 定义
    """
    timestamp: str
    round_num: int
    event: AuditEventType
    session_id: str
    user_id: str
    actor: str
    data: dict[str, Any] = field(default_factory=dict)
    constraint_snapshot: list[dict] | None = None
    plan_snapshot: list[dict] | None = None
    
    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "round_num": self.round_num,
            "event": self.event,
            "session_id": self.session_id,
            "user_id": self.user_id,
            "actor": self.actor,
            "data": self.data,
            "constraint_snapshot": self.constraint_snapshot,
            "plan_snapshot": self.plan_snapshot,
        }
    
    def to_json_line(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


class AuditLogger:
    """会话级审计日志管理器。"""
    
    def __init__(self, store_dir: str = ""):
        self.store_dir = store_dir or str(data_dir("AUDIT_LOG_STORE_DIR", "audit_logs"))
        os.makedirs(self.store_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._log_cache: dict[str, list[AuditLogEntry]] = {}
    
    def _get_log_file_path(self, user_id: str) -> Path:
        user_dir = os.path.join(self.store_dir, user_id)
        os.makedirs(user_dir, exist_ok=True)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return Path(user_dir) / f"audit_{today}.jsonl"
    
    def log(
        self,
        session_id: str,
        user_id: str,
        actor: str,
        event: AuditEventType,
        data: dict[str, Any] | None = None,
        constraint_snapshot: list[dict] | None = None,
        plan_snapshot: list[dict] | None = None,
        round_num: int | None = None,
    ) -> AuditLogEntry:
        entry = AuditLogEntry(
            timestamp=datetime.now(timezone.utc).isoformat(),
            round_num=round_num or 0,
            event=event,
            session_id=session_id,
            user_id=user_id,
            actor=actor,
            data=data or {},
            constraint_snapshot=constraint_snapshot,
            plan_snapshot=plan_snapshot,
        )
        
        with self._lock:
            self._log_cache.setdefault(session_id, []).append(entry)
            
            log_file = self._get_log_file_path(user_id)
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(entry.to_json_line() + "\n")
        
        # 双写：PG 结构化副本（旁路写入，失败静默降级，JSONL 仍是主链路）
        if insert_audit is not None:
            try:
                insert_audit(entry.to_dict())
            except Exception as exc:  # pragma: no cover - 审计旁路绝不阻塞主链路
                logger.warning("PG audit write failed, JSONL remains: %s", exc)
        return entry
    
    def _store_user_dirs(self, user_id: str | None) -> list[str]:
        """列出需要扫描的用户目录（指定 user_id 时只扫该目录）。"""
        if user_id:
            return [os.path.join(self.store_dir, user_id)]
        if not os.path.isdir(self.store_dir):
            return []
        return [
            os.path.join(self.store_dir, name)
            for name in sorted(os.listdir(self.store_dir))
            if os.path.isdir(os.path.join(self.store_dir, name))
        ]

    def _read_from_disk(
        self,
        session_id: str | None = None,
        user_id: str | None = None,
        event_type: AuditEventType | None = None,
    ) -> list[AuditLogEntry]:
        """直接扫描 JSONL 日志文件（进程重启后内存缓存为空时使用）。

        不传 user_id 时会遍历所有用户目录 —— 否则「按 session 查时间轴」在重启后
        只能命中内存缓存，磁盘上有记录却查不出来。
        """
        results: list[AuditLogEntry] = []
        for user_dir in self._store_user_dirs(user_id):
            if not os.path.isdir(user_dir):
                continue
            for log_file in sorted(Path(user_dir).glob("audit_*.jsonl")):
                try:
                    with open(log_file, "r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                data = json.loads(line)
                                entry = AuditLogEntry(**data)
                            except (json.JSONDecodeError, TypeError):
                                continue
                            if session_id and entry.session_id != session_id:
                                continue
                            if event_type and entry.event != event_type:
                                continue
                            results.append(entry)
                except OSError:
                    continue
        results.sort(key=lambda x: x.timestamp)
        return results

    def get_logs(
        self,
        session_id: str | None = None,
        user_id: str | None = None,
        event_type: AuditEventType | None = None,
        limit: int = 100,
    ) -> list[AuditLogEntry]:
        """按会话/用户/事件类型读取审计日志（时间正序，仅保留最近 limit 条）。

        缓存未命中（例如刚重启后端）时回落到 JSONL 磁盘扫描，并把结果回填缓存，
        保证「📜 审计时间轴」在重启后依然完整可见。
        """
        with self._lock:
            if session_id and session_id in self._log_cache:
                results = self._log_cache[session_id]
                if event_type:
                    results = [e for e in results if e.event == event_type]
                return results[-limit:]

            results = self._read_from_disk(
                session_id=session_id,
                user_id=user_id,
                event_type=event_type,
            )
            if session_id and results:
                # 回填缓存（按时间正序），后续轮询不再扫盘
                self._log_cache[session_id] = results[-500:]
            return results[-limit:]
    
    def get_session_timeline(self, session_id: str) -> list[AuditLogEntry]:
        return self.get_logs(session_id=session_id, limit=200)

    def has_event(
        self,
        session_id: str,
        event: AuditEventType,
        order_id: str | None = None,
        *,
        limit: int = 1000,
    ) -> bool:
        """该会话是否已存在某事件（可按 order_id 精确匹配）—— 幂等写审计的前置判断。

        为什么需要：状态机层「目标状态 == 当前状态 → 静默放行」只能防止状态重复迁移，
        挡不住「先写 payment_completed、再翻状态」这两步之间的重复回调/并发：
        审计是 append-only，重复追加会让 payment_completed 计数不可信。

        这是「至少一次送达」语义下的应用层兜底；生产化时同一约束会下沉为数据库
        唯一索引（session_id + event + data->>'order_id'），这里只做进程内/磁盘查重。
        """
        entries = self.get_logs(session_id=session_id, event_type=event, limit=limit)
        if order_id is None:
            return bool(entries)
        target = str(order_id)
        return any(str(e.data.get("order_id") or "") == target for e in entries)
    
    def clear_session_cache(self, session_id: str) -> None:
        with self._lock:
            self._log_cache.pop(session_id, None)


_global_logger: AuditLogger | None = None
_logger_lock = threading.Lock()


def get_audit_logger() -> AuditLogger:
    global _global_logger
    if _global_logger is None:
        with _logger_lock:
            if _global_logger is None:
                _global_logger = AuditLogger()
    return _global_logger


# ============================================================
# 便捷函数（五个埋点）
# ============================================================

def log_constraint_change(
    session_id: str,
    user_id: str,
    actor: str,
    change_type: str,
    constraint_id: str | None = None,
    old_value: dict | None = None,
    new_value: dict | None = None,
    all_constraints: list[dict] | None = None,
) -> AuditLogEntry:
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="constraint_changed",
        data={
            "change_type": change_type,
            "constraint_id": constraint_id,
            "old_value": old_value,
            "new_value": new_value,
        },
        constraint_snapshot=all_constraints,
    )


def log_plan_generation(
    session_id: str,
    user_id: str,
    actor: str,
    plan_id: str,
    items: list[dict],
    total: float,
    trade_offs: list[str] | None = None,
    risks: list[str] | None = None,
    all_constraints: list[dict] | None = None,
) -> AuditLogEntry:
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="plan_generated",
        data={
            "plan_id": plan_id,
            "total": total,
            "item_count": len(items),
            "trade_offs": trade_offs or [],
            "risks": risks or [],
        },
        plan_snapshot=items,
        constraint_snapshot=all_constraints,
    )


def log_cart_modification(
    session_id: str,
    user_id: str,
    actor: str,
    modification_type: str,
    item_ids: list[str] | None = None,
    old_total: float | None = None,
    new_total: float | None = None,
) -> AuditLogEntry:
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="cart_modified",
        data={
            "modification_type": modification_type,
            "item_ids": item_ids or [],
            "old_total": old_total,
            "new_total": new_total,
        },
    )


def log_review_confirmation(
    session_id: str,
    user_id: str,
    actor: str,
    final_items: list[dict],
    final_total: float,
    split_preview: dict | None = None,
    risks_acknowledged: bool = False,
    order_id: str | None = None,
    plan_id: str | None = None,
) -> AuditLogEntry:
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="review_confirmed",
        data={
            "final_total": final_total,
            "item_count": len(final_items),
            "split_preview": split_preview,
            "risks_acknowledged": risks_acknowledged,
            "order_id": order_id,
            "plan_id": plan_id,
        },
        plan_snapshot=final_items,
    )


def log_payment_completion(
    session_id: str,
    user_id: str,
    actor: str,
    order_id: str,
    payment_method: str,
    final_total: float,
    split_details: list[dict] | None = None,
) -> AuditLogEntry:
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="payment_completed",
        data={
            "order_id": order_id,
            "payment_method": payment_method,
            "final_total": final_total,
            "split_details": split_details or [],
        },
    )


def log_order_status_changed(
    session_id: str,
    user_id: str,
    actor: str,
    order_id: str,
    from_status: str,
    to_status: str,
    reason: str | None = None,
    reason_code: str | None = None,
) -> AuditLogEntry:
    """写 order_status_changed 审计事件（第 9 个埋点，H1 状态机转移时调用）。

    data 携带 from_status / to_status / reason / reason_code，是订单生命周期的时间轴证据。
    reason_code 是机器可读原因码（如 expired→paid 的
    ``remote_completed_after_local_expiry``），供回放/grep 复算「本地推断被外部事实推翻」。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="order_status_changed",
        data={
            "order_id": order_id,
            "from_status": from_status,
            "to_status": to_status,
            "reason": reason,
            "reason_code": reason_code,
        },
    )


def log_conflict_detection(
    session_id: str,
    user_id: str,
    actor: str,
    conflicts: list[dict],
    suggestion: str | None = None,
) -> AuditLogEntry:
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="conflict_detected",
        data={
            "conflict_count": len(conflicts),
            "conflicts": conflicts,
            "suggestion": suggestion,
        },
    )


def log_budget_violation(
    session_id: str,
    user_id: str,
    actor: str,
    budget_limit: float,
    actual_total: float,
    resolution: str,
) -> AuditLogEntry:
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="budget_violated",
        data={
            "budget_limit": budget_limit,
            "actual_total": actual_total,
            "resolution": resolution,
        },
    )


def log_fallback_trigger(
    session_id: str,
    user_id: str,
    actor: str,
    reason: str,
    suggested_action: str | None = None,
) -> AuditLogEntry:
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="fallback_triggered",
        data={
            "reason": reason,
            "suggested_action": suggested_action,
        },
    )


def log_payment_amount_mismatch(
    session_id: str,
    user_id: str,
    actor: str,
    order_id: str,
    captured_amount: float,
    expected_amount: float,
    paypal_token: str,
) -> AuditLogEntry:
    """写 D2 副门金额不匹配告警事件（独立于 budget_violated）。

    这是金额被篡改（captured_amount != order.total）的审计证据，
    性质与 D2 主门预算超支完全不同，必须用独立事件区分，
    否则审计时间线会把"金额被改"隐匿在预算超支里，形成审计盲区。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="payment_amount_mismatch",
        data={
            "order_id": order_id,
            "captured_amount": round(float(captured_amount), 2),
            "expected_amount": round(float(expected_amount), 2),
            "paypal_token": paypal_token,
        },
    )


def log_intent_submitted(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    query: str,
    mode: str,
    extracted_count: int = 0,
    source: str = "agent_composer",
) -> AuditLogEntry:
    """统一入口留痕：一个提问框同时服务单人购买与团购。

    query 是真正传给 Channel3 的检索关键词（不是二次改写过的词），
    这样审计时间轴能回答用户那句「你到底是按哪个关键词推荐的」。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="intent_submitted",
        data={
            "query": query,
            "mode": mode,
            "extracted_count": extracted_count,
            "entry": source,
        },
    )


def log_payment_event(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    event: Literal["payment_started", "payment_failed"],
    order_id: str = "",
    paypal_order_id: str = "",
    amount: float | None = None,
    currency: str = "USD",
    item_name: str = "",
    mode: str = "",
    source: str = "",
    reason: str = "",
    business_order_id: str = "",
) -> AuditLogEntry:
    """支付 Agent 建单 / 失败留痕：成功与失败都必须能在审计时间轴看到。

    失败不是噪声：`capture_failed` / `failed` 是「这笔支付尝试真实发生过」的证据，
    用户要求「哪怕显示创建失败」也要有一条记录。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event=event,
        data={
            "order_id": business_order_id or order_id,
            "paypal_order_id": paypal_order_id,
            "amount": round(float(amount), 2) if amount is not None else None,
            "currency": currency,
            "item_name": item_name,
            "mode": mode,
            "source": source,
            "reason": reason,
        },
    )
def log_offer_revalidated(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    item_count: int,
    snapshot_total: float,
    live_total: float,
    items: list[dict],
) -> AuditLogEntry:
    """P1-1 重校验放行证据（offer_revalidated）。

    为什么放行也要留痕：支付前回源成功且价差/库存均 OK，是一条「我们确实在
    支付前核对过」的事实。没有它，审计时间线上就看不到这笔支付「经过回源」，
    出现「快照价与实扣价不一致」时无法自证核对过。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="offer_revalidated",
        data={
            "item_count": item_count,
            "snapshot_total": round(float(snapshot_total), 2),
            "live_total": round(float(live_total), 2),
            "items": items,
        },
    )


def log_offer_unavailable(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    item_ids: list[str],
    item_names: list[str],
    cart_total: float,
) -> AuditLogEntry:
    """P1-1 缺货/下架拦截（offer_unavailable）：外部事实，独立于预算事件。"""
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="offer_unavailable",
        data={
            "item_ids": item_ids,
            "item_names": item_names,
            "cart_total": round(float(cart_total), 2),
        },
    )


def log_offer_price_changed(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    changes: list[dict],
    snapshot_total: float,
    live_total: float,
    basket_rise_pct: float | None,
    max_single_rise: float,
    max_basket_rise: float,
    cart_total: float,
) -> AuditLogEntry:
    """P1-1 价差超阈值拦截（offer_price_changed）。

    changes 每项含 id/name/snapshot_price/live_price/single_rise_pct：
    审计流水可直接复算「哪件涨了多少、超没超阈值」。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="offer_price_changed",
        data={
            "changes": changes,
            "snapshot_total": round(float(snapshot_total), 2),
            "live_total": round(float(live_total), 2),
            "basket_rise_pct": round(float(basket_rise_pct), 4)
            if basket_rise_pct is not None else None,
            "max_single_rise": max_single_rise,
            "max_basket_rise": max_basket_rise,
            "cart_total": round(float(cart_total), 2),
        },
    )


def log_offer_recheck_failed(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    error: str,
    fail_open: bool,
    message: str,
) -> AuditLogEntry:
    """P1-1 回源失败留痕（offer_recheck_failed）。

    默认 fail-closed（无法确认 → 拦截支付）；显式配 FAIL_OPEN 才放行。
    事件必须记录「采取了哪个语义」—— 否则审计无法区分「没拦」是配置还是疏漏。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="offer_recheck_failed",
        data={
            "error": error,
            "fail_open": bool(fail_open),
            "message": message,
        },
    )


def log_ownership_violation(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    order_id: str,
    claimed_session_id: str,
    actual_session_id: str,
    surface: str,
    paypal_token: str = "",
) -> AuditLogEntry:
    """写订单归属冲突事件（order_ownership_violation）。

    记录在**订单真实归属的会话**上（而不是声称者的会话）：受害者需要看到
    「有人拿着我的订单号/回跳链接试图认领」的证据；声称者那边不留痕也拿不到
    任何订单信息。claimed/actual 两个字段保证审计可复算「谁声称、订单属于谁」。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="order_ownership_violation",
        data={
            "order_id": order_id,
            "claimed_session_id": claimed_session_id,
            "actual_session_id": actual_session_id,
            "surface": surface,
            "paypal_token": paypal_token,
        },
    )


def log_refund_event(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    event: Literal["refund_initiated", "refund_succeeded", "refund_failed"],
    order_id: str,
    amount: float,
    capture_id: str = "",
    refund_id: str = "",
    refunded_total: float | None = None,
    reason: str = "",
    partial: bool = False,
) -> AuditLogEntry:
    """退款三态留痕：提交 / 成功 / 失败。

    退款是**逆向资金流**，与正向 capture 同等证据等级：
      - capture_id 证明「这笔钱原来确实扣过」；
      - refund_id 是 PayPal 侧可对账的退款单号；
      - partial 标记部分退款（金额 < 原支付金额），对账时需要单独轧账。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event=event,
        data={
            "order_id": order_id,
            "amount": round(float(amount), 2),
            "capture_id": capture_id,
            "refund_id": refund_id,
            "refunded_total": round(float(refunded_total), 2)
            if refunded_total is not None else None,
            "partial": bool(partial),
            "reason": reason,
        },
    )


def log_remote_order_probe(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    order_id: str,
    local_status: str,
    remote_status: str,
    matched: bool,
    detail: str = "",
) -> AuditLogEntry:
    """用户主动查单时的远端观测证据（remote_order_probe）。

    主动查询**只观测、不迁移状态**：远端 COMPLETED 但本地仍 paying 时，
    真正落 paid 的唯一入口仍是 PayPal 回跳的 capture + 金额守卫。
    这样做避免「查单接口顺带扣款」这种副作用。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="remote_order_probe",
        data={
            "order_id": order_id,
            "local_status": local_status,
            "remote_status": remote_status,
            "matched": bool(matched),
            "detail": detail,
        },
    )


def log_remote_probe_failed(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    order_id: str,
    error: str,
) -> AuditLogEntry:
    """远端探测失败（网络/凭据/超时）：诚实记录「这次没查到」，不假装匹配。"""
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="remote_probe_failed",
        data={"order_id": order_id, "error": error},
    )


def log_capture_backfilled(
    session_id: str,
    user_id: str,
    actor: str,
    *,
    order_id: str,
    capture_id: str,
    captured_amount: float | None,
    paypal_token: str,
) -> AuditLogEntry:
    """历史订单补偿：已付但 capture_id 缺失，从 PayPal 权威 capture 回填（capture_backfilled）。

    只补证据、不改状态机：订单本就是 paid，回填的是退款守卫缺的那条「钱确实扣过」的
    本地证据。必须在远端确认 COMPLETED 后才落库，与凭空造证据划清界限。
    与当初那次 refund_failed（守卫 fail-closed）在时间轴上形成前后对照。
    """
    logger = get_audit_logger()
    return logger.log(
        session_id=session_id,
        user_id=user_id,
        actor=actor,
        event="capture_backfilled",
        data={
            "order_id": order_id,
            "capture_id": capture_id,
            "captured_amount": round(float(captured_amount), 2)
            if captured_amount is not None
            else None,
            "paypal_token": paypal_token,
        },
    )

