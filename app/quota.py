"""第三件：每租户的并发与速率限制（内存实现）。

多副本部署时把 `_state` 换成 Redis：
  - 并发：`INCR key` + 过期，或用一个带 TTL 的计数
  - 速率：`INCR key` + `EXPIRE window`（固定窗口），或 Lua 脚本做令牌桶
接口保持不变即可。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from app import config


class QuotaExceeded(RuntimeError):
    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind          # "concurrency" | "rate"
        self.detail = detail


@dataclass
class _Tenant:
    running: int = 0
    window_start: float = 0.0
    window_count: int = 0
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
        """回收「没在跑、且速率窗口已过期」的租户。窗口还没过的不收：
        收了等于把限制清零，就变成绕过速率限制的路子了。"""
        now = time.monotonic()
        stale = [tid for tid, t in self._tenants.items()
                 if t.running == 0 and now - t.window_start >= self.window_s]
        for tid in stale:
            del self._tenants[tid]

    # ── 获取名额（成功后才需要 release） ────────────────────
    def acquire(self, tenant_id: str) -> None:
        t = self._tenant(tenant_id)
        with t.lock:
            now = time.monotonic()
            if now - t.window_start >= self.window_s:
                t.window_start = now
                t.window_count = 0
            if t.window_count >= self.rate_limit:
                raise QuotaExceeded(
                    "rate",
                    f"租户 {tenant_id} 超过速率上限 {self.rate_limit} 次 / {self.window_s}s",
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
            t.window_count += 1

    def release(self, tenant_id: str) -> None:
        with self._lock:
            t = self._tenants.get(tenant_id)
            if t is not None:
                with t.lock:
                    t.running = max(0, t.running - 1)
            self._global_running = max(0, self._global_running - 1)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "global_running": self._global_running,
                "global_limit": self.global_concurrency,
                "tenants": {
                    tid: {"running": t.running, "window_count": t.window_count}
                    for tid, t in self._tenants.items()
                },
                "tenant_count": len(self._tenants),
                "tenant_slots": self.max_tenants,
                "tenant_concurrency": self.tenant_concurrency,
                "rate_limit": self.rate_limit,
                "rate_window_s": self.window_s,
            }
