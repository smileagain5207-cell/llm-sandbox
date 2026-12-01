"""配额（第三件）的单测。不需要 Docker。"""
from __future__ import annotations

import pytest

from app.quota import QuotaExceeded, QuotaManager


def test_concurrency_limit():
    q = QuotaManager(tenant_concurrency=2, rate_limit=100, window_s=10, global_concurrency=10)
    q.acquire("t")
    q.acquire("t")
    with pytest.raises(QuotaExceeded) as e:
        q.acquire("t")
    assert e.value.kind == "concurrency"
    q.release("t")
    q.acquire("t")          # 释放后可以再进来


def test_rate_limit_per_tenant():
    q = QuotaManager(tenant_concurrency=10, rate_limit=2, window_s=10, global_concurrency=10)
    for _ in range(2):
        q.acquire("a")
        q.release("a")
    with pytest.raises(QuotaExceeded) as e:
        q.acquire("a")
    assert e.value.kind == "rate"
    q.acquire("b")                     # 别的租户不受影响
    q.release("b")


def test_global_concurrency_limit():
    q = QuotaManager(tenant_concurrency=5, rate_limit=100, window_s=10, global_concurrency=2)
    q.acquire("x")
    q.acquire("y")
    with pytest.raises(QuotaExceeded) as e:
        q.acquire("z")
    assert e.value.kind == "concurrency"


def test_release_is_idempotent_enough():
    q = QuotaManager(tenant_concurrency=1, rate_limit=10, window_s=10, global_concurrency=1)
    q.acquire("t")
    q.release("t")
    q.release("t")          # 多释放一次不该把计数打成负数
    assert q.snapshot()["global_running"] == 0


def test_release_does_not_resurrect_evicted_tenant():
    """先 release 一个从未见过的租户，不该凭空长出一条记录（否则也能撑爆表）。"""
    q = QuotaManager(max_tenants=2)
    q.release("ghost")
    assert q.snapshot()["tenants"] == {}


def test_tenant_table_is_bounded_and_recycles_idle_ones():
    """tenant_id 来自请求体：表无界就是「谁都能把你的内存吃干净」。"""
    q = QuotaManager(tenant_concurrency=1, rate_limit=10, window_s=0,
                     global_concurrency=10, max_tenants=3)
    for i in range(3):
        q.acquire(f"t{i}")
        q.release(f"t{i}")
    assert q.snapshot()["tenant_count"] == 3

    # 窗口已过期（window_s=0）且都在空闲 → 第 4 个租户应该能回收旧条目进来
    q.acquire("t3")
    q.release("t3")
    assert q.snapshot()["tenant_count"] <= 3


def test_tenant_table_refuses_when_nothing_is_idle():
    q = QuotaManager(tenant_concurrency=5, rate_limit=10, window_s=60,
                     global_concurrency=10, max_tenants=2)
    q.acquire("a")
    q.acquire("b")
    with pytest.raises(QuotaExceeded) as e:
        q.acquire("c")
    assert e.value.kind == "capacity"


def test_explicit_zero_is_respected():
    """`x or default` 会把显式传的 0 当未传 —— 这类坑在限额配置里特别危险。"""
    q = QuotaManager(rate_limit=0)
    assert q.rate_limit == 0
    with pytest.raises(QuotaExceeded) as e:
        q.acquire("t")
    assert e.value.kind == "rate"
