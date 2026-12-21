"""把沙箱包成一个「工具」，给三条路径共用同一份定义：

  * MCP 客户端（Claude Desktop / Cursor / 任何支持 MCP 的 agent）
  * OpenAI 风格 function calling（tools=[...]）
  * 自己写的 agent 循环（scripts/agent_demo.py）

三处共用 `/v1/execute` 的同一份执行逻辑，避免「换个入口就换个安全策略」。
"""
from __future__ import annotations

from typing import Any

from app.service import ServiceError, service

TOOL_NAME = "execute_python"

DESCRIPTION = (
    "在隔离沙箱中执行 Python 代码并返回 stdout。"
    "适用场景：需要对数据做精确计算（求和、税率、统计、环比）时用它，不要自己口算。"
    "限制：无网络、根文件系统只读、非 root、内存 256MB、默认超时 5 秒；"
    "只能 import 纯计算模块（math/json/statistics/datetime/pandas 等）；"
    "结果请用 print(json.dumps(...)) 输出，输入数据通过 data 参数传入，代码里用 DATA 变量访问。"
)

# OpenAI 风格 function calling schema
OPENAI_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "完整可执行的 Python 代码；输入数据从 DATA 变量读取，结果用 print 输出 JSON",
                },
                "data": {
                    "type": "object",
                    "description": "传给代码的数据，代码里以 DATA 访问",
                },
                "timeout_ms": {
                    "type": "integer",
                    "description": "执行超时（毫秒），默认 5000，上限 30000",
                    "minimum": 1,
                    "maximum": 30000,
                },
            },
            "required": ["code"],
        },
    },
}


def execute_python(
    code: str,
    data: Any = None,
    timeout_ms: int = 5000,
    tenant_id: str = "tool",
) -> dict:
    """真实执行入口。返回结构同 /v1/execute。"""
    try:
        return service.execute(tenant_id=tenant_id, code=code,
                               input_data=data, timeout_ms=timeout_ms)
    except ServiceError as e:
        return {"exit_code": None, "stdout": "", "stderr": e.detail,
                "duration_ms": 0, "timed_out": False, "oom_killed": False,
                "truncated": {}, "result": {"error": e.detail, "status": e.status}}


def dispatch(name: str, arguments: dict) -> dict:
    """按工具名分派 —— agent 循环里拿到的 tool_call 直接丢进来。

    只透传 schema 里声明过的参数：模型 occasionally 会多塞一个 `thought` /
    `explanation` 之类的字段，直接 `**arguments` 会把 TypeError 丢给调用方，
    而这种错完全不该让 agent 看到。
    """
    if name != TOOL_NAME:
        return {"error": f"unknown tool: {name}"}
    allowed = set(OPENAI_TOOL["function"]["parameters"]["properties"])
    unknown = set(arguments) - allowed
    kwargs = {k: v for k, v in arguments.items() if k in allowed}
    out = execute_python(**kwargs)
    if unknown:
        out["ignored_arguments"] = sorted(unknown)
    return out
