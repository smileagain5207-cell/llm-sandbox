"""MCP 集成用例：真的把 server 当子进程起来，走完整 MCP 握手 + tools/call。

这比「单元测试 handler」有意义得多 —— 它验证的是协议层能通，
也就是 Claude Desktop / Cursor / Pi 挂上去之后真的能用。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

pytestmark = pytest.mark.escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run_mcp_roundtrip() -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server", "stdio"],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": ROOT, "PYTHONIOENCODING": "utf-8"},
    )

    async def flow() -> dict:
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            init = await session.initialize()
            tools = await session.list_tools()
            names = sorted(t.name for t in tools.tools)

            call = await session.call_tool("execute_python", {
                "code": "import json\ntotal = sum(r['amount'] for r in DATA['rows'])\n"
                        "print(json.dumps({'total': total}))",
                "data": {"rows": [{"amount": 10}, {"amount": 5}]},
            })
            limits = await session.call_tool("sandbox_limits", {})
            return {
                "protocol": init.protocol_version,
                "names": names,
                "call": call,
                "limits": limits,
            }

    return asyncio.run(flow())


def _payload_text(result) -> str:
    for block in result.content:
        text = getattr(block, "text", None)
        if text:
            return text
    return ""


@pytest.fixture(scope="module")
def roundtrip(executor):
    return _run_mcp_roundtrip()


def test_server_exposes_both_tools(roundtrip):
    assert roundtrip["names"] == ["execute_python", "sandbox_limits"]


def test_execute_tool_returns_sandbox_result(roundtrip):
    result = roundtrip["call"]
    assert not getattr(result, "isError", False), _payload_text(result)
    payload = json.loads(_payload_text(result))
    assert payload["exit_code"] == 0
    assert payload["result"] == {"total": 15}


def test_limits_tool(roundtrip):
    payload = json.loads(_payload_text(roundtrip["limits"]))
    assert payload["network"] == "none"
    assert payload["rootfs"] == "read-only"
    assert payload["user"] == "65534:65534"
