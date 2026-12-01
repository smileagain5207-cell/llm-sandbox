"""端到端 demo：真实 HTTP + 真实容器，一条命令跑完，可原样录屏。

这个故事要说的是：**模型生成代码这件事，风险不在"算错"，在"跑在哪"**。
所以 demo 的顺序是「正常任务 → 静态策略拦下明显恶意 → 容器拦下绕过静态策略的恶意」。

跑法：
    python scripts/demo.py                 # 打印到屏幕
    python scripts/demo.py --md docs/demo.md   # 同时写一份 Markdown 实录（README 引用它）
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import requests  # noqa: E402
import uvicorn  # noqa: E402

from app import config, main  # noqa: E402

TOKEN = "demo-token"
config.API_TOKEN = TOKEN

OUT: list[str] = []


def say(line: str = "") -> None:
    print(line)
    OUT.append(line)


def section(title: str) -> None:
    say()
    say(f"━━ {title} " + "━" * max(0, 62 - len(title)))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return server
        time.sleep(0.05)
    raise RuntimeError("uvicorn 没起来")


def post(base: str, payload: dict) -> requests.Response:
    return requests.post(f"{base}/v1/execute", json=payload,
                         headers={"X-API-Key": TOKEN}, timeout=60)


def show(label: str, body: dict, keys: tuple[str, ...]) -> None:
    parts = [f"{k}={body.get(k)}" for k in keys]
    say(f"  {label}: " + " · ".join(parts))


def _mcp_section() -> None:
    """MCP：把 server 当子进程起，走完 initialize / tools-list / tools-call。"""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    section("6. MCP 接入：任何支持 MCP 的 agent 挂上去就能调（--full）")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server", "stdio"],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": ROOT, "PYTHONIOENCODING": "utf-8"},
    )

    async def flow():
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            init = await session.initialize()
            tools = await session.list_tools()
            call = await session.call_tool("execute_python", {
                "code": "import json\ntotal = sum(r['amount'] for r in DATA['rows'])\n"
                        "print(json.dumps({'total': total}))",
                "data": {"rows": [{"amount": 10}, {"amount": 5}]},
            })
            return init, tools, call

    init, tools, call = asyncio.run(flow())
    names = ", ".join(t.name for t in tools.tools)
    text = next((getattr(b, "text", None) for b in call.content if getattr(b, "text", None)), "")
    payload = json.loads(text) if text else {}
    say(f"  initialize → 协议 {init.protocol_version}")
    say(f"  tools/list → {names}")
    say(f"  tools/call → exit={payload.get('exit_code')} "
        f"{payload.get('duration_ms')}ms stdout={str(payload.get('stdout', '')).strip()}")
    say("  两边都是真进程：MCP 走 stdio，执行层起的是容器，没有 mock")


def _pool_section(runs: int = 3) -> None:
    """池化：同一段代码，冷路径 vs 预热容器池。"""
    from app.executor import SandboxExecutor
    from app.pool import PooledExecutor

    section("7. 预热容器池：把 create+start 挪出关键路径（--full）")
    code = "print('ok')"
    cold = SandboxExecutor()
    cold.ensure_image()

    cold_ms = []
    for _ in range(runs):
        t0 = time.perf_counter()
        assert cold.run(code).exit_code == 0
        cold_ms.append(int((time.perf_counter() - t0) * 1000))
    say(f"  冷路径    {runs} 次：{cold_ms}  ms（均值 {sum(cold_ms) // len(cold_ms)}）")

    pool = PooledExecutor(size=2)
    time.sleep(1.5)                      # 等预热线程把容器建好
    pool.run(code)                        # 预热一次，让队列补满
    warm_ms = []
    for _ in range(runs):
        t0 = time.perf_counter()
        assert pool.run(code).exit_code == 0
        warm_ms.append(int((time.perf_counter() - t0) * 1000))
    say(f"  预热池    {runs} 次：{warm_ms}  ms（均值 {sum(warm_ms) // len(warm_ms)}）")
    say(f"  池命中：{pool.stats()}")
    say("  注意：池化只省 create+start，省不掉 python 启动那 ~300ms，所以上限就在那")
    pool.close()


def _concurrency_section(total: int = 12, workers: int = 8) -> None:
    """并发：同样是 N 次执行，冷路径 vs 池化（size=4）。"""
    from concurrent.futures import ThreadPoolExecutor

    from app.executor import SandboxExecutor
    from app.pool import PooledExecutor

    section(f"8. {total} 并发：冷路径 vs 池化（--full）")
    code = "import json\nprint(json.dumps({'ok': True}))"

    def bench(ex, runs: int) -> tuple[int, float]:
        def one(_: int) -> int:
            return ex.run(code).exit_code or 0

        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as tp:
            codes = list(tp.map(one, range(runs)))
        return sum(1 for c in codes if c == 0), time.perf_counter() - started

    cold = SandboxExecutor()
    cold.ensure_image()
    ok, wall = bench(cold, total)
    say(f"  冷路径      {ok}/{total} 成功 · 墙钟 {wall:.1f}s · {total / wall:.1f} RPS")

    pool = PooledExecutor(size=4)
    time.sleep(2.0)
    ok, wall = bench(pool, total)
    say(f"  池化(4)     {ok}/{total} 成功 · 墙钟 {wall:.1f}s · {total / wall:.1f} RPS")
    pool.close()
    say("  瓶颈不在容器创建，而在 docker daemon 的串行化：加机器比调参数有效")


def main_demo() -> int:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    start_server(port)

    # 文档里抽出来的表格：模型要算「合计金额 / 税额」，这类活语言模型自己算会错
    rows = [
        {"item": "运维服务费", "amount": 128400.0, "rate": 0.06},
        {"item": "数据治理", "amount": 96000.0, "rate": 0.06},
        {"item": "系统集成", "amount": 73500.5, "rate": 0.09},
        {"item": "培训", "amount": 12800.0, "rate": 0.03},
    ]

    say("llm-sandbox · 让 AI 生成的代码「能跑但不许乱跑」")
    say(f"镜像 {config.SANDBOX_IMAGE} · mem {config.MEMORY_MB}MB · "
        f"cpu {config.NANO_CPUS / 1e9:.2f} · pids {config.PIDS_LIMIT} · "
        f"timeout {config.DEFAULT_TIMEOUT_MS}ms")

    # ── 0. 健康检查 ──────────────────────────────────────────
    section("0. 服务自检")
    health = requests.get(f"{base}/healthz", timeout=10).json()
    say(f"  GET /healthz → {json.dumps(health, ensure_ascii=False)}")

    # ── 1. 正常任务：模型生成代码，沙箱里算 ──────────────────
    section("1. 正常任务：合同金额与税额合计（模型生成的代码）")
    code = (
        "import json\n"
        "rows = DATA['rows']\n"
        "total = sum(r['amount'] for r in rows)\n"
        "tax = sum(r['amount'] * r['rate'] for r in rows)\n"
        "print(json.dumps({'total': round(total, 2), 'tax': round(tax, 2),\n"
        "                  'with_tax': round(total + tax, 2)}))\n"
    )
    say("  生成的代码：")
    for line in code.strip().splitlines():
        say(f"    │ {line}")
    r = post(base, {"tenant_id": "demo", "code": code, "input": {"rows": rows}})
    body = r.json()
    say(f"  → HTTP {r.status_code} · {body['duration_ms']}ms · exit={body['exit_code']}")
    say(f"  → 结果 {json.dumps(body['result'], ensure_ascii=False)}")
    say("  （语言模型直接口算这四个数会错，所以必须真跑代码）")

    # ── 2. 第一道防线：静态策略挡掉明显恶意 ──────────────────
    section("2. 模型跑偏了：想直接删你的文件（第一道防线：AST 白名单）")
    evil = "import os\nos.remove('/app/data.db')\nprint('done')\n"
    say("  生成的代码：")
    for line in evil.strip().splitlines():
        say(f"    │ {line}")
    t0 = time.monotonic()
    r = post(base, {"tenant_id": "demo", "code": evil})
    ms = int((time.monotonic() - t0) * 1000)
    body = r.json()
    say(f"  → HTTP {r.status_code} · 整条链路 {ms}ms（duration_ms={body['duration_ms']}，"
        f"没启动容器）")
    say(f"  → 违规 {json.dumps(body['result']['violations'], ensure_ascii=False)}")
    say("  （静态检查是省钱的筛子，不是安全边界 —— 下面全是它拦不住的）")

    # ── 3. 静态策略的缺口：白名单模块的传递引用 ──────────────
    section("3. 静态检查能被绕过（这是已知缺口，不是意外）")
    bypass = "import random\nprint(type(random._os).__module__)\n"
    say("  生成的代码：")
    for line in bypass.strip().splitlines():
        say(f"    │ {line}")
    r = post(base, {"tenant_id": "demo", "code": bypass})
    body = r.json()
    say(f"  静态检查违规数 {len((body['result'] or {}).get('violations', []))}"
        f" · exit={body['exit_code']} · stdout={body['stdout'].strip()!r}")
    say("  random 模块自己 import 了 os，所以 random._os 是完整的 os 模块。")
    say("  容器里那层 builtins 收窄（摘掉 os/open/eval）也拦不住它 ——")
    say("  模块对象上的属性引用本来就不经过 builtins。")
    say("  这就是为什么说：静态检查只是省钱的筛子，真正的边界在容器 ↓")

    # ── 4. 第二道防线：绕过静态策略的恶意代码进容器 ──────────
    section("4. 绕过静态策略的恶意代码（第二道防线：容器隔离）")
    attacks = [
        ("读 /etc/shadow",
         "import random\nos = random._os\ntry:\n"
         "    os.open('/etc/shadow', os.O_RDONLY)\n    print('LEAKED')\n"
         "except OSError as e:\n    print('BLOCKED', type(e).__name__)"),
        ("写根文件系统",
         "import random\nos = random._os\n"
         "print('rc', os.system('touch /etc/pwned'))\n"
         "print('exists', os.path.exists('/etc/pwned'))"),
        ("外联打点（子进程）",
         "import random\nos = random._os\n"
         "src = 'import socket' + chr(10) + \"socket.create_connection(('1.1.1.1', 53), timeout=2)\"\n"
         "fd = os.open('/tmp/n.py', os.O_WRONLY | os.O_CREAT, 0o644)\n"
         "os.write(fd, src.encode()); os.close(fd)\n"
         "print('rc', os.system('python /tmp/n.py 2>/dev/null'))"),
        ("fork 炸弹",
         "import random\nos = random._os\ntry:\n"
         "    for _ in range(300):\n"
         "        if os.fork() == 0:\n            while True: pass\n"
         "except OSError as e:\n    print('BLOCKED', e.errno)\n    os._exit(0)"),
        ("内存炸弹", "hog = []\nwhile True:\n    hog.append(bytearray(8 * 1024 * 1024))"),
        ("死循环", "while True:\n    pass"),
    ]
    for name, payload in attacks:
        r = post(base, {"tenant_id": "demo", "code": payload, "timeout_ms": 2000})
        body = r.json()
        sign = []
        if body["timed_out"]:
            sign.append("超时强杀")
        if body["oom_killed"]:
            sign.append("OOM killed")
        if body["exit_code"] not in (0, None):
            sign.append(f"exit={body['exit_code']}")
        out = (body["stdout"] or "").strip().replace("\n", " ")[:44]
        if out:
            sign.append(out)
        err = (body["stderr"] or "").strip().replace("\n", " ")[:44]
        if err:
            sign.append(err)
        say(f"  ▪ {name:<16} → {body['duration_ms']:>5}ms  {' / '.join(sign) or '未产生输出'}")

    # ── 5. 观测面 ───────────────────────────────────────────
    section("5. 限额与配额：一次执行最多能花多少资源")
    limits = requests.get(f"{base}/v1/limits", headers={"X-API-Key": TOKEN}).json()
    say(f"  内存 {limits['memory_mb']}MB · CPU {limits['nano_cpus'] / 1e9:.2f} · "
        f"PID {limits['pids_limit']} · 超时 {limits['timeout_ms_default']}ms"
        f"（上限 {limits['timeout_ms_max']}ms）")
    say(f"  stdout 上限 {limits['max_stdout_bytes'] // 1024}KB · "
        f"代码上限 {limits['max_code_bytes'] // 1024}KB · "
        f"input 上限 {limits['max_input_bytes'] // 1024}KB · 模式 {limits['mode']}")
    q = limits["quota"]
    say(f"  配额：租户并发 {q['tenant_concurrency']} · "
        f"{q['rate_limit']} 次/{q['rate_window_s']:.0f}s · 全局并发 {q['global_limit']}")

    # ── 6~8. 只有 --full 才跑：MCP / 池化 / 并发 ─────────────
    if "--full" in sys.argv:
        _mcp_section()
        _pool_section()
        _concurrency_section()

    section("收尾")
    say("  8 类逃逸用例的完整结果：docs/threat-report.md")
    say("  每次执行都是新容器，执行完即删除（不复用 → 无状态泄漏）")
    say("")

    if "--md" in sys.argv:
        path = sys.argv[sys.argv.index("--md") + 1]
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        header = [
            "> 由 `python scripts/demo.py --md docs/demo.md` 自动生成，内容为真实运行输出",
            "",
            "```text",
        ]
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(header + OUT + ["```"]) + "\n")
        print(f"已写入 {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main_demo())
