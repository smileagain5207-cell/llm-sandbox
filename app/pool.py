"""预热容器池（可选执行器）。

为什么需要：一次冷执行 ~450ms，拆开看是
    create 130ms · start 190ms · python 启动 86ms · logs 13ms · remove 38ms
其中 create + start（320ms）是**与用户代码无关的固定成本**。池化就是把它挪出关键路径。

安全不变式（很重要，别被「池化」两个字骗了）：
    一个容器**只会被执行一次**。池子里存的是「已创建、已启动、还没跑过任何用户代码」的容器
    （PID 1 是 `sleep`），拿到后通过 `docker exec` 在其命名空间里跑一次代码，
    跑完立刻销毁并补一个新的。所以：
      * 不存在「上一个租户留下的 /tmp 文件被下一个租户看到」
      * 不存在「用户代码改坏了容器状态再复用」
    池化省的是 create/start 的固定开销，**不是**复用运行环境。

为什么不用 `docker exec` 跑多次？那就是共享环境了，多租户下是安全事故，不是性能优化。

与冷路径的差异（诚实清单）：
  * OOM 判定从 `State.OOMKilled` 改为「exec 退出码 137 且非超时」——因为 PID 1 是 sleep，
    python 被 cgroup OOM kill 后容器本身还活着。这是启发式，不是内核级信号。
  * 池化容器有最长存活时间（默认 120s），超时的容器会被丢弃重建，避免长期驻留。
"""
from __future__ import annotations

import contextlib
import queue
import threading
import time
from collections import deque
from typing import Any

from docker.errors import APIError, NotFound
from docker.models.containers import Container

from app import config
from app.executor import (
    EMPTY_INPUT_ENV,
    ExecResult,
    SandboxExecutor,
    _truncate,
    encode_input_env,
    sandbox_source,
)

# 占位命令：容器活着但不干活，等 docker exec 送进来的用户代码
HOLD_CMD = ["sleep", "600"]


class PooledExecutor(SandboxExecutor):
    def __init__(
        self,
        size: int = 2,
        max_idle_s: float = 120.0,
        async_teardown: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.size = max(1, size)
        self.max_idle_s = max_idle_s
        self.async_teardown = async_teardown
        self._free: queue.LifoQueue[tuple[Container, float]] = queue.LifoQueue()
        self._lock = threading.Lock()
        self._closed = False
        self._hits = 0
        self._misses = 0
        self._creating = 0
        self._served: deque[str] = deque(maxlen=200)   # 用过的容器 id（验证「一次一用」）
        self._refiller = threading.Thread(target=self._refill_loop, name="pool-refill",
                                          daemon=True)
        self._refiller.start()

    # ── 池维护 ──────────────────────────────────────────────
    def _spawn_warm(self) -> tuple[Container, float]:
        kwargs = self._create_kwargs(HOLD_CMD, EMPTY_INPUT_ENV, config.DEFAULT_TIMEOUT_MS)
        c = self.client.containers.create(**kwargs)
        c.start()
        return c, time.monotonic()

    def _refill_loop(self) -> None:
        while not self._closed:
            with self._lock:
                need = self._free.qsize() + self._creating < self.size
                if need:
                    self._creating += 1
            if not need:
                time.sleep(0.02)
                continue
            try:
                self._free.put(self._spawn_warm())
            except (APIError, NotFound):
                time.sleep(0.2)
            except Exception:                      # noqa: BLE001 - 后台线程不能死
                time.sleep(0.5)
            finally:
                with self._lock:
                    self._creating -= 1

    def _acquire(self) -> tuple[Container, bool]:
        """返回 (容器, 是否命中预热池)。"""
        while True:
            try:
                c, born = self._free.get_nowait()
            except queue.Empty:
                with self._lock:
                    self._misses += 1
                return self._spawn_for_run(), False
            try:
                c.reload()
            except (APIError, NotFound):
                continue
            if c.status == "running" and time.monotonic() - born < self.max_idle_s:
                with self._lock:
                    self._hits += 1
                return c, True
            self._destroy(c)                       # 过期或已死：丢弃重来

    def _spawn_for_run(self) -> Container:
        """池子没预热好时的快速路：一样用 hold 命令，用户代码永远靠 exec 送进去。"""
        return self._spawn_warm()[0]

    def _destroy(self, c: Container) -> None:
        with contextlib.suppress(APIError, NotFound):
            c.kill()
        with contextlib.suppress(APIError, NotFound):
            c.remove(force=True)

    # ── 执行 ────────────────────────────────────────────────
    def run(
        self,
        code: str,
        *,
        input_data: Any = None,
        timeout_ms: int | None = None,
    ) -> ExecResult:
        timeout_ms = min(timeout_ms or config.DEFAULT_TIMEOUT_MS, config.MAX_TIMEOUT_MS)
        input_env = encode_input_env(input_data)     # 超上限 → ValueError → 413
        program = sandbox_source(code, mode=self.mode)

        container, warm = self._acquire()
        with self._lock:
            self._served.append(container.id)
        started = time.monotonic()
        timed_out = False
        api = self.client.api
        try:
            exec_id = api.exec_create(
                container.id,
                cmd=["python", "-I", "-u", "-c", program],
                environment={
                    **input_env,
                    "PYTHONUNBUFFERED": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONHASHSEED": "0",
                },
                user="65534:65534",
                workdir="/",
                stdout=True,
                stderr=True,
            )["Id"]

            box: dict[str, Any] = {}

            def _collect() -> None:
                try:
                    box["out"] = api.exec_start(exec_id, demux=True, stream=False)
                except Exception as e:            # noqa: BLE001 - 容器被杀时连接会断
                    box["err"] = e

            worker = threading.Thread(target=_collect, daemon=True)
            worker.start()
            worker.join(timeout_ms / 1000)
            if worker.is_alive():
                timed_out = True
                self._destroy(container)          # 杀容器 = 杀掉容器内所有进程
                worker.join(5)

            duration_ms = int((time.monotonic() - started) * 1000)
            exit_code = None
            try:
                exit_code = api.exec_inspect(exec_id).get("ExitCode")
            except (APIError, NotFound):
                exit_code = 137 if timed_out else None

            stdout_raw, stderr_raw = b"", b""
            if not timed_out and box.get("out"):
                out = box["out"]
                if isinstance(out, tuple):
                    stdout_raw, stderr_raw = out[0] or b"", out[1] or b""
                else:
                    stdout_raw = out or b""

            stdout, cut_out = _truncate(stdout_raw, config.MAX_STDOUT_BYTES)
            stderr, cut_err = _truncate(stderr_raw, config.MAX_STDERR_BYTES)
            return ExecResult(
                stdout=stdout,
                stderr=stderr,
                exit_code=exit_code,
                duration_ms=duration_ms,
                timed_out=timed_out,
                oom_killed=(exit_code == 137 and not timed_out),
                truncated={"stdout": cut_out, "stderr": cut_err},
                phases={"warm": warm, "mode": self.mode},
            )
        finally:
            if self.async_teardown:
                threading.Thread(target=self._destroy, args=(container,), daemon=True).start()
            else:
                self._destroy(container)

    # ── 观测 ────────────────────────────────────────────────
    def stats(self) -> dict:
        with self._lock:
            return {"size": self.size, "warm_free": self._free.qsize(),
                    "hits": self._hits, "misses": self._misses}

    def served_ids(self) -> list[str]:
        with self._lock:
            return list(self._served)

    def close(self) -> None:
        """关闭池子，并保证不留下容器（包括正在后台创建的那一个）。"""
        self._closed = True
        if self._refiller.is_alive():
            self._refiller.join(timeout=5)
        # 后台线程可能在 close 前一刻刚 create 完，所以关完线程再排空一次
        for _ in range(3):
            drained = False
            while True:
                try:
                    c, _ = self._free.get_nowait()
                except queue.Empty:
                    break
                drained = True
                self._destroy(c)
            if not drained:
                break
            time.sleep(0.1)
