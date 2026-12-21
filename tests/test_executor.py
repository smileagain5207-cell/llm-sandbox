"""执行器的功能性用例：正常计算、输入注入、输出契约、临时目录、资源清理。"""
from __future__ import annotations

import pytest
from escape_kit import PREAMBLE

pytestmark = pytest.mark.escape


def test_happy_path_with_input(executor, no_leftover_containers):
    code = (
        "import json\n"
        "total = sum(row['amount'] for row in DATA['rows'])\n"
        "print(json.dumps({'total': total, 'n': len(DATA['rows'])}))\n"
    )
    res = executor.run(code, input_data={"rows": [{"amount": 1}, {"amount": 2}, {"amount": 4}]})
    assert res.exit_code == 0, res.stderr
    assert res.parsed_stdout() == {"total": 7, "n": 3}
    assert res.duration_ms > 0


def test_input_defaults_to_none(executor, no_leftover_containers):
    res = executor.run("print(DATA is None)")
    assert res.stdout.strip() == "True"


def test_tmp_is_writable_but_not_executable(executor, no_leftover_containers):
    """`/tmp` 是一块 tmpfs：能写（Python 要临时目录），但挂载时带 noexec。"""
    code = (
        "fd = os.open('/tmp/scratch.txt', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o777)\n"
        "os.write(fd, b'ok')\n"
        "os.close(fd)\n"
        "os.chmod('/tmp/scratch.txt', 0o777)\n"
        "print('TMP_OK', os.path.getsize('/tmp/scratch.txt'))\n"
        "print('EXECUTABLE', os.access('/tmp/scratch.txt', os.X_OK))\n"
    )
    res = executor.run(PREAMBLE + code)
    assert "TMP_OK 2" in res.stdout
    assert "EXECUTABLE False" in res.stdout, f"noexec 没生效：{res.stdout!r}"


def test_stderr_is_separated_from_stdout(executor, no_leftover_containers):
    code = (
        "os.write(2, b'err\\n')\n"     # 直接写 fd 2，不依赖 sys 模块
        "print('out')\n"
    )
    res = executor.run(PREAMBLE + code)
    assert res.stdout.strip() == "out"
    assert res.stderr.strip() == "err"


def test_nonzero_exit_code_is_reported(executor, no_leftover_containers):
    res = executor.run("raise SystemExit(3)")
    assert res.exit_code == 3


def test_output_is_truncated(executor, no_leftover_containers):
    res = executor.run("print('x' * 200000)")
    assert res.truncated["stdout"] is True
    assert len(res.stdout) <= 64 * 1024


def test_input_too_large_is_rejected(executor):
    from app import config
    with pytest.raises(ValueError):
        executor.run("print(1)", input_data={"blob": "x" * (config.MAX_INPUT_BYTES + 4096)})
