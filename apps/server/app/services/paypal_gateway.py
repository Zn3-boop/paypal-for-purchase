"""PayPal Gateway - Real Payment Flow (Sandbox) using REST API."""
import os
import json
import base64
import logging
import time
import urllib.request
import urllib.error

logger = logging.getLogger(__name__)

class PayPalGateway:
    def __init__(self):
        # 优先从集中配置读（pydantic-settings 会加载 apps/server/.env）；
        # 回退到 os.getenv（CI / 环境变量注入场景）。
        client_id = ""
        client_secret = ""
        mode = os.getenv("PAYPAL_MODE", "sandbox")
        try:
            from app.core.config import get_settings

            cfg = get_settings()
            client_id = cfg.paypal_sandbox_client_id or ""
            client_secret = cfg.paypal_sandbox_secret or ""
            mode = cfg.paypal_mode or mode
        except Exception as exc:  # pragma: no cover - 配置不可用时回退 env
            logger.warning("读取集中配置失败，回退 os.getenv: %s", exc)

        self.client_id = client_id or os.getenv("PAYPAL_SANDBOX_CLIENT_ID") or os.getenv("PAYPAL_CLIENT_ID")
        self.client_secret = client_secret or os.getenv("PAYPAL_SANDBOX_SECRET") or os.getenv("PAYPAL_CLIENT_SECRET")
        self.mode = mode
        self.return_url = os.getenv("PAYPAL_RETURN_URL", "http://localhost:8000/api/v1/paypal/callback")
        self.cancel_url = os.getenv("PAYPAL_CANCEL_URL", "http://localhost:8000/api/v1/paypal/cancel")
        try:
            from app.core.config import get_settings

            cfg = get_settings()
            self.return_url = cfg.paypal_return_url or self.return_url
            self.cancel_url = cfg.paypal_cancel_url or self.cancel_url
        except Exception:  # pragma: no cover - 配置不可用时用默认值
            pass

        if not self.client_id or not self.client_secret:
            raise ValueError("Missing PAYPAL credentials")

        if self.mode == "sandbox":
            self.base_url = "https://api-m.sandbox.paypal.com"
            self.token_url = "https://api.sandbox.paypal.com/v1/oauth2/token"
        else:
            self.base_url = "https://api-m.paypal.com"
            self.token_url = "https://api.paypal.com/v1/oauth2/token"

    def _get_access_token(self) -> str:
        auth = f"{self.client_id}:{self.client_secret}"
        encoded_auth = base64.b64encode(auth.encode()).decode()
        headers = {
            "Authorization": f"Basic {encoded_auth}",
            "Content-Type": "application/x-www-form-urlencoded"
        }
        data = b"grant_type=client_credentials"
        req = urllib.request.Request(self.token_url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())["access_token"]
        except urllib.error.HTTPError as e:
            logger.error("PayPal token error: %s", e.read().decode())
            raise

    def create_order(
        self,
        amount: float,
        item_name: str = "ECV Group Purchase Order",
        return_url: str | None = None,
        cancel_url: str | None = None,
        reference_id: str = "group-purchase-ref",
        currency: str = "USD",
    ):
        access_token = self._get_access_token()
        url = f"{self.base_url}/v2/checkout/orders"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": reference_id,
                "amount": {"currency_code": currency, "value": f"{amount:.2f}"},
                "description": item_name,
            }],
            "application_context": {
                "brand_name": "ECV Group Purchase",
                "landing_page": "BILLING",
                "user_action": "PAY_NOW",
                "return_url": return_url or self.return_url,
                "cancel_url": cancel_url or self.cancel_url,
            },
        }
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read().decode())
                approval_url = next(
                    (l["href"] for l in result.get("links", []) if l.get("rel") == "approve"),
                    None,
                )
                logger.info("Order Created: %s", result["id"])
                return {
                    "order_id": result["id"],
                    "approval_url": approval_url,
                    "status": result["status"],
                }
        except urllib.error.HTTPError as e:
            logger.error("Create order error: %s", e.read().decode())
            raise

    def get_order(self, order_id: str):
        """查询订单当前状态 + 捕获证据（用于回调前校验 / 已付订单的 capture_id 回填）。

        之前只回 {order_id, status}，把 purchase_units[0].payments.captures[0] 丢掉了；
        而 capture_id 正是退款守卫的前提与 refund 路径参数。已付但缺 capture 证据的
        历史订单，只能靠这里把 PayPal 权威 capture 拿回来，所以必须带上捕获明细。
        """
        access_token = self._get_access_token()
        url = f"{self.base_url}/v2/checkout/orders/{order_id}"
        headers = {"Authorization": f"Bearer {access_token}"}
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode())
        # 保留完整 purchase_units（capture_id / 实扣金额都在里面），供 capture 回填解析。
        return {
            "order_id": result["id"],
            "status": result["status"],
            "purchase_units": result.get("purchase_units") or [],
        }

    def capture_order(self, order_id: str):
        access_token = self._get_access_token()
        url = f"{self.base_url}/v2/checkout/orders/{order_id}/capture"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }
        req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read().decode())
                pu = result["purchase_units"][0]
                capture = pu["payments"]["captures"][0]
                logger.info("Order Captured: %s status=%s", result["id"], result["status"])
                return {
                    "order_id": result["id"],
                    "status": result["status"],
                    "capture_id": capture["id"],
                    "amount": float(capture["amount"]["value"]),
                    "currency": capture["amount"]["currency_code"],
                    "final_capture": capture.get("final_capture", True),
                    "seller_protection": capture.get("seller_protection", {}).get("status", "NONE"),
                    "payer_email": (result.get("payer") or {}).get("email_address", ""),
                }
        except urllib.error.HTTPError as e:
            logger.error("Capture order error: %s", e.read().decode())
            raise

    # ---- 退款（逆向资金流）-----------------------------------------------
    # POST /v2/payments/captures/{capture_id}/refund 只接受「已捕获」的 capture_id，
    # 因此退款前必须先有 capture 证据（order_lifecycle.guard_refundable 强制的同一前提）。
    REFUND_MAX_ATTEMPTS = 3          # 1 次正常 + 2 次重试
    REFUND_RETRY_BACKOFF_SECONDS = 0.5

    def refund_capture(
        self,
        capture_id: str,
        amount: float | None = None,
        currency: str = "USD",
        *,
        request_id: str | None = None,
    ) -> dict:
        """对已捕获的支付发起退款（全额 / 部分）。

        返回 ``{"refund_id", "status", "amount", "currency", "capture_id"}``；
        refund_id 是 PayPal 侧可对账的退款单号（对账逆向流水必须落库）。

        参数：
          - amount=None 表示全额退款；本服务调用方始终显式传金额
            （订单档案里已经有 captured_amount，显式金额可避免
            「以为退全额、实际受 PayPal 默认影响」的对账歧义）。
          - request_id：PayPal-Request-Id 幂等键。默认按
            ``refund-{capture_id}-{分}`` 生成 —— 同一 capture 同一金额的重试
            会被 PayPal 去重，不会重复退款；这层保护与本地
            「refunded/refund_pending 幂等短路」构成双保险。

        重试策略：网络错误 / 5xx 指数退避重试；4xx（参数错误、已退款、余额不足）
        立即抛出，不做无意义重试 —— 退款失败必须让上层看到真实原因。
        """
        refund_cents: int | None = None
        body: dict = {}
        if amount is not None:
            refund_cents = int(round(float(amount) * 100))
            if refund_cents <= 0:
                raise ValueError(f"refund amount must be > 0, got {amount}")
            body = {
                "amount": {
                    "value": f"{refund_cents / 100:.2f}",
                    "currency_code": currency,
                }
            }

        idempotency_key = request_id or f"refund-{capture_id}-{refund_cents or 'full'}"
        last_error: Exception | None = None
        for attempt in range(1, self.REFUND_MAX_ATTEMPTS + 1):
            try:
                access_token = self._get_access_token()
                url = f"{self.base_url}/v2/payments/captures/{capture_id}/refund"
                headers = {
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    "PayPal-Request-Id": idempotency_key,
                }
                req = urllib.request.Request(
                    url, data=json.dumps(body).encode(), headers=headers, method="POST"
                )
                with urllib.request.urlopen(req, timeout=30) as resp:
                    result = json.loads(resp.read().decode())
                refund_amount = (result.get("amount") or {}).get("value")
                logger.info(
                    "Refund created: %s capture=%s status=%s amount=%s",
                    result.get("id"), capture_id, result.get("status"), refund_amount,
                )
                return {
                    "refund_id": result.get("id", ""),
                    "status": result.get("status", ""),
                    "amount": float(refund_amount) if refund_amount else 0.0,
                    "currency": (result.get("amount") or {}).get("currency_code", currency),
                    "capture_id": capture_id,
                }
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")
                logger.error(
                    "Refund error (attempt %d/%d, HTTP %s): %s",
                    attempt, self.REFUND_MAX_ATTEMPTS, e.code, detail,
                )
                if 400 <= e.code < 500:
                    raise
                last_error = RuntimeError(f"refund HTTP {e.code}: {detail}")
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                logger.warning(
                    "Refund network error (attempt %d/%d): %s",
                    attempt, self.REFUND_MAX_ATTEMPTS, e,
                )
                last_error = e

            if attempt < self.REFUND_MAX_ATTEMPTS:
                time.sleep(self.REFUND_RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1)))

        assert last_error is not None
        raise last_error

    def get_refund(self, refund_id: str) -> dict:
        """查询单笔退款详情（GET /v2/payments/refunds/{refund_id}）。

        退款是异步的：受理（201 + refund_id）≠ 到账。settle 阶段用它确认
        PayPal 侧真实终态（status=COMPLETED 才算资金真正退回买家）。
        """
        access_token = self._get_access_token()
        url = f"{self.base_url}/v2/payments/refunds/{refund_id}"
        headers = {"Authorization": f"Bearer {access_token}"}
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode())
        amount = (result.get("amount") or {}).get("value")
        return {
            "refund_id": result.get("id", refund_id),
            "status": result.get("status", ""),
            "amount": float(amount) if amount else 0.0,
            "currency": (result.get("amount") or {}).get("currency_code", "USD"),
            "capture_id": result.get("capture_id") or "",
        }

    def list_capture_refunds(self, capture_id: str) -> list[dict]:
        """列出某个 capture 下的全部退款（GET /v2/payments/captures/{id}/refunds）。

        补偿闭环的核心查询：refund_initiated 有、refund_id 无（网络中断 /
        进程崩溃导致本地没拿到 refund_id）时，主动查 PayPal 这个 capture
        实际产生了哪些退款，核对是否已经真实退款，再修正本地状态。
        """
        access_token = self._get_access_token()
        url = f"{self.base_url}/v2/payments/captures/{capture_id}/refunds"
        headers = {"Authorization": f"Bearer {access_token}"}
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode())
        refunds: list[dict] = []
        for item in result.get("refunds") or []:
            amount = (item.get("amount") or {}).get("value")
            refunds.append({
                "refund_id": item.get("id", ""),
                "status": item.get("status", ""),
                "amount": float(amount) if amount else 0.0,
                "currency": (item.get("amount") or {}).get("currency_code", "USD"),
            })
        return refunds

    def verify_webhook_signature(
        self, raw_body: bytes, headers: dict, webhook_id: str
    ) -> tuple[bool, str]:
        """校验 PayPal webhook 签名（POST /v1/notifications/verify-webhook-signature）。

        生产验签标准：把回调带的 transmission 头 + webhook_id + 原始 body 交给
        PayPal 服务端校验，只有 verification_status == "SUCCESS" 才信这个 payload。
        用 API 校验而非本地验证书链，避免自己解析/缓存 PayPal 证书。

        返回 (verified, status)：verified=True 仅当 verification_status=SUCCESS。
        raw_body 必须是 PayPal 发来的**原始字节**（不能先 json.loads 再重新序列化，
        否则签名对不上）；webhook_id 来自 PAYPAL_WEBHOOK_ID 配置。
        """
        access_token = self._get_access_token()
        url = f"{self.base_url}/v1/notifications/verify-webhook-signature"

        def _hdr(name: str) -> str:
            # FastAPI headers 大小写不敏感，但为稳妥两种形式都查
            return headers.get(name) or headers.get(name.lower()) or ""

        try:
            event = json.loads(raw_body.decode())
        except Exception as exc:
            return False, f"invalid_body: {type(exc).__name__}"

        body = {
            "auth_algo": _hdr("paypal-auth-algo"),
            "cert_url": _hdr("paypal-cert-url"),
            "transmission_id": _hdr("paypal-transmission-id"),
            "transmission_sig": _hdr("paypal-transmission-sig"),
            "transmission_time": _hdr("paypal-transmission-time"),
            "webhook_id": webhook_id,
            "webhook_event": event,
        }
        req_headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), headers=req_headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            logger.error("verify webhook signature API error: %s", e.read().decode())
            return False, f"verify_api_error: {e.code}"
        except Exception as exc:
            logger.error("verify webhook signature failed: %s", exc)
            return False, f"verify_error: {type(exc).__name__}"

        status = result.get("verification_status", "")
        return status == "SUCCESS", status

    # 语义别名：调用方按「退款」理解更自然
    refund = refund_capture


_gateway_instance = None

def get_paypal_gateway() -> PayPalGateway:
    global _gateway_instance
    if _gateway_instance is None:
        _gateway_instance = PayPalGateway()
    return _gateway_instance
