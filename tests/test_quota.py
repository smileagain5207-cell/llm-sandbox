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


def test_rate_limit_is_a_sliding_window_not_a_fixed_one(monkeypatch):
    """固定窗口会在边界放过 2 倍流量；滑动窗口不会。

    rate_limit=2, window=10s，四次请求：
      t=0.0   拍 1 次
      t=9.9   拍 1 次（几乎踏着旧窗口边）
      t=10.1  固定窗口重置为 0 → 放行；滑动窗口里 9.9 那次还在，但 0.0 已经滑出 → 也放行
      t=10.2  固定窗口 count=1 → 放行；滑动窗口名单已满（两次都在窗口内）→ 拒
    两边只差第四次 —— 这就是边界突刺。
    """
    clock = {"now": 1000.0}
    monkeypatch.setattr("app.quota.time.monotonic", lambda: clock["now"])
    q = QuotaManager(tenant_concurrency=10, rate_limit=2, window_s=10, global_concurrency=10)

    q.acquire("t")
    q.release("t")
    clock["now"] = 1009.9
    q.acquire("t")
    q.release("t")
    clock["now"] = 1010.1
    q.acquire("t")                            # 1000.0 那次已经滑出窗口
    q.release("t")

    clock["now"] = 1010.2
    with pytest.raises(QuotaExceeded) as e:
        q.acquire("t")
    assert e.value.kind == "rate"

    clock["now"] = 1019.95                   # 1009.9 那次也滑出去了 → 又能进
    q.acquire("t")


def test_rate_limit_frees_one_slot_after_window(monkeypatch):
    clock = {"now": 500.0}
    monkeypatch.setattr("app.quota.time.monotonic", lambda: clock["now"])
    q = QuotaManager(tenant_concurrency=10, rate_limit=1, window_s=5, global_concurrency=10)
    q.acquire("a")
    q.release("a")
    clock["now"] = 504.0
    with pytest.raises(QuotaExceeded):
        q.acquire("a")
    clock["now"] = 505.1
    q.acquire("a")


def test_concurrency_rejection_does_not_consume_rate(monkeypatch):
    """并发满被拒的时候不该把速率名额吃掉 —— 否则重试几次就被双重惩罚。"""
    q = QuotaManager(tenant_concurrency=1, rate_limit=5, window_s=60, global_concurrency=10)
    q.acquire("t")                            # 占着并发
    for _ in range(3):
        with pytest.raises(QuotaExceeded) as e:
            q.acquire("t")
        assert e.value.kind == "concurrency"
    q.release("t")
    q.acquire("t")                            # 速率名额应该还剩 4 个，不该被拒
    q.release("t")
    assert q.snapshot()["tenants"]["t"]["window_count"] == 2
