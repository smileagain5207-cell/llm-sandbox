"""冷路径 vs 预热池：顺序延迟 + 并发吞吐。

    python scripts/bench_pool.py               # 默认 12 次顺序 + 50 次并发
    python scripts/bench_pool.py 20 100        # 自定义次数

重点看两个数：
  * 顺序 p50 —— 池化把 create+start（~320ms）移出关键路径后剩多少
  * 50 并发成功率 —— 池子不够大时会不会排队/失败（会，这才是真话）
"""
from __future__ import annotations

import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from app.executor import SandboxExecutor  # noqa: E402
from app.pool import PooledExecutor  # noqa: E402

CODE = "import json\nprint(json.dumps({'ok': True}))"
SEQ = int(sys.argv[1]) if len(sys.argv) > 1 else 12
CONC = int(sys.argv[2]) if len(sys.argv) > 2 else 50


def seq_bench(ex, n: int, label: str) -> dict:
    samples: list[int] = []
    for _ in range(n):
        t0 = time.perf_counter()
        res = ex.run(CODE)
        samples.append(int((time.perf_counter() - t0) * 1000))
        assert res.exit_code == 0, res.stderr
    s = sorted(samples)
    return {"label": label, "n": n, "min": s[0], "p50": int(statistics.median(s)),
            "p95": s[int(len(s) * 0.95) - 1], "max": s[-1]}


def conc_bench(ex, total: int, workers: int, label: str) -> dict:
    def one(_):
        t0 = time.perf_counter()
        res = ex.run(CODE)
        return int((time.perf_counter() - t0) * 1000), res.exit_code

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as tp:
        out = list(tp.map(one, range(total)))
    wall = time.perf_counter() - t0
    lats = sorted(lat for lat, _ in out)
    ok = sum(1 for _, code in out if code == 0)
    return {"label": label, "total": total, "workers": workers, "ok": ok,
            "wall_s": round(wall, 2), "rps": round(total / wall, 1),
            "p50": lats[len(lats) // 2], "p95": lats[int(len(lats) * 0.95) - 1],
            "max": lats[-1]}


def main() -> int:
    print(f"镜像 {os.environ.get('SANDBOX_IMAGE', 'python:3.12-slim')} · 顺序 {SEQ} 次 · 并发 {CONC}\n")

    cold = SandboxExecutor()
    cold.ensure_image()

    print("== 顺序延迟 ==")
    rows = [seq_bench(cold, 3, "cold(预热)")]
    rows.append(seq_bench(cold, SEQ, "cold"))
    pool = PooledExecutor(size=2)
    time.sleep(1.5)                                   # 等预热线程
    rows.append(seq_bench(pool, 2, "pool(预热)"))
    rows.append(seq_bench(pool, SEQ, "pool"))
    print(f"{'模式':<12} {'n':>3} {'min':>6} {'p50':>6} {'p95':>6} {'max':>6}")
    for r in rows:
        print(f"{r['label']:<12} {r['n']:>3} {r['min']:>6} {r['p50']:>6} "
              f"{r['p95']:>6} {r['max']:>6}   (ms)")
    print(f"\n池化命中/未命中：{pool.stats()}")

    print(f"\n== {CONC} 并发 ==")
    conc_rows = [conc_bench(cold, CONC, 16, "cold"),
                 conc_bench(pool, CONC, 16, "pool(2)")]
    big = PooledExecutor(size=8)
    time.sleep(2.0)
    conc_rows.append(conc_bench(big, CONC, 16, "pool(8)"))
    print(f"{'模式':<10} {'成功':>7} {'墙钟':>7} {'RPS':>6} {'p50':>6} {'p95':>6} {'max':>6}")
    for r in conc_rows:
        print(f"{r['label']:<10} {r['ok']:>3}/{r['total']:<3} {r['wall_s']:>6}s "
              f"{r['rps']:>6} {r['p50']:>6} {r['p95']:>6} {r['max']:>6}   (ms)")

    pool.close()
    big.close()
    time.sleep(1.0)
    leftover = len(cold.client.containers.list(all=True, filters={"label": "app=llm-sandbox"}))
    print(f"\n残留容器：{leftover}（池子的 hold 容器也算在内）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
