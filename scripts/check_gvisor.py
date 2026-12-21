"""检查 gVisor(runsc) 是否可用，并给出下一步命令。

    python scripts/check_gvisor.py

设计原则：**没测过的东西不写成数据**。这个脚本只负责回答「本机能不能测」，
不能测就把缺什么、怎么补打印出来。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

import docker  # noqa: E402


def main() -> int:
    try:
        client = docker.from_env(timeout=10)
        info = client.info()
    except Exception as e:                      # noqa: BLE001
        print(f"✗ Docker 不可用：{e}")
        return 2

    runtimes = info.get("Runtimes") or {}
    print(f"Docker {info.get('ServerVersion')} · {info.get('OSType')}/{info.get('Architecture')}")
    print(f"已注册 runtime：{', '.join(sorted(runtimes)) or '(none)'}")

    if "runsc" not in runtimes:
        print("\n✗ 未注册 runsc，本机无法做 gVisor 对照实验。")
        print("\n补法（Docker Desktop）：")
        print("  1) 在 docker-desktop WSL 里装二进制：")
        print("     wget https://storage.googleapis.com/gvisor/releases/release/latest/x86_64/runsc")
        print("     chmod +x runsc && sudo mv runsc /usr/local/bin/")
        print("  2) Docker Desktop → Settings → Docker Engine，在 daemon.json 里加：")
        print('     "runtimes": { "runsc": { "path": "/usr/local/bin/runsc" } }')
        print("  3) Apply & Restart，然后重跑本脚本")
        print("\n装好之后：")
        print('  $env:SANDBOX_RUNTIME = "runsc"')
        print("  python -m pytest tests\\test_escape.py -v     # 同一套用例，换个 runtime 再跑")
        print("  python scripts/bench_pool.py 10 24           # 顺便拿到性能代价")
        return 1

    print("\n✓ 已注册 runsc，可以直接对照：")
    print('  $env:SANDBOX_RUNTIME = "runsc"')
    print("  python -m pytest tests\\test_escape.py -v")
    return 0


if __name__ == "__main__":
    sys.exit(main())
