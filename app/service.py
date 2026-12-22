"""执行服务：字段校验之后的核心逻辑。

HTTP 入口（app/main.py）、MCP 入口（app/mcp_server.py）、
function calling 入口（app/tools.py）都调这一份，避免三条路径行为不一致 ——
安全相关的逻辑一旦有两条实现，迟早有一条会漏。
"""
from __future__ import annotations

import logging
import os
from typing import Any

from app import audit, config
from app.executor import SandboxExecutor, SandboxUnavailable, check_input_size
from app.policy import check_code
from app.quota import QuotaExceeded, QuotaManager

log = logging.getLogger("llm_sandbox")


class ServiceError(RuntimeError):
    """带 HTTP 语义的错误：status 由入口层翻译（HTTP 状态码 / MCP error / tool error）。"""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class SandboxService:
    def __init__(
        self,
        executor: SandboxExecutor | None = None,
        quota: QuotaManager | None = None,
    ) -> None:
        self._executor = executor
        self.quota = quota or QuotaManager()

    @property
    def executor(self) -> SandboxExecutor:
        if self._executor is None:
            try:
                ex = self._make_executor()
                ex.ensure_image()
            except SandboxUnavailable as e:
                raise ServiceError(503, str(e)) from e
            self._executor = ex
        return self._executor

    @staticmethod
    def _make_executor() -> SandboxExecutor:
        """SANDBOX_POOL_SIZE>0 时用预热容器池（快 ~320ms），否则走最强的冷路径。"""
        pool_size = int(os.environ.get("SANDBOX_POOL_SIZE", 0))
        if pool_size <= 0:
            return SandboxExecutor()
        from app.pool import PooledExecutor
        return PooledExecutor(size=pool_size)

    def execute(
        self,
        tenant_id: str,
        code: str,
        input_data: Any = None,
        timeout_ms: int | None = None,
    ) -> dict:
        size = len(code.encode())
        if size > config.MAX_CODE_BYTES:
            raise ServiceError(413, f"code {size}B 超过 {config.MAX_CODE_BYTES}B 上限")

        # 尺寸类校验全部放在拿配额之前：不合法请求不该占一个并发名额，
        # 也不该起来一个容器再去发现参数太大。
        try:
            check_input_size(input_data)
        except ValueError as e:
            raise ServiceError(413, str(e)) from e

        # 第一道防线：命中就直接返回，不启动容器（duration_ms = 0）
        violations = check_code(code)
        if violations:
            payload = {
                "stdout": "",
                "stderr": "; ".join(f"L{v.line} {v.rule}: {v.detail}" for v in violations),
                "exit_code": None,
                "duration_ms": 0,
                "timed_out": False,
                "oom_killed": False,
                "truncated": {},
                "result": {"violations": [v.as_dict() for v in violations]},
            }
            # 被拦的也要记：审计要能回答「谁试过跑什么」
            audit.record(tenant_id=tenant_id, code=code, result=payload,
                         violations=[v.as_dict() for v in violations])
            return payload

        try:
            self.quota.acquire(tenant_id)
        except QuotaExceeded as e:
            raise ServiceError(429, e.detail) from e

        try:
            try:
                res = self.executor.run(code, input_data=input_data, timeout_ms=timeout_ms)
            except ValueError as e:
                raise ServiceError(413, str(e)) from e
            except SandboxUnavailable as e:
                raise ServiceError(503, str(e)) from e
        finally:
            self.quota.release(tenant_id)

        log.info("exec tenant=%s exit=%s %sms timeout=%s oom=%s",
                 tenant_id, res.exit_code, res.duration_ms, res.timed_out, res.oom_killed)
        payload = res.as_dict()
        payload["result"] = res.parsed_stdout()
        audit.record(tenant_id=tenant_id, code=code, result=payload)
        return payload


service = SandboxService()
