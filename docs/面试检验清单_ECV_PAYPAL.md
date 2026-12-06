# ECV-PayPal 面试检验清单（25 题 + 设计思路标注 + 代码索引）

> 用法：先盖住代码和答案自己讲，再照代码核对——答案必须能在代码里找到证据。
> 权重：架构设计 40% / 实现细节 25% / 故障与测试 20% / 开放扩展 15%。
> 标注【★设计思路】=这个答案必须按「一句话意图 → 备选方案及否决理由 → 代价 → 如何验证」四段讲，不能只讲实现。
> 全部代码片段直接截取自仓库当前提交（2026-11，HEAD `3f745cf`）。

---

## 覆盖映射：你的 20 题 → 本文档题号

| 你的原题 | 本文档 | 设计思路 |
|---|---|---|
| 1 时序图/七子图 | Q1 | ★ |
| 2 为什么七节点 | Q2 | ★ |
| 3 渐进式授权信任分 | Q3 | ★ |
| 4 HITL 闸门 | Q4 | ★ |
| 5 订单状态机 | Q5 | ★ |
| 6 证据分级记忆 | Q6 | ★ |
| 7 PayPal Orders v2 选型 | Q7 | ★ |
| 8 Webhook 验签 | Q8 | |
| 9 幂等设计 | Q9 | ★ |
| 10 主动查单 | Q10 | |
| 11 金额边界 | Q11 | |
| 12 退款/取消流程 | Q12 | |
| 13 质量门 sat=122/unsat=0 | Q13 | ★ |
| 14 20→30 句扩展 | Q14 | |
| 15 假 unsat 预过滤 | Q15 | ★ |
| 16 21 bad case→7 类 | Q16 | |
| 17 MMR 重排 λ 曲线 | Q17 | ★ |
| 18 幂等测试写法 | Q18 | |
| 19 多层防线兜底 | Q19 | ★ |
| 20 沙盒 vs 生产 | Q20 | |
| 补：整体链路/信任分演化闭环 | Q21 | |
| 补：支付证据 vs 普通记忆 | Q22 | |
| 补：Channel3 检索韧性（熔断/限流） | Q23 | |
| 补：会话与订单持久化（JSONL+PG） | Q24 | |
| 补：开放扩展（量大/换生产） | Q25 | |

---

## 一、架构与整体设计（Q1-Q6）

### Q1【基础】画出完整时序图：用户说"帮我买 X"到支付完成，经过哪些节点？七个子图节点各自职责？【对应原题 1】【★设计思路】
**考察**：能否把「LLM 语义层 → 授权判定层 → 网关层 → 状态机 → 审计」讲成一条可审计的链。

**代码索引**——七节点定义（直接截取自 `payment_agent/nodes.py` 头部契约）：
```python
# apps/server/app/services/payment_agent/nodes.py —— 支付子图节点契约
"""
  1. parse_intent      LLM 解析"帮我买个适合周五晚上听的唱片" -> {品类,预算,场景}
  2. taste_select      调 shopper.rank_candidates（L1 Channel3 真实搜索 -> 降级 L2）
  3. authority_check   授权判定：信任分 + 长期目标 + 行为信号
  4. approval_gate     interrupt_before 挂起，用"为什么需要你确认"做审批上下文
  5. paypal_create     Orders v2 create (intent=CAPTURE)
  6. paypal_capture    capture + 落 decision trace
  7. explain          生成事后解释 + 回写信任分（A/B 级证据闸门）
"""
# 约束（对齐契约红线）：
#   - authority_check = 规则算边界 + LLM 写理由 的混合
#   - 信任分回写必须走 evidence.apply_evidence（A/B 级闸门）
#   - 失败绝不硬失败：任何单点异常降级空结果
```

四层职责（面试口头讲）：

| 节点 | 层 | 输入 → 输出 |
|---|---|---|
| parse_intent | 语义层 | 一句话 → shopping_intent {category,budget,scene} |
| taste_select | 检索层 | intent → rank_candidates → 候选池 |
| authority_check | 授权层 | 金额+信任分+目标/冲动信号 → ApprovalDecision |
| approval_gate | HITL | 判定 → interrupt_before 挂起等审批 |
| paypal_create | 网关层 | intent → Orders v2 create → approval_url |
| paypal_capture | 网关层 | order_id → capture → capture_id |
| explain | 审计层 | 全链路 → 解释 + trust_score 回写 |

**设计思路（60-90 秒版）**：
1）**意图**：让"钱怎么花出去的"每一步都有可回放证据——LLM 只负责语义，授权和钱的事实由规则和网关决定；
2）**备选**：单节点一把梭（LLM 直接调 PayPal）→ 否决（无法审计授权依据、信任分无回写点）；授权和创建合并 → 否决（HITL 需要框架级暂停点，合并后无法 interrupt）；
3）**代价**：节点多、每次都要透传 state，局部性能更重；
### Q2【进阶】为什么是七节点？当时怎么划分的？哪两个节点考虑过合并，为什么最后没合？【对应原题 2】【★设计思路】
**考察**：节点划分的边界感——不是拍脑袋拆，是按"能不能独立降级/独立审计"拆。

**代码索引**——可独立降级的节点证据：
```python
# nodes.py 头注释约束 + 实现里的降级路径
# 失败绝不硬失败：任何单点异常降级空结果。
# taste_select: L1 Channel3 真实搜索 -> 降级 L2（本地目录兜底）
# explain: LLM 失败 → 规则兜底（mock_rule 结构化解释）
```

**设计思路（60-90 秒版）**：
1）**意图**：按"职责是否可独立降级/可独立审计"划线——能单独降级就单独成节点；
2）**备选**：合并对象=approval_gate 与 paypal_create（"审批过了就直接创建，何必两跳"）→ 否决：approval_gate 是 `interrupt_before` 的挂起点，合并会导致"审批通过才创建"变成"先创建等审批"，未审批订单会提前占用网关侧 order id、污染审计链；合并对象二=authority_check 与 approval_gate → 否决：判定（纯函数、可单测）和挂起（框架副作用）必须分离；
3）**代价**：状态传递开销大，每个节点要防御性取 state 默认值；
4）**验证**：两节点合并后 `test_payment_agent.py` 的"未审批不得 capture"用例会失败——这就是边界存在的证明。

### Q3【进阶】渐进式授权引擎：信任分怎么计算（维度、权重、衰减）？阈值怎么定？被人为刷分怎么办？【对应原题 3】【★设计思路】
**考察**：会不会讲"分数怎么涨怎么跌"以及"安全默认值"。

**代码索引**——信任分演化参数 + 判定规则（直接截取）：
```python
# apps/server/app/services/paypal/authz.py
"""规则（ApprovalRule）：
  - every_time:      无条件需要人类审批（新用户默认）
  - under_threshold: 金额 ≤ threshold 且信任分数达标 → 自动放行
  - blocked:         命中用户设定的拦截规则（如"存钱买相机"目标约束）
设计约束：
  1. 默认行为永远是 every_time（安全优先，绝不默认放开）
  2. 阈值只减不增（每次新增真实交易记录后，信任可能提升，但上限由用户设定）
  3. 每次人类审批 = 一次"正确预测"样本；每次失败/退款 = 一次惩罚
"""
TRUST_INIT = float(os.getenv("PAYPAL_TRUST_INIT", "0.3"))              # 初始 0.3
TRUST_CORRECT_BONUS = float(os.getenv("PAYPAL_TRUST_BONUS", "0.08"))   # 成功 +0.08
TRUST_FAIL_PENALTY = float(os.getenv("PAYPAL_TRUST_PENALTY", "0.25"))  # 失败 -0.25
AUTO_THRESHOLD_DEFAULT = float(os.getenv("PAYPAL_AUTO_THRESHOLD", "20.0"))  # 自动授权上限 $20
AUTO_MIN_TRUST = float(os.getenv("PAYPAL_AUTO_MIN_TRUST", "0.6"))      # 信任分门槛 0.6

class ProgressiveAuthzEngine:
    @staticmethod
    def decide(*, amount, trust, blocked_rules=None, currency="USD") -> ApprovalDecision:
        # 1) 用户明确设定的拦截规则（目标约束记忆 / 冲动拦截）
        if blocked_rules:
            return ApprovalDecision(allow_auto=False, rule="blocked", ...)
        # 2) 默认：every_time（新用户或信任不足 → 每笔人工审批）
        if trust.trust_score < AUTO_MIN_TRUST or amount > trust.auto_threshold:
            return ApprovalDecision(allow_auto=False, rule="every_time", ...)
        # 3) under_threshold：信任达标且金额在阈值内 → 自动放行
        return ApprovalDecision(allow_auto=True, rule="under_threshold", ...)

    @staticmethod
    def after_result(trust, *, succeeded: bool) -> TrustProfile:
        """每次准确动作加分，失败/退款重罚（+0.08 / -0.25）。"""
        if succeeded:
            return TrustProfile(trust_score=min(1.0, trust.trust_score + TRUST_CORRECT_BONUS), ...)
        return TrustProfile(trust_score=max(0.0, trust.trust_score - TRUST_FAIL_PENALTY), ...)
```

**设计思路（60-90 秒版）**：
1）**意图**：把"agent 花钱的权限"从全有全无变成渐进式——历史准确率高才放宽自动授权，且默认永远 every_time；
2）**备选**：a) 固定阈值（$20 以下自动过）→ 否决：新用户没有历史，直接放开等于默认授权；b) 全人工审批 → 否决：退化成零自动化，agentic 价值消失；
3）**代价**：信任分是会话级内存（演示级），生产要持久化 + 防刷（目前加分上限 1.0 且失败惩罚 0.25 > 成功奖励 0.08，天然不对称，刷分一次失败就能打回——这是唯二的防线，诚实承认生产要加行为频率检测）；
4）**验证**：`test_payment_agent.py` 覆盖"新用户必须审批""信任达标后小额自动放行"。
### Q4【进阶】HITL 闸门在哪些场景触发？审批等待期间订单挂起还是取消？超时怎么办？【对应原题 4】【★设计思路】
**考察**：人工审批的状态语义。

**代码索引**——状态机 + 守卫（直接截取）：
```python
# apps/server/app/services/group_purchase/order_lifecycle.py
class OrderStatus(str, Enum):
    DRAFT = "draft"            # 已创建订单记录，等待人工复核
    CONFIRMED = "confirmed"    # 人工复核通过（review_confirmed 事件已落审计）
    PAYING = "paying"          # 已向 PayPal 发起支付，等待回跳
    PAID = "paid"              # 支付完成（终态）
    CANCELLED = "cancelled"    # 已取消 / 金额不符告警（终态）
    EXPIRED = "expired"        # 支付窗口已过（本地推断；可被支付事实推翻）

# draft → confirmed 守卫：审计链必须存在 review_confirmed 事件
# （HITL 从「前端按钮顺序」升级为「后端强制」——没有 review 记录，进不了 paying）
def confirm_order(order, actor="user"):
    return transition_order(order, OrderStatus.CONFIRMED, ...,
                            guard=lambda: guard_review_confirmed(order))
# confirmed → paying 守卫：check_budget PASS（D2 主门）
def begin_payment(order, actor="system", *, budget_check=None):
    return transition_order(order, OrderStatus.PAYING, ...,
                            guard=lambda: guard_budget_passed(budget_check))
```

**设计思路（60-90 秒版）**：
1）**意图**：HITL 不是前端按钮，是后端状态机守卫——没有 review_confirmed 审计事件，任何路径都推不进 paying；
2）**备选**：a) 前端按钮顺序控制 → 否决（可伪造/可绕过，P0 修复来源）；b) 先执行后补审批 → 否决（钱已动，审批无意义）；
3）**代价**：审批等待期间订单停在 confirmed/paying，需要超时机制（expired 惰性判定，不是 Redis TTL）；
4）**验证**：`test_order_expiry.py` + 回调重试幂等（目标状态==当前状态时返回成功但不重复记审计）。

### Q5【挑战】订单状态机：定义了几个状态？转换条件？非法转换怎么防？【对应原题 5】【★设计思路】
**考察**：状态机理论落地——合法转移表 + 守卫 + 外部事实优先。

**代码索引**——完整转移表 + 守卫（直接截取，面试背这段够用）：
```python
# apps/server/app/services/group_purchase/order_lifecycle.py
#     draft ──▶ confirmed ──▶ paying ──▶ paid
#                   │            │           ▲
#                   │            ├──▶ expired ┘   (读路径惰性判定；支付事实可推翻)
#                   └──▶ cancelled ◀──┘
# 转移守卫（Guard，违反则结构上无法转移）：
#   - draft → confirmed  ：审计链必须存在匹配该订单的 review_confirmed 事件
#   - confirmed → paying ：check_budget(session_total) PASS（D2 主门）
#   - paying → paid      ：capture 成功 且 captured_amount == 订单金额（D2 副门）
#   - paying → cancelled ：用户取消 / PayPal 回调 cancelled / 金额不符告警
#   - paying → expired   ：读路径发现已过 expires_at（本地推断）
#   - expired → paid     ：外部事实优先 —— PayPal capture 已 COMPLETED 时推翻本地过期判定

_ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.DRAFT: {OrderStatus.CONFIRMED, OrderStatus.CANCELLED},
    OrderStatus.CONFIRMED: {OrderStatus.PAYING, OrderStatus.CANCELLED},
    OrderStatus.PAYING: {OrderStatus.PAID, OrderStatus.CANCELLED, OrderStatus.EXPIRED},
    OrderStatus.EXPIRED: {OrderStatus.PAID},          # 外部事实优先：迟到成功回跳可推翻本地过期
    OrderStatus.PAID: set(),                           # 终态
    OrderStatus.CANCELLED: set(),                      # 终态
}
# 幂等：目标状态 == 当前状态时返回成功但不重复记审计（PayPal 回调重试安全）
```

**设计思路（60-90 秒版）**：
1）**意图**：用「合法转移表 + 守卫函数」让非法转换在结构上不可能发生，而不是靠调用方自觉；
2）**备选**：无状态机直接改字段 → 否决（paid 可被改回 paying）；用第三方状态机库 → 否决（6 个状态自己写转移表只需一个 dict）；
3）**代价**：expired→paid 这条"外部事实优先"的反向转移增加复杂度，必须有 reason_code 标记；
4）**验证**：`test_payment_capture_hardening.py`（金额不符拒绝标记 paid）+ `test_order_expiry.py` 覆盖每条转移。

### Q6【基础】证据分级记忆：支付证据和普通记忆怎么分级？审计要回放全部决策链，存在哪、怎么查？【对应原题 6】【★设计思路】
**考察**：跨项目迁移能力（ecv 的四级记忆 → paypal 的证据闸门）。

**代码索引**——A/B/C/D 证据闸门（直接截取）：
```python
# apps/server/app/services/payment_agent/evidence.py
"""等级定义（EvidenceGrade）：
  - A.grade_user_decision  用户显式批准 / 否决 / 修改金额  → 强信号，可大幅升降信任分
  - B.grade_order_outcome  订单完成 / 退款 / 重复失败事实     → 事实信号，中等幅度
  - C.grade_rule_inference 规则推断（消息意图、行为信号）     → 弱信号，仅微调且受限
  - D.grade_llm_low_conf    LLM 低置信推论                   → 禁止写入长期记忆
闸门规则（GateRules）：
  1. 信任分【只有】A/B 级证据可以解锁自动放行——C 级可微调但绝不会推过门槛。
  2. C 级调整有硬上限（DELTA_CAP_C_SINGLE=0.02, DELTA_CAP_C_TOTAL=0.05）。
  3. D 级完全不改变 TrustProfile（只记录日志）。
"""
def apply_evidence(trust, *, evidence, running_c_delta=0.0):
    grade = EvidenceGrade(evidence.grade)
    if grade is EvidenceGrade.D:    # 完全不改画像
        ...
```

审计链存储（决策链可回放）：
```python
# apps/server/app/services/group_purchase/audit_log.py
from app.services.group_purchase.audit_log import (
    get_audit_logger,
    log_order_status_changed,  # 第 9 个审计事件 order_status_changed(from/to/order_id/reason)
)
# 审计时间轴顺序（README）：constraint_changed → plan_generated → cart_modified
#   → review_confirmed → confirmed → paying → payment_completed → paid
# 存储：data/audit_logs/ + data/orders/（JSONL）+ PG 旁路写（psycopg 缺失自动退纯 JSONL）
```

**设计思路（60-90 秒版）**：
1）**意图**：把 ecv 的"四级证据防记忆腐烂"搬到支付——信任分不能因为一次侥幸/一句 LLM 猜测就放宽；
2）**备选**：任何支付成功都加分 → 否决（一次正确预测不代表可靠）；只用规则加分 → 否决（丢语义证据）；
3）**代价**：C 级信号基本无法解锁自动放行，成长需要真实 A/B 级样本，偏保守；
4）**验证**：`test_intent_and_payment_audit.py` 校验全链顺序 + 审计时间轴在 web UI 可回放。
## 二、支付链路（Q7-Q12）

### Q7【进阶】为什么选 PayPal Orders v2 而不是其他方案？Create → Approve → Capture 三步各自的失败场景？【对应原题 7】【★设计思路】
**考察**：支付网关选型的真实感（不用 Stripe 的理由）+ 对 Orders v2 生命周期的理解。

**代码索引**——client.py 的 create/capture/get + token 缓存（直接截取）：
```python
# apps/server/app/services/paypal/client.py
async def get_access_token(self, *, force: bool = False) -> str:
    """返回缓存的 access token；过期前 30s 或 force=True 时刷新。"""
    if not force and self._token and self._token_expires_at - now > 30:
        return self._token
    resp = await http.post("/v1/oauth2/token",
                           data={"grant_type": "client_credentials"},
                           headers={"Authorization": f"Basic {basic}", ...})

async def create_order(self, *, amount, currency="USD", description="",
                       reference_id="", ...) -> dict:
    # 存 intent=CAPTURE 的 PaypalOrder 到 /v2/checkout/orders
    resp = await self._authed_request("POST", "/v2/checkout/orders", json=payload)

async def capture_order(self, order_id: str) -> dict:
    """对已审批订单执行 capture。未审批时 PayPal 返回 ORDER_NOT_APPROVED (422)。"""
    resp = await self._authed_request("POST", f"/v2/checkout/orders/{order_id}/capture")
```
config.py 中 De-risk 已验证备注：
```python
# De-risk 已验证 (2026-10-25):
#   - Orders v2 create -> approval URL ✅
#   - capture 端点通道 ✅ (未审批时返回预期的 ORDER_NOT_APPROVED)
#   - Payouts v1 -> HTTP 201 ✅ (注意字段是 receiver 不是 recipient)
#     （Payouts v1 是彩蛋：代理间付款，字段是 receiver 不是 recipient）
```

三步失败场景（面试口头讲）：
- **Create**：OAuth token 失效 / 金额非法 / 网络错误 → `paypal_create` 返回 failed 状态，绝不硬抛（service.py 显式降级）；
- **Approve**：用户取消 → PayPal 回跳 cancel_url → 状态机 paying → cancelled；用户超时 → paying → expired（惰性判定）；
- **Capture**：未审批就 capture → PayPal 422 ORDER_NOT_APPROVED（被识别为"买家尚未审批"）；金额不符 → 状态机守卫拒绝标记 paid。

**设计思路（60-90 秒版）**：
1）**意图**：需要的是"可审计、有明确审批链路、沙盒免费"的订单制支付，Orders v2 的三步（create→approve→capture）正好映射七子图；
2）**备选**：a) Stripe PaymentIntent → 否决：产品形态是"agent 代买 + HITL"，PayPal 的账户侧审批页天然是人在回路；b) 直接转账/收款码 → 否决：无订单状态、无审计；c) 自建 fake gateway → 否决：评委要求真实沙盒闭环；
3）**代价**：PayPal Orders v2 是互联网老 API，文档/字段语义（purchase_units、payer-action link）学习成本高；沙盒与生产行为不一致需要单独对账；
4）**验证**：`test_paypal_sandbox_integration.py`（标 e2e）+ `test_paypal_service.py`（mock 客户端下全流程无网络）。

### Q8【基础】Webhook 回调怎么验证真伪（签名/验签）？伪造回调攻击怎么防？【对应原题 8】
**考察**：支付安全的攻击面意识。

**代码索引**——回调结构与 session_id 透传（直接截取）：
```python
# apps/server/app/api/paypal_callback.py
# PayPal 沙盒流程闭环：
# 1. 创建订单 -> 返回 approval_url
# 2. 用户点击 approval_url -> PayPal 批准页面
# 3. User approves -> PayPal redirects to return_url with token
# 4. Backend captures order -> status COMPLETED
# 5. Redirect to frontend with success
#
# 关键设计（2026-10-31 修复）：
#   - session_id 透传：PayPal 回跳只会带回 token/PayerID，不会带业务字段。
#     create_order 时把 session_id 拼进 return_url，同时落一份进程内 order_id 映射，
#     回调侧双路兜底读取，避免审计链路断在 session_id=None。
#   - 浏览器跳转：Accept 含 text/html 时返回 302 到前端落地页；脚本/curl 调用
#     仍返回原 JSON，两种用法互不影响。
```

**考察点答案**：
1. 本项目用的是 **回跳式回调**（return_url/token + PayerID），不是 Webhook 推送——真伪验证靠的是"token 必须来自我方 create_order 写入的 `_PENDING_ORDERS` 映射 + 最终以 capture 的金额守卫兜底"；
2. 若换 Webhook 推送，标准做法是 PayPal 的 Webhook ID + 签名验签（`paypal-transmission-id` / `paypal-transmission-sig` + 证书），本项目没有实装——**要诚实说这是 demo 边界**；
3. 伪造防护纵深：a) amount 不信任前端（回调强制用 session 购物车总价）；b) 状态机守卫只有 capture 成功且金额一致才标记 paid；c) 订单归属校验（session_id 服务端注入，跨会话查单拒绝）。

### Q9【进阶】幂等设计：订单号去重 + 状态机怎么配合？「已处理过的回调直接 ack」的边界 case 是什么？【对应原题 9】【★设计思路】
**考察**：回调重试/重复点击的真实工程问题。

**代码索引**——幂等注释 + 转账 term：
```python
# apps/server/app/services/group_purchase/order_lifecycle.py
# 幂等：目标状态 == 当前状态时返回成功但不重复记审计，PayPal 回调重试安全。
# 每次成功转移写第 9 个审计事件 order_status_changed（from/to/order_id/reason）。
# 业务订单号（ord_xxx）贯穿全生命周期；paypal_token 仅是网关侧令牌。

# apps/server/app/services/group_purchase/audit_log.py
# 幂等去重 insert_audit_if_absent（business_decomposition.md ⑩ 落档）
```

**边界 case（面试口头讲）**：目标状态==当前状态时的**非幂等副作用**——例如"已 paid 的回调再重试，会再次写 payment_completed 审计"。所以幂等必须落到**审计去重**（insert_audit_if_absent）+ 状态跳转双重；另一个边界：`begin_payment` 已在 paying 且已开窗时**不延长 expires_at**（避免"反复点支付/回调重试把过期时间无限续下去"，该注释在 begin_payment 实现里）。

**设计思路（60-90 秒版）**：
1）**意图**：PayPal 回调可能重试、用户可能双开页面，幂等不在状态机这一层就防不住；
2）**备选**：Redis SETNX 全局锁 → 否决（演示项目无 Redis 依赖，且状态机本身已提供序）；乐观锁版本号 → 否决（单进程文件存储够用）；
3）**代价**：状态机必须"目标状态==当前状态时静默成功"，代价是丢失"重复请求"的显式可观测性（只能靠审计计数）；
4）**验证**：`test_payment_callback_golden_path.py` 重复回调两次断言审计只记一次。
### Q10【挑战】支付成功但 Webhook 丢失（网络中断）怎么办？主动查单（query order）机制怎么设计？【对应原题 10】
**考察**：支付对账的现实问题——单靠回调有丢失窗口。

**代码索引**——state machine 的 external fact 优先 + 只读查单（直接截取）：
```python
# apps/server/app/services/paypal/client.py —— 主动查询端点
async def get_order(self, order_id: str) -> dict[str, Any]:
    resp = await self._authed_request("GET", f"/v2/checkout/orders/{order_id}")
    # GET 返回 PayPal 权威状态（APPROVED / COMPLETED / ...）

# apps/server/app/services/group_purchase/order_lifecycle.py —— 外部事实优先
#   - expired → paid：外部事实优先——PayPal capture 已 COMPLETED 时推翻本地过期判定
#   （complete_payment: reason_code="remote_completed_after_local_expiry"）

# apps/server/app/services/group_purchase/order_query.py —— 会话内只读查单
# H4 自然语言查单（只读，无支付/改单副作用）
#   - 查单是只读能力：不改购物车、不触碰订单状态机、不发起支付。
#   - session_id 由服务端注入（Agent 从会话状态取），前端/模型都无法指定别人的会话；
#     即使文本里出现别的 ord_xxx，只要不属于当前会话就拒绝，绝不泄露跨会话订单。
#   - 不依赖 LLM：单号/"最近"等关键词确定性解析，答案直接来自 order_lifecycle 状态机事实。
```

**面试口头答案**：
- 丢失窗口的兜底 = `get_order` 主动查询端点 + 状态机"外部事实优先"（expired→paid 唯一入口）+ 金额守卫仍在（capture 金额必须等于订单金额）；
- 查单设计三原则：只读（无副作用）、会话隔离（服务端注入 session_id，跨 session 一律 no such order）、不依赖 LLM（关键词确定性解析，答案来自状态机事实，不是模型编的）。

### Q11【挑战】金额边界：零金额、超大金额、多币种怎么处理？AI 报价和用户确认金额不一致怎么办？【对应原题 11】
**考察**：金额安全（D2 守卫）的深度。

**代码索引**——金额守卫 + 前端金额不信任（直接截取）：
```python
# apps/server/app/services/group_purchase/order_lifecycle.py
# 转移守卫：
#   - paying → paid：capture 成功 且 captured_amount == 订单金额（D2 副门：金额一致性纵深防御）
def complete_payment(order, captured_amount, actor="paypal_callback",
                     *, expected_total=None, reason=None):
    return transition_order(order, OrderStatus.PAID, ...,
                            guard=lambda: guard_amount_matched(captured_amount, expected))

# apps/server/app/api/paypal_callback.py —— P0 HITL 修复 2026-10-31：
# create_order 不信任前端传入的 amount，强制使用 session 购物车总价。
class CreateOrderRequest(BaseModel):
    amount: float  # 兼容旧客户端，不再信任该字段
    session_id: str
    user_email: str
```

**面试口头答案**：
- 零/负金额：`check_budget` + `guard_amount_matched` 双守卫，金额写在订单快照（order.total），前端 amount 字段仅兼容旧客户端；
- AI 报价 vs 用户确认不一致：`payment_amount_mismatch` 审计事件——检索引擎金额 与 确认金额不一致时拒绝创建订单（README 审计守卫行：`金额不一致 → 拒绝标记 paid`）；
- 多币种：PayPal 订单货币来自购物车 currency（默认 USD），capture 金额比对也是同币种。

### Q12【进阶】退款/取消流程有没有做？状态机怎么扩展容纳逆向流程？【对应原题 12】
**考察**：状态机的可扩展性 + 诚实披露边界。

**代码索引**——cancel 路径完整实现 + refunded 标记（直接截取）：
```python
# apps/server/app/services/group_purchase/order_lifecycle.py
def cancel_order(order, actor="user", *, reason="用户取消"):
    """draft / confirmed / paying → cancelled（paid 之后不可取消；expired 也不可取消）。"""
    if order.status == OrderStatus.EXPIRED:
        return False, "订单已超时过期（expired），不可取消；若收到支付成功回跳将以支付事实为准"
    return transition_order(order, OrderStatus.CANCELLED, actor=actor, reason=reason)

# apps/server/app/api/paypal_callback.py —— /cancel 端点
async def paypal_cancel(request, session_id=None, token=None):
    """用户在 PayPal 页面点击 Cancel，返回前端。状态机：paying → cancelled。"""
    # 幂等：已 cancelled 则跳过；_PENDING_ORDERS 在进程重启后丢失时，
    # 按 session_id 兜底找回订单，否则用户取消后订单会一直挂在 paying。

# apps/server/app/services/paypal/config.py
PaymentStatus = Literal[
    "proposed", "pending_approval", "approved", "created", "captured",
    "failed", "cancelled", "refunded",   # ← refunded 已在枚举里预留
]
# 注意：FULL refund 流程（调用 PayPal Refund API via /v2/payments/captures/{id}/refund）
# 是 demo 边界——枚举预留了 refunded，但退款编排不在演示闭环内。
```

**面试口头答案**：
- 已做：draft/confirmed/paying → cancelled（幂等），PayPal 页 cancel 回跳（302）+ 进程重启兜底找回订单；
- 未做（诚实说）：paid 之后的退款没接入 PayPal Refund API；`refunded` 状态在枚举里预留了，状态机扩展方式 = 在 `_ALLOWED_TRANSITIONS` 加 `PAID → REFUNDED` 一行 + 守卫（refund_id 存在）。
## 三、质量工程（Q13-Q18）

### Q13【进阶】质量门 `sat=122 / unsat=0` 怎么运作？unknown 的阈值是什么？怎么防"过拟合测试集"（只对这 30 句好使）？【对应原题 13】【★设计思路】
**考察**：质量门的设计哲学——硬门 vs 软门、防过拟合手段。

**代码索引**——quality_gate 断言逻辑（直接截取）：
```python
# scripts/quality_gate.py
# 旧基线（20 句，sat=91/unknown=12）已随 2026-11-15 扩容刷新为 30 句口径
# （sat=122 / unsat=0 / unknown=26，见 scripts/quality_baseline.json）。
# 断言模式：unknown 超过 30 或 sat 低于 85 时退出码 1（CI 可挂）。
#   数值口径 = 30 句基线（unknown=26）+ 松弛 4；unknown 是从 26 涨到 31 才挂，
#   unsat 才是硬质量门（基线 0）；unknown 是"缺字段/主观词"的诚实 ❔，有真实检索波动。
args = parser.add_argument("--max-unknown", type=int, default=None,
                           help="断言：unknown 判定数超过该值 → 退出码 1")
if args.max_unknown is not None and stats["unknown"] > args.max_unknown:
    violated.append(f"unknown={stats['unknown']} > 阈值 {args.max_unknown}")
```

**防过拟合手段（面试口头讲）**：
1. 测试集不是静态的：20→30 句扩容过两次，且 bad case 评审新增的不是"更多同类句"，而是**新错误模式**（8 类错误模式，见 Q16）；
2. 数据源动态：quality gate 跑的是 Channel3 **真实检索**（非 fixture 冻结），检索结果随商家库存/价格变动，能拦住"对静态数据过拟合"；
3. 判定全部来自生产函数 `satisfaction.evaluate`（零人工标注），`scripts/satisfaction_golden.py` 离线回放 7/7 通过；
4. **unsat 是硬门（基线 0）**，不允许任何假装判假；unknown 是诚实 ❔ 允许波动（松 4）。

**设计思路（60-90 秒版）**：
1）**意图**：质量门要区分"硬性错误"（系统说买得到其实买不到 → unsat 不可容忍）和"信息不足"（unknown 允许上涨但有限）；目标：绝不假装；
2）**备选**：只看 sat 准确率 → 否决（模型可把一切判 unknown 保准确率）；未断言直接跑 → 否决（无法进 CI）；
3）**代价**：需要真实网络，不能离线跑；unknown=26 偏高的确反映真实检索噪声，但它被设计为可容忍项；
4）**验证**：CI 断言 + `quality_baseline.json` 可复算。

### Q14【进阶】20 → 30 句测试语句怎么扩展的？覆盖矩阵是什么（意图类型 × 购买阶段 × 边界情况）？【对应原题 14】
**考察**：测试设计的系统性。

**代码索引**——扩容 commit 与口径：
```
# b196be7 feat(meta): 检索/重排策略消融 + Bad Case 复盘总账 + 评测集 20->30
# e0705b1 feat(channel3): P1-3 429 限流显式降级 ... 刷新 30 句 quality baseline
#         （sat=122/unsat=0/unknown=26）并对齐断言阈值
# docs/bad_case_log.md：评测集扩容的动机 = "盲区扩容"——21 个 bad case 指出的
# 判定盲区（材质/容量数值/快充词/哑光反证）各补进新语句
```

**覆盖矩阵（面试口头讲）**：
- **意图类型**：单品/团购/组合预算/多约束（颜色+材质+尺寸 combo）；
- **购买阶段**：选品 → 加购 → 确认金额 → 支付 → 查单 → 取消；
- **边界情况**：无预算/超预算、同款×N 装配、无效约束（不该判 sat 也不该判 unsat → unknown）、数字语义（500ml vs 500 毫升）、反证（哑光 vs 亮面）；
- **扩容原则**：新句必须来自 bad case 的**新错误模式**，不是同模式的放大器。
### Q15【挑战】「假 unsat」是什么问题？预过滤是怎么改造的？为什么这么改？【对应原题 15】【★设计思路】
**考察**：有没有踩过"评价脚本本身的 bug 污染结果"的坑。

**代码索引**——quality_gate.py 头注释（直接截取）：
```python
# scripts/quality_gate.py
# 1. **预算 prefilter 缺失**（假阳性 unsat）：原脚本拿 Channel3 原始 20 件直接
#    判，候选池里混进下雨天用的 patio 伞 849 美元 → 预算约束误判 unsat。
#    本脚本默认模拟 prefilter（--no-prefilter 可关），unsat 才是真问题。
#    （bad_case_log.md #11：quality_gate 假阳性 unsat：原脚本拿原始 20 件直接判，
#      混入超预算伞 —— commit ee3067d 修 prefilter）
# 12. 规格数字被判定层丢弃（"316 不锈钢" → 永远 ❔）→ _extract_specs 上下文修复
```

**设计思路（60-90 秒版）**：
1）**意图**：质量门的输入池必须先做与产品一致的 prefilter（预算过滤），否则工具本身会产生假 unsat，污染 CI 信号；
2）**备选**：把假 unsat 当作真实缺陷去调判定逻辑 → 否决（判定没错，是输入池错）；关掉 unsat 门 → 否决（丢掉硬门价值）；
3）**代价**：prefilter 逻辑必须与产品保持一致，否则会**隐藏**真实 unsat（双刃剑，需 `--no-prefilter` 对照）；
4）**验证**：`--no-prefilter` 可复现 $849 伞的假 unsat，修复后默认路径不再误报。

### Q16【进阶】21 个 bad case → 7 类错误模式：归类方法论是什么？每类举一个修复前后的对比例子？【对应原题 16】
**考察**：复盘方法论——错误模式归类 + 每类有真实修复证据。

**代码索引**——bad_case_log 总览（直接截取头部）：
```md
# docs/bad_case_log.md —— Bad Case 复盘总账
> 对齐「定位 20+ Bad Case 并迭代优化」的量化证据。每条 = 一个真实发生过、
> 被修复、且留下回归测试的缺陷。证据锚点是 commit，不是回忆。
> 口径：现象 → 根因（检索/归一化/判定/规划/支付/会话）→ 修复 → 防回归。
## 总览（22 项；README 口径 22 项 × 8 类错误模式）
# 错误模式 7→8 类：pretend-satisfy / pretend-unsatisfy / unreproducible numbers /
#   invented reasons / display-vs-verdict mismatch / wrong semantic level /
#   declaration-vs-implementation mismatch / test-env-precondition undeclared
```

**8 类错误模式 + 修复前后对比例子（面试口头讲，每类一个）**：
1. **假装满足（pretend-satisfy）**：用户要哑光，商品自述亮面 → 旧实现误判 sat；修：反证优先（68c1849）；
2. **假装不满足（pretend-unsatisfy）**：预过滤缺 $849 伞 → 假 unsat；修：prefilter（ee3067d）；
3. **数字不可复算**：B 方案被讲成"推荐"，实际是独立重排 → 修：文案改"独立重排"（86ecc44）；
4. **编造理由**：推荐卡无排除原因 → 修：每卡一个可复算原因码（86ecc44）；
5. **展示与判定不一致**：前端展示金额 ≠ 状态机事实 → 修：callback 强制用 session 总价 + 金额守卫（e9e7562）；
6. **语义层级错**：规格数字被丢弃（316 不锈钢）→ 修：_extract_specs 上下文修复（ee3067d）；
7. **声明与实现不一致**：pg_store 顶层 import psycopg 但 requirements 没声明 → CI 收集阶段 exit 2（6467b17）；
8. **测试环境前提未声明**：6 个测试依赖本地 .env 偶然凭据才绿 → CI 红；修：e2e 归位 + 显式注入假凭据（46961ba）。

归因维度标签：检索 / 归一化 / 判定 / 规划 / 支付 / 会话（bad_case_log 口径）。
4）**验证**：`test_payment_subgraph_integration.py` 链路级验收 + 审计时间轴（constraint_changed → plan_generated → ... → paid）可回放。
### Q17【进阶】MMR 重排的 λ 曲线怎么调的？+16.7% 的分母和统计口径是什么？【对应原题 17】【★设计思路】
**考察**：消融实验的口径严谨性——分母、可比性、诚实边界。

**代码索引**——MMR 公式与默认参数（直接截取）：
```python
# apps/server/app/services/group_purchase/mmr.py
"""MMR（Maximal Marginal Relevance）—— 推荐泳道的重排，一行公式。
    MMR = argmax_{c ∈ R\S} [ λ·rel(c,q) − (1−λ)·max_{s∈S} sim(c,s) ]
在本项目里它不是「多样性技巧」，而是把两条轴写清楚：
    rel = 与本次检索锚点的相关度（必须归一化到 [0,1]，否则 λ 没有意义）
    sim = 与方案 A∪B / 已选卡片的相似度（由 substitution_tier 反推：1 − tier/6）
    S   = 方案 A ∪ 方案 B ∪ 已选中的推荐卡
三个必须守住的点：
  1) rel 先归一化（minmax），否则 λ 只是个拍脑袋的数；
  2) MMR 之前必须有 relevance floor（MIN_RELEVANCE=0.25）：它只解决「重复」，
     不解决「无关」；
  3) sim 必须来自 tier：两张不同风格的黑胶标题里都有 vinyl/record，
     文本相似度会把它们判成高度相似，惩罚方向就反了。
一句实话：3 张卡时，MMR 的效果 ≈ 贪心去重。
"""
DEFAULT_LAMBDA = 0.6
MIN_RELEVANCE = 0.25
```

+16.7% 的口径（来自 `docs/retrieval_ablation_report.md`，面试口头讲）：
- **分母/口径**：20 条真实需求 × 真网 Channel3 返回快照（`docs/retrieval_live.json`，2026-11-14 抓取），判定全部来自生产函数 `satisfaction.evaluate`，**零人工标注**；
- **+16.7% 含义**：top-3 品类多样性均值 1.5 → 1.75；策略对比 topk_raw / greedy / mmr_{λ=0.3,0.5,0.7,1.0}；
- **诚实边界**：数字只对这份快照成立；λ=1.0 时退化为纯相关（多样性回到 1.5）证明 λ 真实起作用；λ∈{0.3,0.5,0.7} 曲线重合说明该候选池规模下 λ 不敏感——**曲线重合本身就是结论**；
- 代价表：可判定率 0.8682 → 0.8615（-0.8%）。

**设计思路（60-90 秒版）**：
1）**意图**：推荐泳道要"既相关又不像方案里已有的"，MMR 把这两条轴写成一行可复算公式；
2）**备选**：a) 直接取分最高的 3 件 → 否决（和方案重复严重）；b) 纯随机多样性 → 否决（无法复算）；c) 用文本相似度做 sim → 否决（vinyl/record 词表会让风格不同的黑胶被判高度相似，方向反了）；
3）**代价**：3 张卡时 MMR≈贪心去重，增益有限；且个别 query 上多样性反降（团4 保温杯 3→2）；
4）**验证**：`scripts/retrieval_ablation.py --offline` 3 秒复算同一数字 + `test_mmr.py`。

### Q18【进阶】幂等测试具体怎么写的？重复 capture/approve 的测试脚本怎么构造？【对应原题 18】
**考察**：测试的可复现构造——mock 网关层 + 重复调用断言。

**代码索引**——相关测试文件：
```txt
# tests/ 幂等/状态机相关用例（构造方式 = mock PayPal client + 重复调用 + 断言审计不重复）
tests/test_payment_callback_golden_path.py   # 回调黄金路径 + 幂等（重复回调审计只记一次）
tests/test_payment_capture_hardening.py      # 金额不符 → 拒绝标记 paid
tests/test_order_expiry.py                   # 惰性过期 + expired→paid 外部事实优先
tests/test_paypal_service.py                 # mock 客户端：propose→authorize→create→capture
tests/test_payment_subgraph_integration.py   # 子图链路级验收
tests/test_intent_and_payment_audit.py       # 审计链顺序
```

## 三·5、推荐设计思路与方法（新增板块：独立第三泳道 / 原因码 / 预算护栏 / 出处可复算）

> 用户补充需求：ecv-paypal 也需要「推荐设计思路和方法」的完整考答。与 Q17 的区别：Q17 讲 MMR 那张 λ 曲线怎么调；本板块讲**推荐子系统整条设计方法论**（为什么独立成泳道、为什么每条必须有原因码、为什么加购不越预算、怎么证明出处可复算）。

### R1【挑战】为什么推荐是「独立第三条泳道」，而不是塞进方案 A/B 里？【★设计思路】
**考察**：实验严谨性——方案的对照实验不能混入历史信号。

**代码索引**——recommendations.py 头的设计注释（直接截取）：
```python
# apps/server/app/services/group_purchase/recommendations.py
"""Channel3 推荐 —— 用「搜过什么 / 选过什么」当可解释信号，再让 Channel3 重新检索。
和「检索记忆」的区别：
  - 检索记忆只是把旧句子摆出来让你再点一次（纯回放，不产生新信息）；
  - 推荐会真的再打一次 Channel3，并且每条都必须回指到某次检索或某个已选方案，
    否则这条推荐不允许出现（宁可少给，也不给没依据的「猜你喜欢」）。

为什么不把推荐直接塞进 A/B 方案：方案 A/B 是「同一候选池、同一目标函数」的
对照实验，混入历史信号会破坏这个可复核性；所以推荐是独立的第三条泳道，
与方案平行展示。

选品与解释（规格 B / C，两处都可复算）：
  - MMR：rel 归一化后取 λ·rel − (1−λ)·max_sim，sim 由替代分级反推（1 − tier/6），
    S = 方案 A∪B + 已选卡 ——「最贴你历史、又最不像方案里已有」的三件；
  - reason codes：一卡一个主码（FILLS_CATEGORY_GAP > CHEAPER_ALTERNATIVE >
    SAME_RELEASE_OTHER_EDITION > SAME_ARTIST > SAME_GENRE > HISTORY_DIRECTION）。
"""
```

**设计思路（60-90 秒版）**：
1）**意图**：方案 A/B 是受控对照（同候选池、同目标函数），推荐混入历史信号（"你以前搜过 X"）会让实验变成"三变量同时变"，评委无法归因；所以推荐独立成泳道，与方案平行展示；
2）**备选**：a) 塞进方案 B 当"更懂你的选项" → 否决：方案对照被污染；b) 纯回放搜索记忆 → 否决：不产生新信息（planner 已能重搜）；c) 不做推荐 → 否决：丢了一次"可解释的加购体验"；
3）**代价**：独立泳道意味着推荐条目不参与方案级金额与质量判定（它有自己的预算护栏和分批展示）；多一次 Channel3 检索调用；
4）**验证**：UI 上方案 A/B 与推荐泳道分栏展示；推荐响应带 `basis/query_used/search_hits` 出处字段，评即可复算。

### R2【进阶】原因码（reason codes）为什么必须有？优先级为什么这样排？【★设计思路】
**考察**：推荐的可解释性必须"可复算"——纯函数判定 + 优先级收敛到一码。

**代码索引**——优先级元组与判定式（直接截取 reason_codes.py）：
```python
# apps/server/app/services/group_purchase/reason_codes.py
PRIORITY: tuple[str, ...] = (
    "FILLS_CATEGORY_GAP",        # 品类不在 A∪B 里，且 rel ≥ 0.25
    "CHEAPER_ALTERNATIVE",       # 与方案里某件 tier ≤ T4，且比它便宜
    "SAME_RELEASE_OTHER_EDITION",# 与方案里某件 tier == T1（同一件、另一个版本）
    "SAME_ARTIST",               # 与方案里某件 tier ∈ {T2, T3}（同品牌/同艺人）
    "SAME_GENRE",                # 与方案里某件 tier ∈ {T4, T5}（同一类型）
    "HISTORY_DIRECTION",         # 以上都不成立，但 rel ≥ 0.25
)
# 三条规矩：一张卡一个主码 + 至多一个辅码；纯函数（tier 解析不出就是 T6，绝不伪造）；
# rel 归一化 rel = min(1, 命中锚点数/4)
# classify() 返回 {"code", "secondary", "text", "rel"}；code 空 = 没有可辩护的理由
```

**设计思路（60-90 秒版）**：
1）**意图**：MMR 只解决"选哪三件"，不解释"为什么值得看"；原因码补后半句，且必须可复算（同输入同输出、不碰模型），评委拿 `query_used` 自己搜一遍能得到相似候选；
2）**备选**：a) 让 LLM 生成推荐理由 → 否决：不可复算、会编；b) 只给"因为你搜过 XX" → 否决：那是检索记忆的出处，不是推荐理由；
3）**代价**：优先级收敛到一码意味着多数卡主码是 HISTORY_DIRECTION / SAME_GENRE（推荐本质是"同方向"不是"更好"）—— UI 不该暗示"这张更值得买"；
4）**验证**：`_text_for` 每个码一条文案模板 + `classify()` 纯函数有 `test_reason_codes.py` 用例；README 每个码一行判定式。

### R3【进阶】推荐的加购动作怎么和预算护栏衔接？force 参数的语义？【★设计思路】
**考察**：推荐不是"看看而已"——它要落进购物车，就必须过同一条预算防线。

**代码索引**——add_recommendation_to_cart 的警卫段（直接截取 recommendations.py）：
```python
# 加购前：总价 = 现有购物车 + 该推荐卡（价格必须来自 Channel3 缓存，不接受客户端报价）
if budget is not None and new_total > budget + 1e-9 and not force:
    return {
        "success": False,
        "code": "budget_blocked",
        "message": (f"加购后总价 ${new_total:.2f} 会超出硬预算 ${budget:.2f}"
                    f"（超 ${new_total - budget:.2f}），购物车未改动。"),
        "guardrail": {"status": "blocked", "ok": False, "budget": budget,
                      "total": new_total, "overage": round(new_total - budget, 2)},
        "cart": {"items": [...], "total": old_total},   # 购物车保持原样
    }
if budget is not None:
    raw_check = check_budget([i.to_dict() for i in session.cart_items],
                             budget, allow_substitute=False)   # 同一守卫，复用
# 审计：log_cart_modification(type="add_from_recommendation") + 越预算时 log_budget_violation
# 守卫后强制 force=True 仅当「用户确认加购」，审计记录 budget_violation 层级
```

**设计思路（60-90 秒版）**：
1）**意图**：推荐加购走的**不是新路径**，而是复用 `check_budget` 同一条防线——防止"推荐通道"成为预算的旁路；价格必须来自 Channel3 返回（后端 30 分钟缓存，客户端不能自报价格）；
2）**备选**：a) 推荐直接进购物车不管预算 → 否决：硬预算形同虚设；b) 超预算静默裁剪 → 否决：掩盖了"预算守卫在起作用"的事实；
3）**代价**：默认超预算 blocked 会降低推荐加购转化（demo 可接受）；缓存 TTL 30min 内商品价格变化不感知；
4）**验证**：`budget_blocked` 分支断言购物车未改动（cart.items 原样返回）+ `guardrail.status=blocked`，测试在 `test_recommendations.py`。

### R4【进阶】推荐怎么避免"串味"（被别的会话/别的品类污染）？锚点纪律是什么？【★设计思路】
**考察**：推荐信号的时序与作用域隔离。

**代码索引**——collect_signals 的锚点纪律（直接截取 recommendations.py）：
```python
def collect_signals(session) -> dict:
    """锚点纪律（「推荐泳道为什么不会串味」的根）：
      - 只认本会话的检索/选择记录；跨会话记忆只出现在记忆条里做展示，
        不参与本次 Channel3 查询（否则「买黑胶」会被别的会话的「买水壶」淹没）。
      - Channel3 查询只锚定「当前需求原句 + 本会话最近一次检索」，
        不把整段历史擀成一条关键词汤 —— 收录最多的品类（如 218 件的水壶）
        会淹没真正的意图，query_used 也会变成不可复算的拼接句。
    """
    session_id = str(getattr(session, "session_id", "")).strip()
    searches = [r for r in recent_searches(8) if str(r.get("session_id")) == session_id]
    selections = [r for r in recent_selections(5) if str(r.get("session_id")) == session_id]
    # ... 只用这些本会话信号构造 anchor_tokens → build_search_query
```

**设计思路（60-90 秒版）**：
1）**意图**：推荐要想"可解释"，信号就必须"可追溯"——只用本会话的检索/选择原句；跨会话记忆只展示不改查询；「当前需求原句 + 最近一次检索」双锚点控制查询质量；关键词汤会淹没意图且不可复算；
2）**备选**：a) 全局用户画像（所有历史）→ 否决：别的会话能污染本次查询且无法受审；b) 全部历史打进 query → 否决：218 件水壶品类淹掉买黑胶的意图；
3）**代价**：只认本会话 = 新会话冷启动没信号（推荐泳道安静返回空但状态诚实）；双锚点会漏掉"很久前的偏好"；
4）**验证**：响应里的 `query_used` 是可复算的拼接产物；`source="channel3"` 约束 + Channel3 不可用返回 `disabled/empty/error` 诚实状态（绝不拿本地目录假装）。

---
## 四、开放题（Q19-Q20）

### Q19【挑战】AI 说"我要花 100 买这个"但用户实际没授权，链路在哪一层兜底？多层防线各自的盲区？【对应原题 19】【★设计思路】
**考察**：安全边界的纵深防御思维——知道每一层的盲区。

**对应代码索引**——多层防线的层次：
```text
第 1 层  意图解析（parse_intent）        —— LLM 把"话"变成结构化意图
第 2 层  预算三重校验（check_budget）     —— 组合/单件/整篮 gate
第 3 层  渐进式授权（authz.decide）       —— 信任分 + 自动阈值（$20 / 0.6）
第 4 层  HITL 审批（approval_gate）       —— 状态机守卫：无 review_confirmed 进不了 paying
第 5 层  PayPal 账户侧审批页              —— 用户在 PayPal 页面上确认（真实资金闸门）
第 6 层  金额守卫（guard_amount_matched） —— capture 金额 == 订单金额，否则拒绝 paid
第 7 层  审计链                          —— 每一步可回放，异常可追溯
```

每层盲区（面试口头讲）：
- 第 2 层盲区：预算门只看金额不看语义（用户确认了但被诱导改金额 → 靠第 6 层）；
- 第 3 层盲区：信任分被刷 → 靠失败惩罚不对称（-0.25 > +0.08）限制；
- 第 4 层盲区：HITL 表单若被 XSS 篡改 → 靠第 5 层 PayPal 页面（外部真实确认）兜底；
- **真实兜底层是第 5 层**：不管 AI 和前端怎么骗，钱要从用户 PayPal 账户走，必须用户在 PayPal 官方页面点确认——这是外部事实，系统内部无法伪造。第 6 层守住"金额一致"，第 7 层让任何差异可回放。

**设计思路（60-90 秒版）**：
1）**意图**：系统内部每一层都可被绕过，真正的资金闸门必须是"用户在任何非本系统页面上的显式动作"；
2）**备选**：单层强校验 → 否决（任何单点被绕过即失控）；把 HITL 做成唯一闸门 → 否决（内部状态机没有绝对可信）；选择 Payne-Pal 官方审批页作为外部真相源 → 正是设计；
3）**代价**：多一层=多一次跳转摩擦，演示时要多等一次页面跳转；
4）**验证**：`test_payment_agent.py`（未审批不得 capture）+ 回调金额守卫 + 审计链可回放。

### Q20【加分】沙盒和生产环境的差异？接生产还要补什么（对账、差错处理、密钥管理）？【对应原题 20】
**考察**：真实世界支付工程的认知深度——demo 之外还差什么。

**代码索引**——mock/real 双模式入口 + 协议明确的提示：
```python
# apps/server/app/services/payment_agent/nodes.py
PAYMENT_MODE = os.getenv("PAYMENT_MODE") or _get_settings().payment_mode  # mock / real
PAYPAL_ENV = ("sandbox" if "sandbox" in os.getenv("PAYPAL_SANDBOX_API",
              "https://api-m.sandbox.paypal.com") else "live")
PAYPAL_REAL_SOURCE = f"{PAYPAL_ENV}_real"   # 前端按 source 显示来源徽标，mock 固定 "mock"

# apps/server/app/services/paypal/config.py
if mode == "sandbox": api_base = settings.paypal_sandbox_api  # api-m.sandbox.paypal.com
else: api_base = settings.paypal_rest_api                     # api-m.paypal.com
# 注意 config.py 注释：生产凭据请通过环境变量覆盖 —— sandbox secret 默认
# 也会被用于 live 分支（演示级诚实标注）
```

**答案要点（面试口头讲，按 3 组）**：
1. **对账（reconciliation）**：真实生产必须做"日终对账"——本地订单状态 vs PayPal 侧 capture 状态（`get_order` 全量拉取），找出"本地 paid / PayPal 未结算"或"PayPal 已结算 / 本地过期"的账差，对齐 expired→paid 外部事实优先逻辑；
2. **差错处理（exception）**：Webhook 推送（Payment Capture Completed）替代浏览器回跳作为主证据源；重试队列 + DLQ；争议/拒付（A21 等）事件；退款状态机扩展（PAID→REFUNDED，见 Q12）；
3. **密钥管理（secret management）**：当前 `.env` 明文凭据 + 进程内 token 缓存 → 生产换 KMS/密钥服务，凭据轮换，client secret 不进代码库；沙盒与 live 凭据严格分离（当前 config 默认 sandbox secret 用于 live 分支必须修）。

诚实边界：质量数字、状态机、审计链都是沙盒/离线验证的；生产还需要 PCI/合规审查、风控（行为频率检测防刷分）、限流/熔断策略的生产化（Channel3 已有 429 降级，PayPal 侧也要）。
## 五、补全板块（Q21-Q25）：整体链路 / 记忆 / 检索韧性 / 持久化 / 开放扩展

### Q21【基础】补：把"用户一句话 → 订单落档"整条链路画成一页（含失败路径）？哪些环节是"诚实降级"、绝不假装？
**考察**：完整链路的全局观 + 降级哲学。
**代码索引**——`docs/business_decomposition.md` 一页纸（直接截取）：
```md
# Business Decomposition（业务拆解一页纸）
> 把「自然语言采购需求 → 可信成交」这条链路拆成 9 段，每段讲清
> 输入 → 处理 → 输出 → 失败路径 → 为什么这样设计。
## 链路全景
用户一句话意图
  │ ① 意图解析 payment_parse_intent            │ ② Channel3 检索 + ③ 本地 catalog_k1 兜底
  ▼
候选商品池（三态：ok / empty / error）
  │ ④ 约束抽取（功能/材质/颜色/数字/禁忌）      │ ⑤ satisfaction.evaluate（✅ / ❔ / ❌ 三态）
  ▼
  │ ⑥ 预算三重校验 + ⑦ 双方案生成（A 低价/B 耐用，MMR 重排 + 原因码）
  ▼
方案 A/B + 每件可复算的「推荐依据」
  │ ⑧ HITL（批准/修改/拒绝，预算守卫）
  ▼
用户确认 → PayPal 沙盒创建 → 用户去 PayPal 确认 → 捕获
  │ ⑨ 金额守卫 + 分摊 + 审计事件 + JSONL/PG 双写
  ▼
订单落档、审计链可追溯
## 失败路径（诚实降级，绝不假装）
  检索错误 → error 三态 + 本地目录降级 + 文案「暂时不可用」
  0 命中 → empty，不硬凑；抽不出预算 → 不伪造
  无证据 → ❔（unknown），绝不假装 ✅
  无可行方案 → fallback（不编造第二个方案）
```
**答案要点**：9 段链路每段的失败路径都有显式三态；"诚实降级"的具体表现：候选池三态、判定三态、方案 fallback、金额守卫、审计事件。

### Q22【进阶】补：支付证据 vs 普通记忆（检索记忆/搜索历史）怎么共存？会不会互相污染？
**考察**：多个记忆系统的边界意识。
**代码索引**——检索记忆的隔离声明（README + search_memory.py）：
```python
# README.md —— 检索记忆（search history, not profiling）
# Honest boundary: the history is never merged into the current Channel3 query.
# 那会是假的个性化（上周口味悄悄污染这周需求）。memory 只是"重跑旧句"的快捷键。
# 🧠 检索记忆行 = 去重后的近期查询 + 每个查了几次 + 最后选定的方案。
# ✨ 推荐泳道 = 用近查 + 上次方案锚点重新检索一次，MMR 重排，最多 3 卡。

# apps/server/app/services/payment_agent/evidence.py —— 支付侧分级
# A 用户显式决定 / B 订单事实 / C 规则推断 / D LLM 低置信（禁入长期记忆）
# 信任分【只有】A/B 级证据可以解锁自动放行
```
**答案要点**：两个记忆系统是**隔离**的——检索记忆（search_memory/selections.jsonl）只服务"重跑搜索/推荐锚点"，明确不混入当前查询；支付证据（evidence A/B/C/D）只服务信任分，写入必须走 `apply_evidence` 闸门；共享的只是"同一会话同一用户"的归属维度。审计链（audit_logs/）是第三种、只读事实记录，不回写任何记忆。

### Q23【进阶】补：Channel3（外部检索源）挂了怎么办？熔断/半开探针/429 限流的降级链怎么设计？
**考察**：外部依赖韧性工程。
**代码索引**——README 的 Channel3 韧性参数 + 测试文件：
```go
# README.md
# Channel3 熔断与半开探针（显式重试不被 60s 冷窗挡住）
# 429 限流显式降级（P1-3，独立于熔断的短冷却 30s）+ reason_code 结构化
# + channel3_rate_limited 审计事件
# 硬超时 20s / 熔断 60s / 缓存 30min / 429 限流冷却 30s
# 降级路径 3 态（ok/empty/error）+ reason_code（rate_limited/limit_cooldown/circuit_open）
#    + 本地目录兜底（apps/server/app/services/shopper/catalog_k1.py）
```
**答案要点**：熔断（60s 冷窗）+ 半开探针（熔断期内允许显式重试，不让冷窗挡住恢复）+ 429 限流独立于熔断的 30s 短冷却 + 30min 缓存 + 本地目录兜底；bin 判定为"检索不可用"时报 error 三态 + 文案「暂时不可用」，不硬凑结果。测试：`test_channel3_client_resilience.py` / `test_channel3_rate_limit.py`。

### Q24【进阶】补：会话/订单/审计怎么持久化？重启不丢怎么保证？JSONL 和 PG 双写为什么？
**考察**：存储选型与降级哲学。
**代码索引**——双写降级注释（直接截取）：
```python
# apps/server/app/services/group_purchase/order_lifecycle.py
# PG 结构化副本为旁路写入：psycopg 缺失 / DATABASE_URL 未配置 / 连不上时，
# 哨兵置 None，订单退化为纯 JSONL —— PG 绝不能反过来卡支付/订单主链路。
try:
    from app.services.group_purchase.pg_store import upsert_order
except Exception:  # pragma: no cover
    upsert_order = None

# README.md —— Storage: JSONL + PostgreSQL dual-write
# 迁移历史 JSONL → PG（一次性回填 scripts/migrate_jsonl_to_pg.py）
# 测试：tests/test_session_persistence.py / test_restart_persistence.py /
#       test_search_memory.py / test_pg_store.py
```
**答案要点**：JSONL 追加写是主链路（零依赖、可 grep、离线可跑）；PG 是旁路结构化副本（查询/分析用），**连接失败绝不阻塞主链路**（哨兵降级纯 JSONL）；会话、订单档案、审计时间轴、检索记忆全部落盘，重启 reload（README 明确"Restarting the API does not lose your work"）；唯一内存态是 `_PENDING_ORDERS`（approval URL 映射），丢失后靠 session_id 从 return URL 找回订单。

### Q25【附加·开放】如果量大了怎么办（百万订单 / 多实例 / 接真钱）？挑一个层面展开改造方案。
**考察**：扩展性思考——不是"现在够用"，而是知道瓶颈在哪。
**答案要点框架（选一展开即可）**：
- **存储**：JSONL 追加 → 消息队列 + 订单表；`_PENDING_ORDERS` 内存映射 → Redis（带 TTL）；PG 从旁路变主库 + 迁移回填脚本已有基础（migrate_jsonl_to_pg.py）；
- **并发**：单进程状态机 + 文件锁 → 把状态转移改为 DB 行锁/乐观锁（`updated_at` 版本），幂等升级为唯一约束（order_id + event 类型唯一索引）；
- **网关韧性**：PayPal 侧限流/重试/熔断对齐 Channel3 的成熟度；webhook 推送（见 Q8/Q20）替代浏览器回跳为主证据源；
- **信任分**：会话级内存 → 持久化 + 防刷（行为频率检测、设备指纹）+ 跨实例一致性；
- 提到任何一项都要复用已有证据：audit 事件已带 order_id 可做对账、幂等审计已在 insert_audit_if_absent、`external fact first` 已有 expired→paid 先例。
---

## 六、5 个架构题的「常见错误 vs 优秀回答」对比表（背诵用）

| 题目 | 候选人常见错误（减分） | 优秀回答要点框架（加分） |
|---|---|---|
| Q2 为什么七节点 | 「因为设计文档写的七步」「拆细了好复用」 | 按两个标准划线：①能否独立降级（taste_select L1→L2、explain LLM→rule）；②能否独立审计（approval_gate 必须有 interrupt 挂起点）。主动说合并尝试过（approval_gate+create、authority+gate）及否决理由。 |
| Q3 信任分 | 「越高越信任，靠感觉调的」 | 给参数表：初始 0.3 / 成功 +0.08 / 失败 -0.25 / 自动阈值 $20 / 门槛 0.6；讲清不对称惩罚（防刷分）和 three rules（every_time/under_threshold/blocked）；诚实说会话级内存是 demo 边界。 |
| Q5 状态机 | 「用 if status == 'paid' 判断」 | 贴出 `_ALLOWED_TRANSITIONS` dict + 守卫函数列表（review_confirmed 事件守卫 / 预算主门 / 金额副门 / expired→paid 外部事实优先 + reason_code）；讲到「非法转移在结构上不可能」和幂等（同状态转移不重复记审计）。 |
| Q7 为什么 Orders v2 | 「大家都用 PayPal 所以选了它」 | 需求映射：HITL → 账户侧审批页；可审计 → create/approve/capture 三段状态；沙盒免费 → 评委可自己验；带 De-risk 证据（2026-10-25 已验证 create→approval URL、capture 422 语义）。主动对比 Stripe 被否决的理由。 |
| Q17 MMR +16.7% | 「λ=0.6 试出来最好」 | 口径四件套：分母=20 条真实需求 × 真网快照（2026-11-14）；判定=生产函数零人工标注；含义=top-3 品类多样性 1.5→1.75；可比性=λ=1.0 退化到 1.5 证明参数真实作用，λ∈{0.3,0.5,0.7} 重合=该池规模不敏感。主动说代价（可判定率 -0.8%、团4 反降）。 |
| R1 推荐为什么独立泳道 | 「给用户多推荐几个准没错」 | 方案 A/B 是受控对照（同候选池同目标函数），混历史信号会破坏可复核性；推荐=独立第三泳道，每条必须有可复算出处（basis/query_used/search_hits）；加购复用 check_budget 同一防线，超硬预算 budget_blocked 且购物车不动；六类原因码纯函数判定一卡一主码（填品类空缺>更便宜替代>同款其他版本>同品牌>同类型>同方向），诚实说多数卡主码是 HISTORY_DIRECTION/SAME_GENRE（推荐本质是同方向不是更好）。 |

面试通用红线（本项目三个"绝不"）：**绝不假装满足（无证据判 unknown 而非 sat）；绝不编造方案（无解时 fallback 而非硬凑第二个）；绝不硬失败（单点异常降级空结果而非抛 500）。**

## 七、数字证据附录（所有数字的来源口径 + 诚实披露）

| 数字 | 数值 | 来源/口径 | 复算命令 | 诚实披露 |
|---|---|---|---|---|
| 质量门 | sat=122 / unsat=0 / unknown=26 | 30 句真实需求 × Channel3 真实检索 × 生产函数 `satisfaction.evaluate` 三态判定 | `python scripts/quality_gate.py --json out.json` | 需网络；unknown=26 反映真实检索噪声，设计为软门（松 4），unsat=0 才是硬门（基线 0） |
| 旧基线 | 20 句 sat=91/unknown=12 | 2026-11-15 扩容前 | quality_baseline.json 历史 | 扩容后不可与 30 句直接比（分母不同） |
| 检索消融 | 多样性 1.5→1.75（+16.7%） | 20 条 query × 真网快照 `docs/retrieval_live.json`（2026-11-14 抓取） | `python scripts/retrieval_ablation.py --offline`（3 秒） | 只对这份快照成立；`--update` 重刷后数字必变，不与旧报告比 |
| MMR 代价 | 可判定率 0.8682→0.8615（-0.8%） | 同上快照 | 同上 | 选入更多异质商品、部分缺证据 |
| 测试规模 | 492 collected（490 默认 + 2 e2e） | `python -m pytest -q`（apps/server） | `python -m pytest -q` | 2 个真实 sandbox 联调标 e2e，默认套件排除；2026-12-01 补退款/归属/待支付上下文 33 个用例 |
| Bad Case | 22 项 × 8 类错误模式 | `docs/bad_case_log.md`，每项含现象→根因→修复→防回归 + commit 锚点 | 阅读文档 + `git show <commit>` | 证据是 commit 不是回忆；错误模式 7→8 类（2026-11-16 加第 8 类「测试环境前提未声明」） |
| 判定诚实性 | golden 7/7 通过 | `scripts/satisfaction_golden.py` 离线回放 6+1 现场 bad case | `python scripts/satisfaction_golden.py` | 离线、无网络，判定走生产 evaluate() |
| 检索韧性 | 硬超时 20s / 熔断 60s / 缓存 30min / 429 冷却 30s | 代码常量 + resilience/rate_limit 测试 | `pytest tests/test_channel3_client_resilience.py tests/test_channel3_rate_limit.py` | 熔断与限流是两套独立机制（P1-3 与熔断解耦） |
| 推荐来源约束 | 只认 `source="channel3"`；不可用返回 disabled/empty/error | `recommendations.py` 头部注释 + build 路径 | UI 评审或阅读该文件 | 绝不用本地目录假装 Channel3 推荐；缓存 TTL 30min |
| 推荐原因码 | 6 个主码 + 纯函数判定 | `reason_codes.py` PRIORITY 元组 + classify() | `pytest tests/test_reason_codes.py` | 一张卡一个主码至多一个辅码；tier 解析不出= T6 不伪造 |
| 推荐预算护栏 | force=false 超硬预算 → budget_blocked 且购物车不动 | `add_recommendation_to_cart` 警卫段 + `check_budget` 复用 | `pytest tests/test_recommendations.py` | 价格必须来自后端 30min 缓存，客户端不能自报 |
| 支付回环 | PayPal 沙盒 create→approve→capture 已验证 | `config.py` De-risk 备注（2026-10-25）+ e2e 测试 | `pytest tests/test_paypal_sandbox_integration.py -m e2e` | 需 sandbox 凭据；live 未验证 |
| 退款资金流 | 8 项退款守卫/幂等/失败重试用例 + 2 项归属校验用例 | `tests/test_refund_flow.py`、`tests/test_callback_ownership_idempotency.py` | `pytest tests/test_refund_flow.py tests/test_callback_ownership_idempotency.py` | 退款 API 用 fake（不联网）；live 退款未验证；异步确认（webhook/对账）是已知 demo 边界 |
| 待支付上下文 | 23 项用例：重启恢复/TTL/墓碑/清理 + 坏行跳过/物理压缩/压缩失败降级/类型约束降级 + Redis 后端契约一致性 | `tests/test_pending_order_store.py`、`tests/test_pending_store_hardening.py`、`tests/test_pending_store_redis_impl.py` | `pytest tests/test_pending_order_store.py tests/test_pending_store_hardening.py tests/test_pending_store_redis_impl.py` | JSONL=演示实现（单进程，NOT multi-process safe）；生产实现 `RedisPendingStore` 已落地（同一 `MutableMapping` 契约，CI 用 fake 不依赖真实 Redis） |

---

## 八、退款（逆向资金流）+ 归属校验 + 待支付上下文持久化（2026-12-01 补，Q26–Q29）

### Q26 退款怎么设计的？为什么不是 `paid → cancelled`？

**答**：退款是**逆向资金流**，语义与「没付钱取消」完全不同，所以绝不复用 `cancelled`——否则
审计/对账分不清「没付钱取消」和「付完钱退款」。状态机扩成八态：
`draft → confirmed → paying → paid → refund_pending → refunded`，
`paid: {refund_pending, refunded}`、`refund_pending: {refunded, paid}`，
**没有 `paid → cancelled`**。三条本地守卫（迁移条件，缺一不可）：
① 必须有 `capture_id`（证明钱在 PayPal 侧确实扣成功，没有就是凭空退款）；
② 退款金额 > 0；
③ 退款金额 ≤ 未退余额（原支付 − 已退），**超额/重复退款在本地就挡住**，不依赖 PayPal 的 422 兜底。

**异步语义诚实披露**：PayPal 退款是异步的，本 Demo 把「API 返回 `refund_id`」视为成功并落
`refunded`；**生产应停在 `refund_pending`，等退款 webhook / 定时对账确认后再迁移**。资金流三态
`refund_initiated / refund_succeeded / refund_failed` 全部落审计，`refund_id` 是逆向对账的业务键；
部分退款完成后回到 `paid`，`refunded_amount` 里累计，剩余可退继续由守卫控制。网关侧
`POST /v2/payments/captures/{capture_id}/refund` 带指数退避重试，且带 `PayPal-Request-Id` 幂等键。

**幂等（防重复打款，判断顺序在调用 PayPal 之前）**：已 `refunded` → 直接成功不调 API；
已 `refund_pending` → 直接成功视为「处理中」不重复提交；其他状态拒绝。超额退款被守卫拒绝时也写
`refund_failed`——本地挡住了 ≠ 不留痕，对账时才对得上「为什么没有对应的 PayPal 流水」。
入口：`POST /api/v1/orders/{order_id}/refund`（`amount` 留空 = 退剩余全额）。复算：
`pytest tests/test_refund_flow.py`。

### Q27 订单归属怎么防「拿着别人的回跳链接认领」？

**答**：回跳 URL 里的 `session_id` 只是**声称者**，可以随便改；唯一可信来源是 `create_order`
时服务端写入订单档案的归属会话（`order.session_id`）。回跳 / 取消 / 退款三条入口都做
`claimed_session_id != owner_session_id` 校验：
- 回跳：409 + `order_ownership_violation`（`surface=paypal_callback`），**拒绝在 capture 之前**——
  绝不替别人的订单扣款；受害者会话留下证据（`claimed_session_id` / `actual_session_id`），
  声称者那边什么都不留也拿不到任何订单信息。
- 取消：不能凭 token 取消属于 A 的订单（撤销他人支付窗口同样越权），只留痕不放行。
- 退款：403（越权资金操作）+ 同一条归属冲突审计。
进程重启后 `_PENDING_ORDERS` 丢失，兜底靠 `find_order_by_paypal_token(token)` 反查订单档案——
按 `paypal_token`（服务端写入的绑定）反查，而不是信任 URL 里的 `session_id`。复算：
`pytest tests/test_callback_ownership_idempotency.py`。

### Q28 重复回跳 / 重复回调会重复扣款或重复记账吗？

**答**：不会，四层幂等：① 回跳入口先判 `order.status == paid` → 直接幂等返回（不 capture）；
② `payment_completed` 审计写前用 `has_event(session, 'payment_completed', order_id)` 查重；
③ 状态机层 `order_status_changed` 按「同订单 + 同 from→to」查重（不能只按 order_id 去重，
否则 `paid→refund_pending` 这种后续合法转移会被吞掉）；④ `transition_order` 对
`target == 当前状态` 静默放行。测试把同一 token 连续回跳两次，断言 `capture_calls` 长度为 1、
`payment_completed` 只 1 条、`to_status=paid` 的转移只 1 条。复算：
`pytest tests/test_callback_ownership_idempotency.py::test_duplicate_callback_is_side_effect_free`。

**诚实边界**：`payment_completed` 写完 → 状态翻 `paid` 之间存在崩溃窗口（append-only 审计不能回滚），
Demo 靠启动对账 `reconcile_sessions_on_startup` 补偿；生产化用 DB 事务 + 唯一索引
`(session_id, event, data->>'order_id')` 把幂等下沉为结构约束。

### Q29 待支付上下文（approval URL 映射）怎么不丢？怎么不无限堆积？

**答**：`_PENDING_ORDERS`（团购）和 `_PENDING_PAYMENTS`（单笔支付）原本是进程内 dict，两个后果：
重启（`--reload`/崩溃）清空 → 用户取消回跳找不到订单，订单卡在 `paying`；没有过期清理 →
旧 approval URL 长期可重放。现在换成 `PendingOrderStore`（`MutableMapping`，调用点零改动）：
进程内缓存 + **写穿 append-only JSONL**（`data/pending_orders/`、`data/pending_payments/`，删除写
墓碑行）+ **读路径惰性 TTL**（`PENDING_ORDER_TTL_SECONDS`，默认 3600s，`<=0` 关闭）。
为什么不引入定时器：与 session/订单过期的「读时判定」同构，少一个常驻故障点。
启动时 `reload()` + `prune_expired()` 一次。
**生产化替换路径（已落地，不是口头演进）**：`app/services/pending_store_impl/redis_store.py`
的 `RedisPendingStore` —— 同一份 `MutableMapping` 契约（`SET token <json> EX ttl` 主动过期、
无墓碑、无压缩、多实例共享 key 空间，`prune_expired/reload/compact_now` 返回 -1 兼容调用点）；
`tests/test_pending_store_redis_impl.py` 用**同一组契约测试**跑 jsonl/redis 双后端证明一致性。
审计幂等同理下沉为 DB 唯一索引。复算：`pytest tests/test_pending_order_store.py tests/test_pending_store_redis_impl.py`。

**第二批加固（诚实边界，必须主动讲）**：① **惰性清理 ≠ 文件瘦身** —— 读时过滤只改内存视图，
磁盘过期行/墓碑行仍堆积，因此每追加 `PENDING_ORDER_COMPACT_INTERVAL`（默认 200，`<=0` 关闭）条
触发一次**物理压缩**（重写只含存活记录 + `os.replace` 原子替换，失败只告警降级），启动时也压一次，
**绝不在回跳路径压缩**；② **坏行不 crash** —— 掉电留下的半截 JSON 行，加载时逐行跳过 + 告警，
写入前先内存序列化自检；③ **单进程是强约束** —— append-only + 每进程一份内存索引，
**NOT multi-process safe**（多 worker → JSONL 行交错、索引互不可见），生产切 Redis；
④ **上下文 pydantic 宽松定型**（`extra="allow"`），校验失败保留原 dict 不阻塞支付主链路；
⑤ **TTL 对齐**：业务 TTL 应 ≤ PayPal 授权有效期，否则「本地认为可用、PayPal 拒绝」。
带代码的详细版见 `docs/退款与归属校验_面试学习手册.md` Q5 补充。
> **追问级深挖（Q6–Q11）** 见 `docs/退款与归属校验_面试学习手册.md` 第九节：崩溃窗口、
> `refund_pending → paid` 状态回流、`PayPal-Request-Id` 幂等键、守卫为何用分整数、
> Redis 契约一致性 + 多实例下应用层幂等为何要下沉。带真实代码 + 可复算命令。

复算：`pytest tests/test_pending_store_hardening.py -q`。

---

## 附：最小背诵串（15 秒版自我介绍主线）

"这个项目有两个主线：**让 agent 花钱，但每一步都可审计**。支付侧：七节点 LangGraph 子图（解析→选品→授权判定→HITL 挂起→PayPal 建单→捕获→解释回写信任分），信任分走 A/B/C/D 证据闸门、默认 every_time 绝不默认放开；订单走八状态状态机（draft→confirmed→paying→paid→refund_pending→refunded，另有 cancelled/expired；paid 只能退不能取消），非法转移用转移表+守卫结构上禁止，'外部事实优先'允许迟到的 PayPal 成功回跳推翻本地过期判定，退款走 capture_id + 金额余额双守卫、已退订单幂等短路不再打款。信任侧：quality gate sat=122/unsat=0（unsat 是硬门）、MMR 重排多样性 +16.7%（λ 曲线在报告里可复算，λ=1.0 退化到 1.5 证明参数真实）、推荐是独立第三泳道（每条带可复算原因码、加购复用预算护栏不越硬预算、出处带 basis/query_used 可自己复搜）、22 个 bad case 归到 8 类错误模式、481 个测试。核心设计哲学一句话：**绝不假装——没有证据就判 unknown，没有解就不编方案，任何单点故障都显式降级而不是硬失败。**"
构造方法（面试口头讲）：把 `PayPalClient` 换成 fake（返回固定 capture payload），对同一 order 连续调用 `complete_payment` 两次，断言第二次返回成功但 `transitions` 长度不变 / `insert_audit_if_absent` 去重生效；进程内 `_PENDING_ORDERS` 重启丢失的兜底用 `session_id` 找回覆盖（模拟重启的读路径）。