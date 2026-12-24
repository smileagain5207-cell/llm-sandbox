"""HTTP 接口：鉴权 → 服务层（静态策略 → 配额 → 隔离执行）。

对外只有一个执行接口 + 两个观测接口，刻意做小：
执行层是安全边界的所在，接口越少，需要审计的路径越少。
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app import config
from app.executor import SandboxUnavailable
from app.service import ServiceError, effective_pool_size, service

log = logging.getLogger("llm_sandbox")


@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动：回收上一次进程留下的容器（上次被 kill 时 finally 没机会执行，只删超龄的）。
    关闭：销毁池里的 warm 容器，别留到下一个进程。"""
    if config.REAP_ON_START:
        try:
            n = service.executor.reap_stale()
            if n:
                log.info("启动回收：删了 %d 个残留容器", n)
        except (ServiceError, SandboxUnavailable) as e:
            log.warning("启动跳过残留容器回收：%s", e)
    try:
        yield
    finally:
        service.close()


app = FastAPI(title="llm-sandbox", version="0.2.0", lifespan=lifespan)


class ExecuteRequest(BaseModel):
    tenant_id: str = Field(min_length=1, max_length=64)
    code: str
    input: Any = None
    timeout_ms: int | None = Field(default=None, gt=0)


class ExecuteResponse(BaseModel):
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    duration_ms: int = 0
    timed_out: bool = False
    oom_killed: bool = False
    truncated: dict[str, bool] = Field(default_factory=dict)
    result: Any = None          # stdout 是合法 JSON 时，这里给出解析结果


def require_token(x_api_key: str | None = Header(default=None)) -> None:
    if config.API_TOKEN and x_api_key != config.API_TOKEN:
        raise HTTPException(status_code=401, detail="invalid X-API-Key")


def _run(req: ExecuteRequest) -> ExecuteResponse:
    try:
        payload = service.execute(
            tenant_id=req.tenant_id,
            code=req.code,
            input_data=req.input,
            timeout_ms=req.timeout_ms,
        )
    except ServiceError as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from e
    return ExecuteResponse(**payload)


@app.get("/healthz")
def healthz() -> dict:
    try:
        ex = service.executor
    except ServiceError as e:
        return {"ok": False, "detail": e.detail}
    return {"ok": True, "image": ex.image, "runtime": ex.runtime or "runc",
            "mode": ex.mode}


@app.get("/v1/limits", dependencies=[Depends(require_token)])
def limits() -> dict:
    return {
        "memory_mb": config.MEMORY_MB,
        "nano_cpus": config.NANO_CPUS,
        "pids_limit": config.PIDS_LIMIT,
        "timeout_ms_default": config.DEFAULT_TIMEOUT_MS,
        "timeout_ms_max": config.MAX_TIMEOUT_MS,
        "max_code_bytes": config.MAX_CODE_BYTES,
        "max_input_bytes": config.MAX_INPUT_BYTES,
        "max_stdout_bytes": config.MAX_STDOUT_BYTES,
        "max_stderr_bytes": config.MAX_STDERR_BYTES,
        "mode": config.SANDBOX_MODE,
        "audit_log": bool(config.AUDIT_LOG),
        "queue_wait_ms": min(config.QUEUE_WAIT_MS, config.MAX_QUEUE_WAIT_MS),
        "pool_size": effective_pool_size(int(os.environ.get("SANDBOX_POOL_SIZE", 0))),
        # 全局并发上限 × 单次限额 = 这台机器上的硬天花板
        "max_total_memory_mb": config.GLOBAL_MAX_CONCURRENCY * config.MEMORY_MB,
        "max_total_cpus": round(config.GLOBAL_MAX_CONCURRENCY * config.NANO_CPUS / 1e9, 2),
        "quota": service.quota.snapshot(),
    }


@app.post("/v1/execute", response_model=ExecuteResponse, dependencies=[Depends(require_token)])
def execute(req: ExecuteRequest) -> ExecuteResponse:
    return _run(req)


@app.post("/v1/execute_async", response_model=ExecuteResponse,
          dependencies=[Depends(require_token)])
async def execute_async(req: ExecuteRequest) -> ExecuteResponse:
    """异步版本：把阻塞的 docker 调用丢到线程池，避免卡住事件循环。"""
    return await run_in_threadpool(_run, req)
