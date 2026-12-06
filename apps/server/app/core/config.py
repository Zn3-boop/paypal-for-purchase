"""Centralized settings for deployment-critical configuration.

Why this file exists
--------------------
The server previously read every configuration value ad-hoc via ``os.getenv``
scattered across modules. That makes deployment (Railway / Render / Vercel)
error-prone: there is no single contract describing which environment
variables the service needs.

This module uses `pydantic-settings` to define a typed ``Settings`` model for
the values that matter at deploy time:

   * LLM API (chat / agent replies)
  * CORS (must lock down the deployed web origin)

Design constraints
------------------
1. Configuration is validated by tests across environments
   that mutate ``os.environ`` with ``patch.dict`` *at call time*. So this
   module must never memoize a single resolved ``Settings`` instance in a way
   that would freeze stale environment values. We expose a plain ``settings``
   getter that constructs a fresh ``Settings`` on demand; callers that want a
   one-shot value use ``settings()`` directly.

2. Deep / long-tail tuning knobs (RAG store dirs, model polling thresholds,
   LangGraph recursion limits, …) stay where they are as plain
   ``os.getenv(...)`` reads. Only deployment-critical values are centralized.

3. ``extra="ignore"`` keeps forward compatibility with the many variables in
   ``apps/server/.env`` that are not (yet) modelled here.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# apps/server/env/.env e.g. D:\ecv - 副本\apps\server\.env
_SERVER_DIR = Path(__file__).resolve().parents[2]
_DEFAULT_ENV_FILE = _SERVER_DIR / ".env"


class Settings(BaseSettings):
    """Deployment-critical configuration read from the environment.

    Field names are intentionally aligned with the variable names
    used in ``apps/server/.env.example``. pydantic-settings resolves environment variables
    case-insensitively by default.
    """

    model_config = SettingsConfigDict(
        env_file=_DEFAULT_ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---------- Channel3 (payment/shopping L1 real product search) ----------
    # 支付子图 taste_select 使用真实商品搜索替代本地目录猜排。
    # base_url 留空则使用 SDK 默认生产端点 https://api.trychannel3.com。
    channel3_api_key: str = ""
    channel3_base_url: str = ""
    channel3_timeout_seconds: float = 5.0
    channel3_connect_timeout_seconds: float = 3.0
    channel3_max_retries: int = 1
    channel3_language: str = ""
    channel3_country: str = ""
    channel3_currency: str = ""
    # 演示机 DNS 可能被污染（网关把 api.trychannel3.com 的 AWS 记录解析成 127.0.0.1，
    # 2026-11-10 实测时好时坏）。逗号分隔的固定 IP 列表：设置后在应用层绕过系统解析，
    # TLS 的 SNI/Host/证书校验仍基于域名本身 —— 不改 hosts、不关校验、无需管理员权限。
    channel3_dns_pin: str = ""
    # ---------- P1-1 支付前 offer 重校验（2026-11-14） ----------
    # 价格快照是「检索时点」的事实；从检索到真正付 PayPal 之间可能隔了十几分钟，
    # 商家可能已改价/缺货。开启后 /paypal/create_order 会对 Channel3 商品按 offer_url
    # 实时回源一次（SDK products.lookup），缺货/下架直接拦截，价差超阈值要求重新确认。
    # 缺省关闭：回源是真实网络请求，会拖慢支付且在断网环境会误伤（demo 默认不挡路）；
    # 严肃采购接入时打开。失败语义默认「无法校验 → 拦截」（fail-closed，诚实：没证据
    # 就按最新快照扣款，是把"不知道"当成"没涨价"），也可用 *_FAIL_OPEN 改成放行+审计。
    channel3_offer_recheck_enabled: bool = False
    channel3_offer_recheck_max_single_rise: float = 0.10  # 单件涨幅 >10% 拦截
    channel3_offer_recheck_max_basket_rise: float = 0.05  # 整篮涨幅 >5% 拦截
    channel3_offer_recheck_fail_open: bool = False  # 回源失败时是否放行（默认拦截）

    # ---------- P1-3 Channel3 429 限流显式降级（2026-11-15） ----------
    # 熔断（60s）针对**故障**（5xx/网络/超时）；429 限流是「上游忙」不是故障，
    # 不该打开熔断把后续请求全部短路 60s。开启后 429 走独立短冷却（默认 30s），
    # 冷却期内直接降级本地目录（reason_code=limit_cooldown），冷却结束自动恢复；
    # 429 本身记为 reason_code=rate_limited，审计/面板可区分「限流」与「故障」。
    # 默认开启：只细分已有错误路径，不改变正常请求；关闭后 429 并入普通错误（熔断）。
    channel3_rate_limit_degrade_enabled: bool = True
    channel3_rate_limit_cooldown_seconds: float = 30.0

    # ---------- LLM (chat / agent replies) ----------
    llm_api_key: str = ""
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_model: str = "openai/gpt-4o-mini"
    llm_mode: str = "mock"  # mock = 规则近似意图/解释；real = 真实调用 OpenAI 兼容 LLM
    llm_timeout_seconds: float = 45.0

    # ---------- CORS ----------
    cors_allow_all: bool = False
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # ---------- PayPal (Orders v2 checkout / Payouts) ----------
    paypal_mode: str = "sandbox"
    paypal_sandbox_client_id: str = ""
    paypal_sandbox_secret: str = ""
    paypal_sandbox_api: str = "https://api-m.sandbox.paypal.com"
    paypal_rest_api: str = ""  # 生产环境; 为空时由 mode 推导
    paypal_return_url: str = "http://localhost:8000/api/v1/paypal/callback"
    paypal_cancel_url: str = "http://localhost:8000/api/v1/paypal/cancel"

    # ---------- 退款结算语义（逆向资金流，2026-12-06）----------
    # PayPal 退款是异步的：POST refund 返回 200 + refund_id 只代表「已受理」，
    # 不代表资金已真正退回买家（PayPal 侧有异步审核）。两种结算语义：
    #   immediate —— refund_order 受理后在同一进程内立刻 settle_refund 确认终态。
    #                仅供 demo / sandbox：沙盒 webhook 常不可靠，停在 refund_pending
    #                会让演示卡死在中间态。
    #   async     —— 受理后停在 refund_pending，由退款 webhook / 定时对账任务调用
    #                settle_refund 核验 PayPal 真实终态后再迁 refunded|paid。生产标准。
    # 生产部署务必设 REFUND_SETTLEMENT=async。
    refund_settlement: str = "immediate"

    # ---------- 退款 webhook 验签（生产上线阻塞项，2026-12-06）----------
    # 退款 webhook /paypal/refund/webhook 默认放行（demo / 现有测试兼容）。
    # 生产上线必须：
    #   1. 在 PayPal Developer Dashboard 为该 webhook 创建订阅，拿到 webhook id
    #      填 PAYPAL_WEBHOOK_ID；
    #   2. 设 PAYPAL_WEBHOOK_VERIFY=true —— 端点会用 PayPal
    #      /v1/notifications/verify-webhook-signature 校验 transmission 签名；
    #   3. 验签失败直接 401，只信验签通过后的 payload。
    # 不设 webhook_id / verify=false 时端点放行，但纵深防御仍在：结算前必向 PayPal
    # 二次查证真实终态，伪造回调最多触发一次无害查询，资损为零。
    paypal_webhook_id: str = ""
    paypal_webhook_verify: bool = False

    # ---------- 前端地址（PayPal 回跳后浏览器落地页）----------
    # 必须与 apps/web 的 dev 端口一致（package.json: vite --port 3000）。
    # 前端落地页地址（PayPal 批准/取消后浏览器跳转目标）。
    # 默认与 Vite dev（5173）一致；务必与 .env 里的 FRONTEND_BASE_URL 保持同步，
    # 否则回调成功后会跳到一个并没有在监听的端口（历史事故：默认 3000，页面打不开）。
    frontend_base_url: str = "http://localhost:3000"

    # ---------- Payment agent（授权边界支付子图）----------
    payment_mode: str = "mock"  # mock = 假订单全链路；real = 真实 PayPal sandbox 订单

    # ---------- Application ----------
    app_env: str = "development"


def get_settings(*, cache: bool = False) -> Settings:
    """Return a Settings instance.

    ``cache=False`` (default) always reads the freshest environment variables,
    which is required by tests that mutate ``os.environ`` between calls.
    ``cache=True`` freezes the first resolution (fine for app startup paths
    that run exactly once, e.g. CORS config in ``main.py``).
    """
    if cache:
        return _cached_settings()
    return Settings()


@lru_cache(maxsize=1)
def _cached_settings() -> Settings:
    return Settings()