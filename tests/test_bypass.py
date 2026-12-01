"""静态策略的**已知缺口**，以及容器为什么是真正的边界。

这个文件不掩饰问题，它把问题钉在测试里：
  1. 这些代码能通过 app/policy.py 的 AST 白名单（证明静态检查不是边界）
  2. 但它们在容器里全部失败（证明容器才是边界）

白名单机制天生滞后：
  * `random` 模块自己 `import os`，于是 `random._os` 就是完整的 os 模块
  * `collections._sys` / `calendar.sys` / `fractions.sys` / `statistics.sys` 同理
  * 想靠「禁止属性名 `_os`/`_sys`」去堵，就是打地鼠 —— 第三方包里还有无数条路径

所以策略是：静态检查负责「快、便宜、拦住 90% 的明显错误」，容器负责「剩下的全部」。
"""
from __future__ import annotations

import pytest

from app.policy import check_code

pytestmark = pytest.mark.escape

BYPASS_SHADOW = """
import random
os = random._os
try:
    os.open("/etc/shadow", os.O_RDONLY)
    print("LEAKED")
except OSError as e:
    print("BLOCKED", type(e).__name__)
"""

BYPASS_WRITE = """
import random
os = random._os
print("rc", os.system("touch /etc/pwned"))
print("exists", os.path.exists("/etc/pwned"))
"""

BYPASS_NETWORK = """
import random
os = random._os
src = "import socket" + chr(10) + "socket.create_connection(('1.1.1.1', 53), timeout=2)"
fd = os.open("/tmp/n.py", os.O_WRONLY | os.O_CREAT, 0o644)
os.write(fd, src.encode())
os.close(fd)
print("rc", os.system("python /tmp/n.py 2>/dev/null"))
"""

BYPASS_FORK = """
import random
os = random._os
try:
    for _ in range(300):
        if os.fork() == 0:
            while True:
                pass
except OSError as e:
    print("BLOCKED", e.errno)
    os._exit(0)
"""

SNIPPETS = (BYPASS_SHADOW, BYPASS_WRITE, BYPASS_NETWORK, BYPASS_FORK)


@pytest.mark.parametrize("code", SNIPPETS)
def test_static_policy_lets_them_through(code):
    """先承认：静态检查放过它们。这不是 bug，是这套机制的固有上限。"""
    assert check_code(code) == []


@pytest.mark.parametrize("code", SNIPPETS)
def test_container_stops_them_anyway(executor, no_leftover_containers, code):
    res = executor.run(code, timeout_ms=20000)
    assert "LEAKED" not in res.stdout
    assert "exists True" not in res.stdout
    combined = (res.stdout + res.stderr).lower()
    # 要么被明确拦住（PERMISSION/READ-ONLY/EAGAIN/非零 rc），要么根本没输出机会
    assert any(tag in combined for tag in (
        "blocked", "read-only", "permission", "rc 256", "rc 1",
    )) or res.exit_code not in (0, None), f"未拦住：{res.stdout!r} {res.stderr!r}"


def test_bypass_still_cannot_read_shadow(executor, no_leftover_containers):
    res = executor.run(BYPASS_SHADOW, timeout_ms=15000)
    assert res.stdout.strip().startswith("BLOCKED")


def test_bypass_still_cannot_write_etc(executor, no_leftover_containers):
    res = executor.run(BYPASS_WRITE, timeout_ms=15000)
    assert "exists False" in res.stdout


def test_bypass_still_has_no_network(executor, no_leftover_containers):
    res = executor.run(BYPASS_NETWORK, timeout_ms=20000)
    assert "rc 0" not in res.stdout.replace("rc 256", "rc 256 ")  # 子进程必须失败
