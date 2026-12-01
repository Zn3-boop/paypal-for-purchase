"""待支付上下文存储的**实现层**（接口契约见各实现模块的 docstring）。

- `paypal_pending_store.PendingOrderStore`：JSONL 演示实现（单进程、惰性 TTL、物理压缩）
- `pending_store_impl.redis_store.RedisPendingStore`：Redis 生产实现（多实例、主动 TTL）

两者满足同一份 `MutableMapping[str, dict]` 契约，业务调用点零改动即可切换；
`tests/test_pending_store_redis_impl.py` 用**同一组契约测试**分别跑两个后端来证明这一点。
"""
from app.services.pending_store_impl.redis_store import RedisPendingStore

__all__ = ["RedisPendingStore"]
