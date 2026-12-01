"""待审批支付上下文持久化（PendingOrderStore）的行为测试。

覆盖三件最容易在真实环境里翻车的事：
  1. **重启恢复**：进程重启后 `_PENDING_ORDERS` 仍能还原（原内存 dict 直接清空）；
  2. **TTL 过期**：过期的 approval_url 不可重放，且不会无限堆积；
  3. **墓碑删除**：`pop` 之后再 reload 不会把已删除的映射读回来（append-only 日志的坑）。
"""
from __future__ import annotations

from app.services.paypal_pending_store import PendingOrderStore


def _store(path, clock) -> PendingOrderStore:
    return PendingOrderStore(path=path, clock=clock)


def test_mutablemapping_semantics(tmp_path):
    """`[t] = ctx` / `.get` / `.pop` / `in` 全部保持 dict 语义（调用点零改动）。"""
    s = _store(tmp_path / "p.jsonl", clock=lambda: 100.0)
    s["T1"] = {"session_id": "s1", "local_order_id": "ord_1"}

    assert "T1" in s
    assert s.get("T1") == {"session_id": "s1", "local_order_id": "ord_1"}
    assert s.get("missing", {}) == {}
    popped = s.pop("T1", None)
    assert popped == {"session_id": "s1", "local_order_id": "ord_1"}
    assert "T1" not in s
    assert s.pop("T1", None) is None


def test_restart_reload_restores_context(tmp_path):
    """重启恢复：新实例从同一 JSONL 回放映射（原来纯内存 dict 会清空）。"""
    path = tmp_path / "p.jsonl"
    first = _store(path, clock=lambda: 100.0)
    first["TOKEN-A"] = {"session_id": "s1", "approval_url": "https://paypal/approve"}
    first["TOKEN-B"] = {"session_id": "s2", "approval_url": "https://paypal/2"}

    # 模拟重启：全新实例 + 同一路径
    second = _store(path, clock=lambda: 100.0)
    assert second["TOKEN-A"]["approval_url"] == "https://paypal/approve"
    assert second["TOKEN-B"]["session_id"] == "s2"
    assert len(second) == 2


def test_ttl_expiry_blocks_replay(tmp_path):
    """TTL 过期：过期即视为不存在（不续期，避免旧 approval_url 无限重放）。"""
    now = 1000.0
    s = _store(tmp_path / "p.jsonl", clock=lambda: now)

    s["TOKEN-TTL"] = {"session_id": "s1"}
    assert "TOKEN-TTL" in s  # TTL 内可见

    # 时间前进 2 小时（默认 TTL 1 小时）
    now = 1000.0 + 7200
    s._clock = lambda: now
    assert "TOKEN-TTL" not in s
    assert s.get("TOKEN-TTL", {}) == {}

    # 过期后新建实例重启也不能复活
    reloaded = _store(tmp_path / "p.jsonl", clock=lambda: now)
    assert reloaded.reload() == 0
    assert "TOKEN-TTL" not in reloaded


def test_tombstone_delete_survives_reload(tmp_path):
    """墓碑删除：pop 之后 reload 不会把已删除映射读回来。"""
    path = tmp_path / "p.jsonl"
    first = _store(path, clock=lambda: 10.0)
    first["TOKEN-D"] = {"session_id": "s1"}
    first.pop("TOKEN-D", None)

    second = _store(path, clock=lambda: 10.0)
    assert "TOKEN-D" not in second
    assert second.get("TOKEN-D") is None


def test_clear_and_prune_expired(tmp_path):
    """clear 清空内存 + 落盘；prune_expired 返回清理条数。"""
    path = tmp_path / "p.jsonl"
    s = _store(path, clock=lambda: 5.0)
    s["A"] = {"session_id": "s1"}
    s["B"] = {"session_id": "s2"}
    assert s.prune_expired() == 0  # 都在 TTL 内

    s._clock = lambda: 5.0 + 99999
    assert s.prune_expired() == 2

    s.clear()
    assert len(s) == 0
    # 落盘文件已删除，新实例也是空的
    assert _store(path, clock=lambda: 5.0).reload() == 0
