"""第三件：每租户的并发与速率限制（内存实现）。

速率用**滑动窗口日志**而不是固定窗口计数：固定窗口在边界能打出 2 倍流量
（第 9.9s 打满 rate_limit 次，第 10.1s 又是新窗口）。滑动窗口保证「任意连续 window 秒内
最多 rate_limit 次」。代价是每租户存 rate_limit 个时间戳（默认 10 个，可忽略）。

多副本部署时把状态换成 Redis：
  - 并发：`INCR key` + 过期，或带 TTL 的计数
  - 速率：ZADD + ZREMRANGEBYSCORE + ZCARD（滑动窗口），或 Lua 脚本把三步做成原子
接口保持不变即可。

锁顺序：acquire 先 t.lock 再 self._lock，release 只单独持有一把 —— 不能出现
「一边 t→self、一边 self→t」的 ABBA 顺序，否则一个租户占着锁时另一个线程 release
会把两个线程一起钉死。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field

from app import config


class QuotaExceeded(RuntimeError):
    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind          # "concurrency" | "rate" | "capacity"
        self.detail = detail


@dataclass
class _Tenant:
    running: int = 0
    hits: deque[float] = field(default_factory=deque)   # 窗口内的成功请求时间戳（升序）
    last_seen: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)


class QuotaManager:
    def __init__(
        self,
        tenant_concurrency: int | None = None,
        rate_limit: int | None = None,
        window_s: float | None = None,
        global_concurrency: int | None = None,
        max_tenants: int | None = None,
    ) -> None:
        # 注意别用 `x or default`：显式传 0（比如“这个维度不限”）会被当成未传。
        self.tenant_concurrency = (config.TENANT_MAX_CONCURRENCY
                                   if tenant_concurrency is None else tenant_concurrency)
        self.rate_limit = config.TENANT_RATE_LIMIT if rate_limit is None else rate_limit
        self.window_s = config.TENANT_RATE_WINDOW_S if window_s is None else window_s
        self.global_concurrency = (config.GLOBAL_MAX_CONCURRENCY
                                   if global_concurrency is None else global_concurrency)
        # 租户表是有界的：tenant_id 来自请求体，无界就是「谁都能把你的内存吃干净」。
        self.max_tenants = config.MAX_TENANTS if max_tenants is None else max_tenants
        self._tenants: dict[str, _Tenant] = {}
        self._global_running = 0
        self._lock = threading.Lock()
        # 排队等并发空位的线程在上面等（wait_ms > 0 时启用）
        self._cv = threading.Condition(self._lock)

    def _tenant(self, tid: str) -> _Tenant:
        with self._lock:
            t = self._tenants.get(tid)
            if t is None:
                if len(self._tenants) >= self.max_tenants:
                    self._evict_idle_locked()
                    if len(self._tenants) >= self.max_tenants:
                        raise QuotaExceeded(
                            "capacity",
                            f"租户表已满（{self.max_tenants} 个）且无空闲租户可回收",
                        )
                t = self._tenants[tid] = _Tenant()
            return t

    def _evict_idle_locked(self) -> None:
        """回收「没在跑、且最后一次请求已经超出窗口」的租户。
        还在窗口内的不收：收了等于把速率限制清零，就变成绕过限流的路子了。"""
        now = time.monotonic()
        stale = [tid for tid, t in self._tenants.items()
                 if t.running == 0 and now - t.last_seen >= self.window_s]
        for tid in stale:
            del self._tenants[tid]

    @staticmethod
    def _prune(t: _Tenant, now: float, window_s: float) -> None:
        cutoff = now - window_s
        while t.hits and t.hits[0] <= cutoff:
            t.hits.popleft()

    # ── 获取名额（成功后才需要 release） ────────────────────
    def acquire(self, tenant_id: str, *, wait_ms: float = 0) -> None:
        """拿名额。并发已满时最多等 wait_ms 毫秒，等不到再抛 429。

        注意只对并发满排队：速率超限等多久都一样（要等窗口滑动），直接拒。
        默认 wait_ms=0 保持旧行为 —— 立刻拒。
        """
        if wait_ms <= 0:
            self._try_acquire(tenant_id)
            return
        deadline = time.monotonic() + wait_ms / 1000
        while True:
            try:
                self._try_acquire(tenant_id)
                return
            except QuotaExceeded as e:
                if e.kind != "concurrency":
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise QuotaExceeded(
                        "concurrency",
                        f"{e.detail}（等了 {wait_ms:.0f}ms 仍无空位）",
                    ) from e
                with self._cv:
                    self._cv.wait(min(remaining, 0.05))

    def _try_acquire(self, tenant_id: str) -> None:
        t = self._tenant(tenant_id)
        with t.lock:
            now = time.monotonic()
            self._prune(t, now, self.window_s)
            if len(t.hits) >= self.rate_limit:
                # rate_limit=0 时 hits 是空的，不能直接取 hits[0]
                wait = (t.hits[0] + self.window_s - now) if t.hits else self.window_s
                raise QuotaExceeded(
                    "rate",
                    f"租户 {tenant_id} 超过速率上限 {self.rate_limit} 次 / {self.window_s}s"
                    f"（最早一个名额 {max(wait, 0):.1f}s 后释放）",
                )
            if t.running >= self.tenant_concurrency:
                raise QuotaExceeded(
                    "concurrency",
                    f"租户 {tenant_id} 超过并发上限 {self.tenant_concurrency}",
                )
            with self._lock:
                if self._global_running >= self.global_concurrency:
                    raise QuotaExceeded(
                        "concurrency", f"全局并发已达上限 {self.global_concurrency}",
                    )
                self._global_running += 1
            t.running += 1
            t.hits.append(now)
            t.last_seen = now

    def release(self, tenant_id: str) -> None:
        # 两把锁分开拿（见文件顶部「锁顺序」）
        with self._lock:
            self._global_running = max(0, self._global_running - 1)
            t = self._tenants.get(tenant_id)
        if t is not None:
            with t.lock:
                t.running = max(0, t.running - 1)
        # 唤醒等在 _cv 上的请求（acquire 里 wait_ms > 0 的情况）
        with self._cv:
            self._cv.notify_all()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "global_running": self._global_running,
                "global_limit": self.global_concurrency,
                "tenants": {
                    tid: {"running": t.running, "window_count": len(t.hits)}
                    for tid, t in self._tenants.items()
                },
                "tenant_count": len(self._tenants),
                "tenant_slots": self.max_tenants,
                "tenant_concurrency": self.tenant_concurrency,
                "rate_limit": self.rate_limit,
                "rate_window_s": self.window_s,
                "rate_window": "sliding",
            }
