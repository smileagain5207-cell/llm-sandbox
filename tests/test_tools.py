"""工具层用例：schema 契约 + 分派 + 真实执行（不涉及任何 LLM）。"""
from __future__ import annotations

import pytest

from app.tools import OPENAI_TOOL, TOOL_NAME, dispatch, execute_python

pytestmark = pytest.mark.escape


def test_schema_shape():
    assert OPENAI_TOOL["type"] == "function"
    fn = OPENAI_TOOL["function"]
    assert fn["name"] == TOOL_NAME
    assert fn["parameters"]["required"] == ["code"]
    props = fn["parameters"]["properties"]
    assert set(props) == {"code", "data", "timeout_ms"}
    assert props["timeout_ms"]["maximum"] == 30000


def test_dispatch_unknown_tool():
    assert "error" in dispatch("delete_everything", {})


def test_dispatch_runs_code(executor):
    from app.service import service
    service._executor = executor
    out = dispatch("execute_python", {
        "code": "import json\nprint(json.dumps({'n': len(DATA)}))",
        "data": [1, 2, 3],
    })
    assert out["exit_code"] == 0
    assert out["result"] == {"n": 3}


def test_dispatch_ignores_unknown_arguments(executor):
    """模型常多塞个 thought/explanation 字段：不能把 TypeError 丢给 agent。"""
    from app.service import service
    service._executor = executor
    out = dispatch("execute_python", {
        "code": "print(1)",
        "thought": "先算一下",
        "explanation": "...",
    })
    assert out["exit_code"] == 0
    assert out["ignored_arguments"] == ["explanation", "thought"]


def test_tool_reports_policy_violations(executor):
    from app.service import service
    service._executor = executor
    out = execute_python("import socket\nsocket.create_connection(('1.1.1.1', 53))")
    assert out["exit_code"] is None
    assert out["duration_ms"] == 0
    assert out["result"]["violations"][0]["rule"] == "import"


def test_tool_surfaces_timeout(executor):
    from app.service import service
    service._executor = executor
    out = execute_python("while True:\n    pass", timeout_ms=1200, tenant_id="tooltest")
    assert out["timed_out"] is True
