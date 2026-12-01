"""冷启动 / 吞吐基线。

repo 里最重要的一组数字不是"能跑多快"，而是"每次执行要付多少固定成本" ——
它决定了这个方案在真实链路里可不可接受（LLM 生成代码本身就要 2–5 s，
执行层如果再加 3 s，用户会感知；加 450 ms 就不会）。

跑法：
    python scripts/bench.py            # 默认 10 次
    python scripts/bench.py 30
"""
from __future__ import annotations

import os
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from app.executor import SandboxExecutor  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 10
CODE = "import json\nprint(json.dumps({'ok': True}))"


def main() -> int:
    ex = SandboxExecutor()
    ex.ensure_image()
    warm = ex.run("print(1)")                       # 预热：让镜像层进页缓存
    print(f"预热一次：{warm.duration_ms}ms（exit={warm.exit_code}）\n")

    samples: list[int] = []
    for i in range(N):
        t0 = time.monotonic()
        res = ex.run(CODE)
        ms = int((time.monotonic() - t0) * 1000)
        assert res.exit_code == 0, res.stderr
        samples.append(ms)
        print(f"  #{i + 1:<3} {ms:>5} ms")

    samples_sorted = sorted(samples)
    print(f"\n执行 {N} 次 · 镜像 {ex.image}")
    print(f"  min   {samples_sorted[0]:>5} ms")
    print(f"  p50   {int(statistics.median(samples)):>5} ms")
    print(f"  p95   {samples_sorted[int(len(samples) * 0.95) - 1]:>5} ms")
    print(f"  max   {samples_sorted[-1]:>5} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
