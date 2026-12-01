"""PendingOrderStore 加固行为测试（坏行容错 / 物理压缩 / 类型约束降级）。

对应三类真实翻车场景：
  1. **坏行不 crash**：掉电 / 中途被杀留下的半截 JSON 行，启动加载跳过 + 告警；
  2. **惰性清理 ≠ 文件瘦身**：压缩后过期行 / 墓碑行被物理剔除，压缩失败降级可用；
  3. **类型约束不阻塞主链路**：脏上下文（已知字段类型不对 / 未知字段）保留原值，写入不失败。
"""
from __future__ import annotations

import json
import logging

import app.services.paypal_pending_store as mod
from app.services.paypal_pending_store import PendingOrderStore


def _lines(path) -> list[str]:
    text = path.read_text(encoding="utf-8").strip()
    return text.splitlines() if text else []


def test_corrupt_lines_are_skipped_on_load(tmp_path, caplog):
    """半截 JSON / 非对象 / 缺 token 的坏行：跳过 + 告警，绝不让启动挂掉。"""
    path = tmp_path / "p.jsonl"
    first = PendingOrderStore(path=path, clock=lambda: 100.0)
    first["OK-1"] = {"session_id": "s1"}

    with path.open("a", encoding="utf-8") as f:
        f.write('{"token": "BROKEN", "stored_at": 1.0, "context": {"session_id"\n')  # 半截
        f.write("[1, 2, 3]\n")  # 非对象
        f.write('{"stored_at": 2.0, "context": {}}\n')  # 缺 token

    with caplog.at_level(logging.WARNING):
        second = PendingOrderStore(path=path, clock=lambda: 100.0)
        assert second.reload() == 1

    assert second["OK-1"]["session_id"] == "s1"
    assert "BROKEN" not in second
    assert "corrupt line" in caplog.text


def test_lazy_cleanup_does_not_reclaim_disk_but_compact_does(tmp_path):
    """惰性清理只过滤内存视图；compact_now() 才真正回收过期行 / 墓碑行。"""
    path = tmp_path / "p.jsonl"
    store = PendingOrderStore(path=path, clock=lambda: 10.0)
    store["A"] = {"session_id": "s1"}
    store["B"] = {"session_id": "s2"}
    store.pop("A", None)  # 墓碑行落盘

    assert len(_lines(path)) == 3  # A 新增 + A 墓碑 + B 新增（磁盘未回收）

    store._clock = lambda: 10.0 + 99999  # B 也过期
    assert store.compact_now() == 0
    assert _lines(path) == [], "压缩后文件应只含存活记录（过期 + 墓碑被物理剔除）"


def test_compact_keeps_live_records_and_stays_consistent(tmp_path):
    path = tmp_path / "p.jsonl"
    store = PendingOrderStore(path=path, clock=lambda: 10.0)
    store["LIVE"] = {"session_id": "s1", "approval_url": "https://paypal/approve"}
    store["DEAD"] = {"session_id": "s2"}
    store.pop("DEAD", None)

    assert store.compact_now() == 1
    rows = [json.loads(line) for line in _lines(path)]
    assert len(rows) == 1 and rows[0]["token"] == "LIVE"

    # 压缩后内存与「重启回放」一致（压缩不动内存索引，无需 reload）
    assert store["LIVE"]["approval_url"] == "https://paypal/approve"
    restarted = PendingOrderStore(path=path, clock=lambda: 10.0)
    assert restarted.reload() == 1
    assert restarted["LIVE"]["session_id"] == "s1"


def test_auto_compact_triggers_after_interval(tmp_path, monkeypatch):
    """事件驱动物理压缩：每追加 N 条自动触发，不需要常驻定时器。"""
    monkeypatch.setenv("PENDING_ORDER_COMPACT_INTERVAL", "3")
    path = tmp_path / "p.jsonl"
    store = PendingOrderStore(path=path, clock=lambda: 10.0)

    for i in range(3):
        store[f"T{i}"] = {"session_id": f"s{i}"}
    assert len(_lines(path)) == 3, "达到阈值后应重写为 3 条存活记录（无墓碑 / 无重复）"

    store.pop("T0", None)  # 追加计数 1 < 3 → 不压缩：2 条存活 + 1 条墓碑留在文件里
    assert len(_lines(path)) == 4


def test_compact_failure_degrades_gracefully(tmp_path, monkeypatch, caplog):
    """压缩失败（磁盘满 / 权限）只告警并降级：脏文件继续走读时过滤，可用性不受影响。"""
    path = tmp_path / "p.jsonl"
    store = PendingOrderStore(path=path, clock=lambda: 10.0)
    store["A"] = {"session_id": "s1"}

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(mod.os, "replace", boom)
    with caplog.at_level(logging.WARNING):
        assert store.compact_now() == 0  # 失败返回 0，不抛异常
    assert "compact failed" in caplog.text

    # 降级可用：内存视图与回跳读路径照常工作
    assert store["A"]["session_id"] == "s1"
    assert "A" in store


def test_context_validation_keeps_extras_and_degrades_on_bad_types(tmp_path):
    """类型约束是「宽松定型」：未知字段保留；已知字段类型不合法时保留原 dict，不阻塞写入。"""
    path = tmp_path / "p.jsonl"
    store = PendingOrderStore(path=path, clock=lambda: 10.0)

    store["GOOD"] = {"session_id": "s1", "user_email": "a@b.com", "future_field": "v"}
    assert store["GOOD"] == {"session_id": "s1", "user_email": "a@b.com", "future_field": "v"}

    store["BAD"] = {"session_id": 123, "future_field": "v"}  # session_id 类型不合法
    assert store["BAD"]["session_id"] == 123, "校验失败应保留原值（可用性 > 严格性）"
    assert store["BAD"]["future_field"] == "v"


def test_unserializable_context_skips_persist_but_stays_usable(tmp_path, caplog):
    """写前自检：不可序列化的上下文（循环引用）不写坏文件，内存仍可用。"""
    path = tmp_path / "p.jsonl"
    store = PendingOrderStore(path=path, clock=lambda: 10.0)

    circular: dict = {"session_id": "s1"}
    circular["self"] = circular

    with caplog.at_level(logging.WARNING):
        store["C"] = circular  # 不抛异常
    assert "not serializable" in caplog.text

    assert store["C"]["session_id"] == "s1"
    restarted = PendingOrderStore(path=path, clock=lambda: 10.0)
    assert restarted.reload() == 0, "未落盘的记录重启后不存在（诚实边界：内存可用、不装作已持久化）"
