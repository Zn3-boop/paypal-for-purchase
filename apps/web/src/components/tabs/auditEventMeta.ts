/** 事件元数据：图标、颜色、中文标签。五个核心事件高亮（审计时间轴与订单详情共用）。 */
export const EVENT_META: Record<string, { icon: string; color: string; label: string; core: boolean }> = {
  constraint_changed: { icon: '📋', color: '#60A5FA', label: '约束变更', core: true },
  plan_generated: { icon: '🗺️', color: '#34D399', label: '方案生成', core: true },
  cart_modified: { icon: '🛒', color: '#FBBF24', label: '购物车修改', core: false },
  review_confirmed: { icon: '✅', color: '#F97316', label: '人工确认', core: true },
  payment_completed: { icon: '💳', color: '#A78BFA', label: '支付完成', core: true },
  conflict_detected: { icon: '⚔️', color: '#F87171', label: '冲突检测', core: false },
  budget_violated: { icon: '🚨', color: '#EF4444', label: '预算超限', core: false },
  fallback_triggered: { icon: '🔁', color: '#9CA3AF', label: '降级触发', core: false },
  order_status_changed: { icon: '🔄', color: '#60A5FA', label: '订单状态变更', core: false },
  // 统一入口 + 支付留痕（payment_started / payment_failed 与订单档案里的同名单号互相对应）
  intent_submitted: { icon: '⌨️', color: '#38BDF8', label: '需求提交', core: false },
  payment_started: { icon: '🚀', color: '#22D3EE', label: '支付发起', core: false },
  payment_failed: { icon: '⚠️', color: '#FB7185', label: '支付失败', core: false },
  payment_cancelled: { icon: '🚫', color: '#F59E0B', label: '支付取消', core: false },
  payment_amount_mismatch: { icon: '🚧', color: '#F87171', label: '实扣不符', core: false },
  // P1-1 支付前 offer 重校验（2026-11-14）：拦截类事件用 🚫，放行证据用 ✅
  offer_revalidated: { icon: '✅', color: '#34D399', label: 'Offer 复核通过', core: false },
  offer_unavailable: { icon: '🛑', color: '#EF4444', label: '商品缺货拦截', core: false },
  offer_price_changed: { icon: '💰', color: '#F97316', label: '价格变动拦截', core: false },
  offer_recheck_failed: { icon: '⛔', color: '#EF4444', label: '复核失败拦截', core: false },
  // P1-3 检索限流（2026-11-15）：上游 429 → 显式降级，冷却后自动恢复
  channel3_rate_limited: { icon: '⏳', color: '#FBBF24', label: '检索限流降级', core: false },
  // 逆向资金流（退款）：与正向 capture 同等证据等级，三态全留痕
  refund_initiated: { icon: '↩️', color: '#FBBF24', label: '退款提交', core: false },
  refund_succeeded: { icon: '💸', color: '#A78BFA', label: '退款完成', core: false },
  refund_failed: { icon: '⚠️', color: '#FB7185', label: '退款失败', core: false },
  // 归属校验：跨会话资金操作被拒（只留痕，不阻断主链路可观测）
  ownership_violation: { icon: '🛡️', color: '#EF4444', label: '归属校验拒绝', core: false },
  remote_order_probe: { icon: '🔍', color: '#38BDF8', label: '远端事实探测', core: false },
  remote_probe_failed: { icon: '⚠️', color: '#FB7185', label: '远端探测失败', core: false },
  order_ownership_violation: { icon: '🛡️', color: '#EF4444', label: '归属校验拒绝', core: false },
  // 历史订单补偿：已付但缺 capture 证据，从 PayPal 权威 capture 回填（只补证据、不改状态机）
  capture_backfilled: { icon: '🧾', color: '#F59E0B', label: '扣款凭证回填', core: false },
}