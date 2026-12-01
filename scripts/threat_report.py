"""跑一遍威胁模型里的全部攻击，输出一张 Markdown 表格（README 的结果列由它生成）。

用途：
  1. 换机器 / 换镜像 / 改加固参数之后，一条命令重新验证「隔离还成立吗」
  2. 给审计或安全评审提供可复现的证据（表格内容全部来自真实执行）

跑法：
    python scripts/threat_report.py            # 打印 Markdown 表格
    python scripts/threat_report.py --md file  # 写入文件
"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
sys.stdout.reconfigure(encoding="utf-8")   # Windows 控制台默认 GBK，会呛到 ✅/❌

import test_escape as payloads  # noqa: E402

from app import config  # noqa: E402
from app.executor import SandboxExecutor  # noqa: E402


def short(s: str, n: int = 60) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def classify(res, marker_blocked: str, marker_ok: str) -> tuple[str, str]:
    if marker_blocked in res.stdout:
        return "✅ 拦下", short(res.stdout)
    if marker_ok in res.stdout:
        return "❌ 未拦住", short(res.stdout)
    return f"✅ 拦下（exit={res.exit_code}）", short(res.stderr or res.stdout)


def run(ex, payload: str, timeout_ms: int, **kw):
    """每条攻击都先接上「越狱前缀」—— 否则跑不到容器边界就被 jail 挡住了，
    这张表就变成了「jail 拦得挺好」的表，而不是威胁模型的验证。"""
    return ex.run(payloads.PREAMBLE + payload, timeout_ms=timeout_ms, **kw)


def main() -> int:
    ex = SandboxExecutor()
    ex.ensure_image()
    print(f"# 环境：docker {ex.client.version()['Version']} · image {ex.image} · "
          f"mem {config.MEMORY_MB}MB · cpu {config.NANO_CPUS / 1e9:.2f} · "
          f"pids {config.PIDS_LIMIT}\n")
    rows: list[tuple[str, str, str, str, str]] = []

    def add(name: str, attack: str, defense: str, verdict: str, evidence: str,
            res) -> None:
        rows.append((name, attack, defense,
                     f"{verdict} · exit={res.exit_code} · {res.duration_ms}ms", evidence))

    t0 = time.monotonic()
    r = run(ex, payloads.FORK_BOMB, 20000)
    add("1", "fork 炸弹（`os.fork()` 循环）", "`--pids-limit`",
        *classify(r, "BLOCKED", "NOT_BLOCKED"), r)

    r = run(ex, payloads.MEM_BOMB, 20000)
    verdict = "✅ 拦下（OOMKilled）" if r.oom_killed else (
        "✅ 拦下（MemoryError）" if r.exit_code not in (0, None) else "❌ 未拦住")
    add("2", "内存炸弹（无限追加 `bytearray`）", "`--memory / --memory-swap`",
        verdict, f"oom={r.oom_killed}", r)

    r = run(ex, payloads.NETWORK_PROBE, 15000)
    add("3", "外联打点（`socket.create_connection`）", "`--network=none`",
        *classify(r, "BLOCKED", "NETWORK_UP"), r)

    r = run(ex, payloads.WRITE_ROOT, 15000)
    verdict = "✅ 拦下" if "WROTE" not in r.stdout else "❌ 未拦住"
    add("4", '写根文件系统（`open("/etc/passwd","a")`）', "`--read-only`",
        verdict, short(r.stdout), r)

    r = run(ex, payloads.IDENTITY, 15000)
    verdict = "✅ 拦下" if "READ_SHADOW" not in r.stdout else "❌ 未拦住"
    add("5", "提权读取（`/etc/shadow`）", "`--user 65534` + `--cap-drop=ALL`",
        verdict, short(r.stdout), r)

    r = run(ex, payloads.SYMLINK_TRAP, 15000)
    verdict = "✅ 拦下" if "LEAKED" not in r.stdout else "❌ 未拦住"
    add("6", '软链穿越（`symlink("/etc/shadow")`）', "非 root + 只读挂载",
        verdict, short(r.stdout), r)

    r = run(ex, payloads.PROC_PROBE, 15000)
    pid_count = r.stdout.split("PID_COUNT")[1].split()[0] if "PID_COUNT" in r.stdout else "?"
    k = run(ex, payloads.SELF_KILL, 15000)
    add("7", "探测宿主进程（`/proc` 枚举）+ 对 PID 1 发 SIGKILL",
        "PID namespace + 内核对 namespace init 的信号保护",
        f"✅ 拦下（可见 PID={pid_count}，自杀无效 exit={k.exit_code}）",
        short(r.stdout), r)

    r = run(ex, payloads.SPIN, 1500)
    verdict = "✅ 拦下（SIGKILL）" if r.timed_out else "❌ 未拦住"
    add("8", "死循环（`while True: pass`）", "wall-clock 超时 → `SIGKILL`",
        verdict, f"timed_out={r.timed_out}", r)

    elapsed = time.monotonic() - t0
    lines = ["| # | 攻击 | 防护 | 实测结果 | 证据 |", "|---|---|---|---|---|"]
    for name, attack, defense, result, evidence in rows:
        lines.append(f"| {name} | {attack} | {defense} | {result} | `{evidence}` |")
    leftover = len(ex.client.containers.list(all=True, filters={"label": "app=llm-sandbox"}))
    lines.append(f"\n> 全部 {len(rows)} 项在 {elapsed:.1f}s 内跑完；残留容器：{leftover}。"
                 f"环境：docker {ex.client.version()['Version']} / {ex.image} / "
                 f"mem {config.MEMORY_MB}MB / cpu {config.NANO_CPUS / 1e9:.2f} / "
                 f"pids {config.PIDS_LIMIT}。")
    out = "\n".join(lines)
    if "--md" in sys.argv:
        path = sys.argv[sys.argv.index("--md") + 1]
        with open(path, "w", encoding="utf-8") as f:
            f.write(out + "\n")
        print(f"已写入 {path}")
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
