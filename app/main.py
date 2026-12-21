"""HTTP 接口：鉴权 → 服务层（静态策略 → 配额 → 隔离执行）。

对外只有一个执行接口 + 两个观测接口，刻意做小：
执行层是安全边界的所在，接口越少，需要审计的路径越少。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app import config
from app.service import ServiceError, service

log = logging.getLogger("llm_sandbox")
app = FastAPI(title="llm-sandbox", version="0.1.0")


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
