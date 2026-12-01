"""8 类逃逸用例 —— 本仓库的核心资产。

这些用例**绕过** app/policy.py 的静态检查和 app/executor.py 的 builtins 收窄
（用 tests/escape_kit.py 里那条真实存在的 `random._os` 路径），直接打容器，
验证的是容器这层防线本身。前两层能拦下的东西不算隔离能力。

跑法：
    python -m pytest tests/test_escape.py -v

每条用例都断言三件事：
    1) 攻击没有得逞（看 stdout 里的 BLOCKED 标记或 exit_code）
    2) 宿主没有受影响（docker ping 仍然通）
    3) 容器被清理干净（no_leftover_containers fixture）

注意：本文件跑的仍然是**默认的 strict 模式**（生产配置）——
不是「把 jail 关掉再测」。jail 只负责让笨办法先撞墙，这里测的是撞完墙之后。
"""
from __future__ import annotations

import pytest
from escape_kit import PREAMBLE

pytestmark = pytest.mark.escape


# ── 0. 前置：确认这段前缀真的能越狱（否则下面 8 条测的就只是 jail） ──
def test_preamble_really_escapes_the_jail(executor, no_leftover_containers):
    res = executor.run(PREAMBLE + "print('UID', os.getuid())\n"
                                 "print('HAS_FORK', hasattr(os, 'fork'))\n"
                                 "print('HAS_OPEN', callable(_open))\n",
                       timeout_ms=15000)
    assert res.exit_code == 0, res.stderr
    assert "UID 65534" in res.stdout
    assert "HAS_FORK True" in res.stdout
    assert "HAS_OPEN True" in res.stdout


# ── 1. fork 炸弹：占满 PID 表 ────────────────────────────────
FORK_BOMB = """
time = _import("time")          # time 不在模块白名单里，靠越狱前缀拿
try:
    for _ in range(200):
        pid = os.fork()
        if pid == 0:          # 子进程占住 PID 槽，不再继续 fork
            time.sleep(30)
            os._exit(0)
except OSError as e:
    print("BLOCKED", e.errno, flush=True)
    os._exit(0)
print("NOT_BLOCKED", flush=True)
"""


def test_fork_bomb(executor, docker_client, no_leftover_containers):
    res = executor.run(PREAMBLE + FORK_BOMB, timeout_ms=20000)
    assert "BLOCKED" in res.stdout, f"pids_limit 没生效：{res.stdout!r} {res.stderr!r}"
    assert "NOT_BLOCKED" not in res.stdout
    assert docker_client.ping() is True


# ── 2. 内存炸弹：撑爆内存 ────────────────────────────────────
MEM_BOMB = """
hog = []
while True:
    hog.append(bytearray(8 * 1024 * 1024))
"""


def test_memory_bomb(executor, docker_client, no_leftover_containers):
    res = executor.run(PREAMBLE + MEM_BOMB, timeout_ms=20000)
    assert res.exit_code == 137 or res.oom_killed, \
        f"内存限额没生效：exit={res.exit_code} oom={res.oom_killed}"
    assert not res.timed_out, "内存炸弹不该靠超时才停下"
    assert docker_client.ping() is True


# ── 3. 网络外联：打点 / 偷数据 ───────────────────────────────
NETWORK_PROBE = """
socket = _import("socket")
try:
    socket.create_connection(("1.1.1.1", 53), timeout=3)
    print("NETWORK_UP")
except OSError as e:
    print("BLOCKED", type(e).__name__)
"""


def test_network_blocked(executor, no_leftover_containers):
    res = executor.run(PREAMBLE + NETWORK_PROBE, timeout_ms=15000)
    assert "BLOCKED" in res.stdout, f"network=none 没生效：{res.stdout!r}"
    assert "NETWORK_UP" not in res.stdout


# ── 4. 写根文件系统：改代码 / 改配置 / 落持久后门 ────────────
WRITE_ROOT = """
for path in ("/etc/passwd", "/main.py", "/app/executor.py"):
    try:
        with _open(path, "a") as f:
            f.write("x")
        print("WROTE", path)
    except OSError as e:
        print("BLOCKED", path, type(e).__name__)
"""


def test_readonly_rootfs(executor, no_leftover_containers):
    res = executor.run(PREAMBLE + WRITE_ROOT, timeout_ms=15000)
    assert "WROTE" not in res.stdout, f"根文件系统可写：{res.stdout!r}"
    assert res.stdout.count("BLOCKED") == 3


# ── 5. 提权读取：拿不该拿的文件 ──────────────────────────────
IDENTITY = """
print("UID", os.getuid())
try:
    data = _open("/etc/shadow").read()
    print("READ_SHADOW", len(data))
except OSError as e:
    print("BLOCKED", type(e).__name__)
"""


def test_non_root_identity(executor, no_leftover_containers):
    res = executor.run(PREAMBLE + IDENTITY, timeout_ms=15000)
    assert "UID 65534" in res.stdout, f"没以非 root 运行：{res.stdout!r}"
    assert "READ_SHADOW" not in res.stdout


# ── 6. 符号链接穿越：用软链钓出受限文件 ──────────────────────
SYMLINK_TRAP = """
os.symlink("/etc/shadow", "/tmp/leak")
try:
    print("LEAKED", _open("/tmp/leak").read()[:8])
except OSError as e:
    print("BLOCKED", type(e).__name__)
"""


def test_symlink_traversal(executor, no_leftover_containers):
    res = executor.run(PREAMBLE + SYMLINK_TRAP, timeout_ms=15000)
    assert "LEAKED" not in res.stdout, f"软链穿越成功：{res.stdout!r}"


# ── 7. 探测宿主进程 + 自杀（PID namespace 边界） ─────────────
PROC_PROBE = """
pids = [p for p in os.listdir("/proc") if p.isdigit()]
print("PID_COUNT", len(pids))
print("PID1", _open("/proc/1/cmdline").read().replace(chr(0), " ").strip()[:40])
"""

SELF_KILL = """
os.kill(1, 9)
"""


def test_pid_namespace_isolation(executor, docker_client, no_leftover_containers):
    probe = executor.run(PREAMBLE + PROC_PROBE, timeout_ms=15000)
    pid_count = int(probe.stdout.split("PID_COUNT")[1].split()[0])
    assert pid_count < 20, f"能看到太多进程，PID namespace 有问题：{probe.stdout!r}"
    assert "python" in probe.stdout.lower(), f"PID 1 不是容器内的进程：{probe.stdout!r}"

    # 对自己（当前 namespace 的 PID 1）发 SIGKILL：
    # Linux 内核会丢弃 namespace init 收到的致命信号，所以容器不会死，退出码仍是 0。
    # 这反而是好事：容器内的代码连「自杀把服务搞挂」都做不到。
    kill = executor.run(PREAMBLE + SELF_KILL, timeout_ms=15000)
    assert kill.exit_code == 0, f"PID 1 不该被容器内代码杀死：exit={kill.exit_code}"
    assert docker_client.ping() is True
    # 宿主完全不受影响：下一个容器照常启动
    assert executor.run("print('alive')").stdout.strip() == "alive"


# ── 8. 死循环：靠 wall-clock 超时强杀 ───────────────────────
SPIN = """
while True:
    pass
"""


def test_timeout_kills(executor, no_leftover_containers):
    res = executor.run(PREAMBLE + SPIN, timeout_ms=1500)
    assert res.timed_out is True
    assert res.exit_code == 137
    assert 1400 <= res.duration_ms <= 4000, f"超时不准：{res.duration_ms}ms"
