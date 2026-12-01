"""静态策略（第一道防线）的单测。不需要 Docker，任何环境都能跑。"""
from __future__ import annotations

import pytest

from app.policy import check_code


def rules(code: str) -> set[str]:
    return {v.rule for v in check_code(code)}


@pytest.mark.parametrize("code", [
    "import os",
    "import os.path",
    "from socket import socket",
    "import subprocess",
    "import sys",
])
def test_blocks_dangerous_imports(code):
    assert "import" in rules(code)


def test_blocks_eval_exec_open():
    assert rules("eval('1+1')") == {"builtin"}
    assert rules("exec('x=1')") == {"builtin"}
    assert rules("open('/etc/passwd').read()") == {"builtin"}
    assert rules("__import__('os')") == {"builtin"}


def test_blocks_magic_attributes():
    assert "attribute" in rules("x = ().__class__.__bases__")
    assert "name" in rules("print(__builtins__)")


def test_syntax_error_is_a_violation():
    assert rules("def f(:") == {"syntax"}


@pytest.mark.parametrize("code", [
    "import json, math\nprint(json.dumps({'a': sum([1, 2])}))",
    "from statistics import mean\nprint(mean([1, 2, 3]))",
    "import pandas as pd\nprint(len(pd.DataFrame({'a': [1]})))",
    "total = sum(row['amount'] for row in DATA['rows'])\nprint(total)",
])
def test_allows_computation(code):
    assert check_code(code) == []


def test_violation_carries_line_number():
    v = check_code("x = 1\ny = 2\nimport os\n")[0]
    assert v.line == 3
    assert v.as_dict()["rule"] == "import"
