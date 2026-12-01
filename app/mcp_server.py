"""MCP server（stdio）：把 execute_python 暴露给任何支持 MCP 的 agent。

挂载方式（Claude Desktop / Cursor / Pi 等）：

    {
      "mcpServers": {
        "llm-sandbox": {
          "command": "D:\\\\github_project\\\\llm-sandbox\\\\.venv\\\\Scripts\\\\python.exe",
          "args": ["-m", "app.mcp_server"],
          "cwd": "D:\\\\github_project\\\\llm-sandbox"
        }
      }
    }

Pi 的话一条命令即可：`pi mcp add sandbox -- .venv/Scripts/python.exe -m app.mcp_server`

启动（调试用）：python -m app.mcp_server
"""
from __future__ import annotations

import asyncio
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from app import config
from app.tools import DESCRIPTION, TOOL_NAME, execute_python

mcp = MCPServer(
    name="llm-sandbox",
    instructions=(
        "需要精确计算时调用 execute_python，不要自己口算。"
        "代码只能 import 纯计算模块；没有网络、不能写盘、不能读系统文件。"
        "结果用 print(json.dumps(...)) 输出。"
    ),
)


@mcp.tool(name=TOOL_NAME, description=DESCRIPTION)
async def execute_python_tool(
    code: str,
    data: Any = None,
    timeout_ms: int = 5000,
) -> dict:
    # 同步的 docker 调用丢到线程里，别卡住 MCP 的事件循环
    return await asyncio.to_thread(
        execute_python, code, data, timeout_ms, "mcp",
    )


@mcp.tool(name="sandbox_limits", description="返回沙箱的硬限额（内存/CPU/PID/超时/输出上限）。")
async def sandbox_limits() -> dict:
    return {
        "memory_mb": config.MEMORY_MB,
        "nano_cpus": config.NANO_CPUS,
        "pids_limit": config.PIDS_LIMIT,
        "timeout_ms_default": config.DEFAULT_TIMEOUT_MS,
        "timeout_ms_max": config.MAX_TIMEOUT_MS,
        "max_code_bytes": config.MAX_CODE_BYTES,
        "max_input_bytes": config.MAX_INPUT_BYTES,
        "max_stdout_bytes": config.MAX_STDOUT_BYTES,
        "network": "none",
        "rootfs": "read-only",
        "user": "65534:65534",
        "mode": config.SANDBOX_MODE,
    }


def main() -> int:
    transport = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    mcp.run(transport)     # stdio | sse | streamable-http
    return 0


if __name__ == "__main__":
    sys.exit(main())
