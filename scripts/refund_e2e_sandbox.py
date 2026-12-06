#!/usr/bin/env python3
"""PayPal sandbox 退款「受理 → 真查结算」真实 e2e 验证脚本。

**诚实边界（先读这段）**：本脚本是退款核心语义（受理 ≠ 到账）对真实 PayPal sandbox 的
e2e 验证，但它依赖三个**无法在本开发沙箱内满足**的外部条件：
  1. 真实 sandbox 凭据（PAYPAL_SANDBOX_CLIENT_ID / PAYPAL_SANDBOX_SECRET）；
  2. 一个**已捕获（captured）**的 sandbox capture_id —— 因为 capture 需要买家在
     PayPal 批准页人工登录批准，无法纯脚本自动化；本脚本把它作为输入 `--capture-id`；
  3. webhook 验签的端到端还需要公网可达的回调 URL（sandbox webhook 推送）+ webhook id，
     本脚本不覆盖 webhook 推送本身，只验证退款受理→真查结算这段可自动化的核心。

因此：**本脚本在本开发环境跑不通**（无凭据 / capture 需人工 / webhook 需公网），需要在
能访问 api-m.sandbox.paypal.com、有 buyer 账号、有凭据的机器上运行。它不进 CI，不进
`pytest`（与 @pytest.mark.e2e 同级，靠人工执行）。

它验证什么（可自动化的退款语义核心）：
  1. `refund_capture(capture_id, amount)` 真实调用 sandbox 退款接口 → 拿 refund_id（受理证据）；
  2. `get_refund(refund_id)` 真实向 PayPal 二次查证该笔退款的真实终态（status）；
  3. 打印并断言「受理证据」与「真查终态」两步分离 —— 这正是 `settle_refund` 只认
     真查 COMPLETED、不信任受理即结算的生产语义在真实 PayPal 上的依据。

用法：
  # 先在 PayPal sandbox 完成一笔真实支付（建单 -> buyer 批准 -> capture），拿到 capture_id
  python scripts/refund_e2e_sandbox.py --capture-id 8XL12345 --amount 1.00

环境变量（同 scripts/paypal_de_risk_verify.py）：
  PAYPAL_SANDBOX_CLIENT_ID / PAYPAL_SANDBOX_SECRET / PAYPAL_SANDBOX_API
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# 复用服务端网关（真实 REST 调用），与生产同一条代码路径
SERVER_ROOT = Path(__file__).resolve().parent.parent / "apps" / "server"
sys.path.insert(0, str(SERVER_ROOT))


def _load_env() -> None:
    """尽力加载 apps/server/.env（同 de_risk 脚本），便于本地一把梭。"""
    try:
        from dotenv import load_dotenv

        for p in (SERVER_ROOT / ".env", Path(__file__).resolve().parent.parent / ".env"):
            if p.exists():
                load_dotenv(p)
                break
    except Exception:
        pass


def _credentials() -> tuple[str, str]:
    cid = os.getenv("PAYPAL_SANDBOX_CLIENT_ID", "") or os.getenv("PAYPAL_CLIENT_ID", "")
    secret = os.getenv("PAYPAL_SANDBOX_SECRET", "") or os.getenv("PAYPAL_CLIENT_SECRET", "")
    return cid, secret


def main() -> int:
    parser = argparse.ArgumentParser(description="PayPal sandbox 退款受理→真查结算 e2e")
    parser.add_argument("--capture-id", required=True, help="已 captured 的 sandbox capture_id")
    parser.add_argument("--amount", type=float, default=1.00, help="退款金额（默认 1.00 USD）")
    parser.add_argument("--currency", default="USD")
    args = parser.parse_args()

    _load_env()
    cid, secret = _credentials()
    if not cid or not secret:
        print("❌ 缺少 PAYPAL_SANDBOX_CLIENT_ID / PAYPAL_SANDBOX_SECRET")
        print("   请在 apps/server/.env 或环境变量里配置 sandbox 凭据后重试。")
        return 1

    from app.services.paypal_gateway import PayPalGateway

    gateway = PayPalGateway()
    print(f"mode={gateway.mode} base_url={gateway.base_url}")
    print(f"capture_id={args.capture_id} refunding {args.amount:.2f} {args.currency}\n")

    # ---- 步骤 1：受理退款（POST refund）—— 只代表 PayPal 受理，≠ 到账 ----
    print("[1/2] 受理退款 refund_capture() ...")
    try:
        accepted = gateway.refund_capture(args.capture_id, args.amount, args.currency)
    except Exception as exc:
        print(f"❌ 受理退款失败：{type(exc).__name__}: {exc}")
        print("   （常见原因：capture_id 未真正 captured / 已全额退款 / 凭据或网络问题）")
        return 2

    refund_id = accepted.get("refund_id", "")
    accepted_status = accepted.get("status", "")
    print(f"    受理返回: refund_id={refund_id} status={accepted_status}")
    if not refund_id:
        print("❌ 未拿到 refund_id（受理失败），无法继续真查。")
        return 2

    # ---- 步骤 2：真查终态（GET refund）—— settle_refund 唯一信任的终态来源 ----
    print("\n[2/2] 真查终态 get_refund() ...")
    detail = gateway.get_refund(refund_id)
    real_status = (detail.get("status") or "").upper()
    print(f"    真查返回: status={real_status} amount={detail.get('amount')}")

    print("\n=== 退款「受理 ≠ 到账」两步分离（真实 PayPal 证据）===")
    print(f"  受理证据 status = {accepted_status!r}  (refund_capture 返回，≠ 终态)")
    print(f"  真查终态 status = {real_status!r}  (get_refund 返回，settle_refund 只认 COMPLETED)")
    if real_status == "COMPLETED":
        print("  ✅ 真查 COMPLETED → settle_refund 会迁移 refunded|paid、累加 refunded_amount")
    else:
        print(f"  ⏳ 真查非 COMPLETED（{real_status}）→ settle_refund 保持 refund_pending 继续等")
    print("\n（webhook 验签端到端还需公网回调 URL + PAYPAL_WEBHOOK_ID，见交付文档 §6/§8）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())