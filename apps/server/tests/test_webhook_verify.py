"""退款 webhook 签名校验测试（2026-12-06 实装 PayPal verify-webhook-signature）。

覆盖两层：
  1. **单元层** `gateway.verify_webhook_signature`：
     请求体构造（transmission 头 + webhook_id + 原始 event）、SUCCESS 判定、
     非 SUCCESS 判定、坏 body 短路（不发 API 请求）。
  2. **端点层** `/api/v1/paypal/refund/webhook` 验签分支（TestClient + monkeypatch）：
     - 验签关闭（默认）→ 放行（向后兼容，不调 verify）
     - 验签开启 + 校验通过 → 放行处理
     - 验签开启 + 校验失败 → 401 拒绝
     - mock 模式 + 验签开启 → 仍放行（demo 兼容，不调 verify）

不依赖真实 PayPal：gateway 的 HTTP 与 verify 全部 monkeypatch / fake。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.main import app
from app.services import paypal_gateway as gw_mod

_WEBHOOK_HEADERS = {
    "paypal-auth-algo": "SHA256withRSA",
    "paypal-cert-url": "https://api.paypal.com/v1/notifications/certs/CERT-60",
    "paypal-transmission-id": "TI-1",
    "paypal-transmission-sig": "SIG-1",
    "paypal-transmission-time": "2026-12-06T00:00:00Z",
}
_EVENT = {
    "id": "WH-1",
    "event_type": "PAYMENT.CAPTURE.REFUNDED",
    "resource": {"id": "R-1", "capture_id": "CAP-1"},
}
_WEBHOOK_ID = "WHID-123"


def _bare_gateway(monkeypatch):
    """绕过 __init__（不依赖 .env 凭据），造一个可控的 PayPalGateway。"""
    g = gw_mod.PayPalGateway.__new__(gw_mod.PayPalGateway)
    g.base_url = "https://api-m.sandbox.paypal.com"
    g.client_id = "cid"
    g.client_secret = "secret"
    monkeypatch.setattr(g, "_get_access_token", lambda: "TOKEN")
    return g


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._payload


# ---------- 1. gateway.verify_webhook_signature 单元逻辑 ----------


def test_verify_signature_success_builds_correct_request(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode())
        return _FakeResp({"verification_status": "SUCCESS"})

    monkeypatch.setattr(gw_mod.urllib.request, "urlopen", fake_urlopen)
    g = _bare_gateway(monkeypatch)

    verified, status = g.verify_webhook_signature(
        json.dumps(_EVENT).encode(), dict(_WEBHOOK_HEADERS), _WEBHOOK_ID
    )

    assert verified is True
    assert status == "SUCCESS"
    assert captured["url"].endswith("/v1/notifications/verify-webhook-signature")
    body = captured["body"]
    # transmission 头逐项透传 + webhook_id + 原始 event
    assert body["transmission_id"] == "TI-1"
    assert body["transmission_sig"] == "SIG-1"
    assert body["transmission_time"] == "2026-12-06T00:00:00Z"
    assert body["auth_algo"] == "SHA256withRSA"
    assert body["cert_url"] == _WEBHOOK_HEADERS["paypal-cert-url"]
    assert body["webhook_id"] == _WEBHOOK_ID
    assert body["webhook_event"] == _EVENT


def test_verify_signature_failure_returns_false(monkeypatch):
    monkeypatch.setattr(
        gw_mod.urllib.request,
        "urlopen",
        lambda req, timeout=30: _FakeResp({"verification_status": "FAILURE"}),
    )
    g = _bare_gateway(monkeypatch)

    verified, status = g.verify_webhook_signature(
        json.dumps(_EVENT).encode(), dict(_WEBHOOK_HEADERS), _WEBHOOK_ID
    )

    assert verified is False
    assert status == "FAILURE"


def test_verify_signature_bad_body_short_circuits(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("urlopen must NOT be called for an invalid body")

    monkeypatch.setattr(gw_mod.urllib.request, "urlopen", boom)
    g = _bare_gateway(monkeypatch)

    verified, status = g.verify_webhook_signature(
        b"not json", dict(_WEBHOOK_HEADERS), _WEBHOOK_ID
    )

    assert verified is False
    assert status.startswith("invalid_body")


# ---------- 2. 端点层验签分支（TestClient + monkeypatch）----------


def _fake_settings(verify: bool, webhook_id: str, mode: str = "sandbox"):
    return SimpleNamespace(
        paypal_mode=mode,
        paypal_webhook_verify=verify,
        paypal_webhook_id=webhook_id,
    )


class _FakeVerifyGateway:
    """伪造网关：只关心 verify_webhook_signature 被怎么调、返回什么。"""

    def __init__(self, verified: bool) -> None:
        self._verified = verified
        self.verify_calls: list[tuple[bytes, dict, str]] = []

    def verify_webhook_signature(self, raw_body, headers, webhook_id):
        self.verify_calls.append((raw_body, headers, webhook_id))
        return (self._verified, "SUCCESS" if self._verified else "FAILURE")


def _post_webhook(client: TestClient, event_body: bytes):
    return client.post(
        "/api/v1/paypal/refund/webhook",
        content=event_body,
        headers={"Content-Type": "application/json", **_WEBHOOK_HEADERS},
    )


def test_endpoint_verify_off_passthrough(monkeypatch):
    """默认（验签关）放行，不调 verify —— 向后兼容现有 demo / 测试。"""
    import app.api.paypal_callback as cb

    monkeypatch.setattr(cb, "get_settings", lambda: _fake_settings(False, ""))
    fake_gw = _FakeVerifyGateway(True)
    monkeypatch.setattr(cb, "get_paypal_gateway", lambda: fake_gw)

    with TestClient(app) as client:
        r = _post_webhook(client, json.dumps(_EVENT).encode())

    assert r.status_code == 200
    assert fake_gw.verify_calls == []  # 验签关闭：从未调 verify
    assert r.json()["ok"] is False  # conftest 清空订单 → 无匹配 refund_pending，但请求已被处理


def test_endpoint_verify_on_pass(monkeypatch):
    """验签开 + 校验通过 → 放行处理，且把 webhook_id 透传给网关。"""
    import app.api.paypal_callback as cb

    monkeypatch.setattr(cb, "get_settings", lambda: _fake_settings(True, _WEBHOOK_ID))
    fake_gw = _FakeVerifyGateway(True)
    monkeypatch.setattr(cb, "get_paypal_gateway", lambda: fake_gw)

    with TestClient(app) as client:
        r = _post_webhook(client, json.dumps(_EVENT).encode())

    assert r.status_code == 200
    assert len(fake_gw.verify_calls) == 1
    assert fake_gw.verify_calls[0][2] == _WEBHOOK_ID  # webhook_id 透传


def test_endpoint_verify_on_fail_rejected_401(monkeypatch):
    """验签开 + 校验失败 → 401 拒绝，绝不处理 payload。"""
    import app.api.paypal_callback as cb

    monkeypatch.setattr(cb, "get_settings", lambda: _fake_settings(True, _WEBHOOK_ID))
    fake_gw = _FakeVerifyGateway(False)
    monkeypatch.setattr(cb, "get_paypal_gateway", lambda: fake_gw)

    with TestClient(app) as client:
        r = _post_webhook(client, json.dumps(_EVENT).encode())

    assert r.status_code == 401
    detail = r.json()["detail"]
    assert detail["status"] == "invalid_webhook_signature"
    assert detail["verification_status"] == "FAILURE"


def test_endpoint_mock_mode_forces_pass(monkeypatch):
    """mock 模式即使验签开关打开也放行（demo 兼容），不调 verify。"""
    import app.api.paypal_callback as cb

    monkeypatch.setattr(
        cb, "get_settings", lambda: _fake_settings(True, _WEBHOOK_ID, mode="mock")
    )
    fake_gw = _FakeVerifyGateway(False)  # 即使 fake 返回失败，mock 模式也不该调
    monkeypatch.setattr(cb, "get_paypal_gateway", lambda: fake_gw)

    with TestClient(app) as client:
        r = _post_webhook(client, json.dumps(_EVENT).encode())

    assert r.status_code == 200
    assert fake_gw.verify_calls == []  # mock 模式：跳过验签