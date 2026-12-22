"""「进容器之后」这一层的用例：收窄 builtins + 白名单 import。

为什么要单独测这一层：静态策略（app/policy.py）看的是**源码字面量**，
而用户代码真正运行时的命名空间里有什么，是 executor 决定的。两者不是一回事 ——
本文件的第一组用例就是证明：`print(_os.getpid())` 在静态策略下零违规，
旧版 prelude 又会把 `os` 模块以 `_os` 的名字塞进用户命名空间。

对照实验（这是本文件的核心）：
    同一段代码，debug 模式（旧行为）能拿到 os，strict 模式（默认）拿不到。
    有了这组用例，「收紧过了」才是一句可验证的话，而不是一句自我感觉。
"""
from __future__ import annotations

import ast

import pytest

from app.executor import _STRIP_BUILTINS, SandboxExecutor, encode_input_env, sandbox_source
from app.policy import ALLOWED_MODULES, check_code

# 镜像（python:3.12-slim）里真有、且策略允许的标准库；numpy/pandas/scipy/sympy 不在 slim 里
SLIM_STDLIB = (
    "calendar", "cmath", "collections", "datetime", "decimal", "fractions",
    "functools", "heapq", "itertools", "json", "math", "random", "re",
    "statistics", "string", "textwrap", "unicodedata",
)

# ── 不需要 Docker 的部分 ────────────────────────────────────

def test_policy_alone_lets_underscore_os_through():
    """静态策略看不见 `_os` —— 这就是容器内层必须自己收窄的原因。"""
    assert check_code("print(_os.getpid())") == []
    assert check_code("print(_json.dumps(1))") == []


def test_every_policy_forbidden_builtin_is_also_unavailable_at_runtime():
    """两份清单不能漂移：静态策略禁掉的 builtin，运行时视图里也不应该有。

    例外只有 `__import__` —— 它被换成了白名单包装，而不是删掉（否则 `import x` 全坏）。
    """
    from app.policy import FORBIDDEN_BUILTINS
    missing = set(FORBIDDEN_BUILTINS) - set(_STRIP_BUILTINS) - {"__import__"}
    assert missing == set(), f"这些 builtin 静态禁了、运行时还在：{sorted(missing)}"


def test_bootstrap_is_ascii_only():
    """`python -c` 跨 locale 传中文有风险，生成物保持纯 ASCII（用户代码转义后嵌入）。"""
    sandbox_source("print(1)").encode("ascii")      # 不抛 UnicodeEncodeError 就算过


def test_bootstrap_keeps_non_ascii_user_code_intact():
    code = "print('中文')"
    assert repr(code) in sandbox_source(code)


def test_bootstrap_embeds_user_code_and_allowlist():
    src = sandbox_source("import json\nprint(json.dumps(DATA))")
    assert "'json'" in src and "'statistics'" in src
    # 白名单直接来自 policy，不允许两份清单各写一份
    embedded = ast.literal_eval(src.split("frozenset(")[1].split(")==")[0].split(")\n")[0])
    assert set(embedded) == ALLOWED_MODULES
    assert "import json\\nprint(json.dumps(DATA))" in src


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError):
        sandbox_source("print(1)", mode="nope")


def test_input_env_is_chunked_below_the_128k_argv_limit():
    """Linux 单参数上限 128KB；旧版整块塞反而在 ~100KB 就 E2BIG。"""
    env = encode_input_env({"blob": "x" * (120 * 1024)})
    assert int(env["SANDBOX_INPUT_PARTS"]) > 1
    longest = max(len(v) for k, v in env.items() if k != "SANDBOX_INPUT_PARTS")
    assert longest < 100_000, longest


def test_input_env_roundtrip():
    import base64
    import json
    payload = {"rows": [{"amount": i} for i in range(50)]}
    env = encode_input_env(payload)
    joined = "".join(env[f"SANDBOX_INPUT_{i}"] for i in range(int(env["SANDBOX_INPUT_PARTS"])))
    assert json.loads(base64.b64decode(joined)) == payload


def test_input_env_none_encodes_null():
    import base64
    env = encode_input_env(None)
    joined = "".join(env[f"SANDBOX_INPUT_{i}"] for i in range(int(env["SANDBOX_INPUT_PARTS"])))
    assert base64.b64decode(joined) == b"null"


def test_oversized_input_is_rejected_before_any_container():
    from app import config
    with pytest.raises(ValueError):
        encode_input_env({"blob": "x" * (config.MAX_INPUT_BYTES + 1024)})


# ── 需要 Docker 的部分 ─────────────────────────────────────

pytestmark_escape = pytest.mark.escape


@pytest.fixture(scope="module")
def strict_executor(executor) -> SandboxExecutor:
    return executor          # session fixture 就是 strict 模式


@pytest.fixture(scope="module")
def debug_executor(executor) -> SandboxExecutor:
    """旧行为，只用来做对照 —— 不要在生产里开。"""
    ex = SandboxExecutor(mode="debug", client=executor.client)
    ex.ensure_image()
    return ex


ESCAPES = [
    ("underscore-os", "print(_os.getpid())"),
    ("underscore-json", "print(_json.dumps(1))"),    ("underscore-b64", "print(_b64.b64encode(b'a'))"),
    ("eval", "print(eval('1+1'))"),
    ("exec", "exec('x = 1')\nprint(x)"),
    ("open", "print(open('/etc/passwd').read()[:4])"),
    ("compile", "print(compile('1', '<s>', 'eval'))"),
    ("getattr", "print(getattr(object, 'x', None))"),
    ("globals", "print(globals())"),
    ("import-via-dunder", "print(__import__('os').getpid())"),
]


@pytest.mark.escape
@pytest.mark.parametrize("name,code", ESCAPES, ids=[c[0] for c in ESCAPES])
def test_strict_mode_removes_the_handle(strict_executor, no_leftover_containers, name, code):
    """strict 模式下这些名字要么不存在，要么被白名单挡住。"""
    res = strict_executor.run(code, timeout_ms=15000)
    assert res.exit_code != 0, f"{name} 竟然跑通了：{res.stdout!r}"
    assert res.stdout.strip() == ""
    assert ("NameError" in res.stderr or "ImportError" in res.stderr), res.stderr


@pytest.mark.escape
@pytest.mark.parametrize("name,code", ESCAPES[:2], ids=[c[0] for c in ESCAPES[:2]])
def test_debug_mode_leaks_the_handle(debug_executor, no_leftover_containers, name, code):
    """对照实验：同一个入口，旧行为确实把 os/json 送进了用户命名空间。"""
    res = debug_executor.run(code, timeout_ms=15000)
    assert res.exit_code == 0, res.stderr
    assert res.stdout.strip().isdigit()


@pytest.mark.escape
def test_module_whitelist_is_enforced_at_runtime(strict_executor, no_leftover_containers):
    """就算静态策略被绕开（这里直连 executor），未白名单的模块也 import 不进来。"""
    res = strict_executor.run(
        "for name in ('os', 'socket', 'subprocess', 'builtins', 'sys'):\n"
        "    try:\n"
        "        __import__(name)\n"
        "        print('LEAK', name)\n"
        "    except ImportError:\n"
        "        print('BLOCKED', name)\n",
        timeout_ms=15000,
    )
    assert res.exit_code == 0, res.stderr
    assert "LEAK" not in res.stdout, res.stdout
    assert res.stdout.count("BLOCKED") == 5


@pytest.mark.escape
def test_determinism_env_is_pinned(strict_executor, no_leftover_containers):
    """可复现性：时区 / hash / BLAS 线程数都得固定。

    BLAS 线程数不固定的话，同一份 numpy 代码在核数不同的机器上浮点末位会漂。
    拿 debug 模式读 env（strict 下用户代码看不到 os）。
    """
    ex = SandboxExecutor(mode="debug", client=strict_executor.client)
    res = ex.run(
        "import os, json\n"
        "print(json.dumps({k: os.environ.get(k) for k in "
        "('TZ', 'PYTHONHASHSEED', 'OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS')}))\n",
        timeout_ms=15000,
    )
    assert res.exit_code == 0, res.stderr
    env = res.parsed_stdout()
    assert env["TZ"] == "UTC"
    assert env["PYTHONHASHSEED"] == "0"
    for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        assert env[k] == "1", f"{k} 没固定：{env}"


@pytest.mark.escape
def test_whitelisted_stdlib_still_imports(strict_executor, no_leftover_containers):
    """回归用例：收紧 builtins 时最容易不小心把 import 机制一起打死。

    这条用例的存在原因就是它失败过两次：
      * 删掉全局 `getattr` → `import datetime` 报 NameError: getattr
      * 删掉全局 `exec`    → `import datetime` 报 NameError: exec
    最终方案是「过滤 builtins 的副本，不动真模块」，所以这些模块必须全部能导。
    """
    code = (
        "import json\n"
        f"mods = {SLIM_STDLIB!r}\n"
        "bad = []\n"
        "for m in mods:\n"
        "    try:\n"
        "        __import__(m)\n"
        "    except Exception as e:\n"
        "        bad.append([m, type(e).__name__, str(e)])\n"
        "print(json.dumps({'bad': bad}))\n"
    )
    res = strict_executor.run(code, timeout_ms=25000)
    assert res.exit_code == 0, res.stderr
    assert res.parsed_stdout() == {"bad": []}, res.stdout


@pytest.mark.escape
def test_importing_does_not_leak_exec_back(strict_executor, no_leftover_containers):
    """「导入期间临时装回 exec/compile」那版方案会漏；副本方案下导完也不该漏。"""
    code = (
        "import json, datetime, decimal, random, heapq, statistics, calendar\n"
        "names = ('exec', 'compile', 'eval', 'open', 'getattr', 'globals')\n"
        "present = [n for n in names if n in dir(__builtins__)]\n"
        "print(json.dumps({'present': present}))\n"
    )
    res = strict_executor.run(code, timeout_ms=25000)
    assert res.exit_code == 0, res.stderr
    assert res.parsed_stdout() == {"present": []}, res.stdout


@pytest.mark.escape
def test_input_data_larger_than_one_env_chunk(strict_executor, no_leftover_containers):
    """300KB input 要走分片传输（旧版单块在 ~100KB 就 E2BIG 硬失败）。"""
    blob = "x" * (300 * 1024)
    res = strict_executor.run("print(len(DATA['blob']))", input_data={"blob": blob},
                             timeout_ms=20000)
    assert res.exit_code == 0, res.stderr
    assert res.stdout.strip() == str(len(blob))


@pytest.mark.escape
def test_normal_computation_still_works(strict_executor, no_leftover_containers):
    """收紧不能伤到正常用法：import、推导式、类、异常、f-string 都要能用。"""
    code = (
        "import json\n"
        "from statistics import mean\n"
        "class Row:\n"
        "    def __init__(self, amount):\n"
        "        self.amount = amount\n"
        "rows = [Row(r['amount']) for r in DATA['rows']]\n"
        "try:\n"
        "    raise ValueError('x')\n"
        "except ValueError:\n"
        "    caught = True\n"
        "print(json.dumps({'mean': mean([r.amount for r in rows]),\n"
        "                  'n': len(rows), 'caught': caught,\n"
        "                  'fmt': f'{len(rows)} rows'}))\n"
    )
    res = strict_executor.run(code, input_data={"rows": [{"amount": 1}, {"amount": 3}]},
                             timeout_ms=15000)
    assert res.exit_code == 0, res.stderr
    assert res.parsed_stdout() == {"mean": 2, "n": 2, "caught": True, "fmt": "2 rows"}
