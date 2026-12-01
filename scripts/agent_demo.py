"""最小 agent 循环：自然语言 → 模型生成代码 → 沙箱执行 → 结果回灌 → 最终答复。

两种模式：
  * 在线（默认）：走任意 OpenAI 兼容端点，真实 function calling
        $env:OPENAI_API_KEY = "sk-..."
        $env:OPENAI_BASE_URL = "https://api.openai.com/v1"   # 也可指向 Ollama/vLLM/DeepSeek
        $env:OPENAI_MODEL = "gpt-4o-mini"
  * 离线（--offline 或没配 key）：用写死的「模型回复」跑同一条链路，
    证明的是「工具接线通不通」，不是模型能力。

为什么这个 demo 重要：
  它演示了「模型负责提出计算方案、沙箱负责把数算准」的分工 ——
  也就是项目里 agentic-RAG 数值幻觉那一段的实际形态。
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import requests  # noqa: E402

from app.tools import OPENAI_TOOL, dispatch  # noqa: E402

SYSTEM = (
    "你是一个数据分析助手。凡是涉及数值计算，必须调用 execute_python 工具，"
    "不要自己口算。代码里从变量 DATA 读取输入数据，用 print(json.dumps(...)) 输出结果。"
)

QUESTION = (
    "这是我们和客户签的运维合同明细，帮我算三个数：合计金额、税额合计（金额×税率）、"
    "含税总额。税率不同，别合并计算。"
)

DATA = {
    "rows": [
        {"item": "运维服务费", "amount": 128400.0, "rate": 0.06},
        {"item": "数据治理", "amount": 96000.0, "rate": 0.06},
        {"item": "系统集成", "amount": 73500.5, "rate": 0.09},
        {"item": "培训", "amount": 12800.0, "rate": 0.03},
    ]
}

OFFLINE_CODE = """import json
rows = DATA["rows"]
total = sum(r["amount"] for r in rows)
tax = sum(r["amount"] * r["rate"] for r in rows)
print(json.dumps({"total": round(total, 2), "tax": round(tax, 2),
                  "with_tax": round(total + tax, 2)}, ensure_ascii=False))
"""


def say(line: str = "") -> None:
    print(line)


def call_llm(base: str, key: str, model: str, messages: list) -> dict:
    r = requests.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"model": model, "messages": messages, "tools": [OPENAI_TOOL]},
        timeout=120,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]


def run_offline() -> int:
    say("模式：离线（用写死的模型回复跑通链路）")
    say()
    say("用户：")
    say(f"  {QUESTION}")
    say(f"  输入数据 {json.dumps(DATA, ensure_ascii=False)}")
    say()
    say("① 模型决定调工具（这就是 function calling 的产物）：")
    say("  tool_calls[0] = execute_python(code=…, data=…, timeout_ms=5000)")
    say("  生成的代码：")
    for line in OFFLINE_CODE.strip().splitlines():
        say(f"    │ {line}")
    say()
    say("② agent 把这次调用交给沙箱执行：")
    result = dispatch("execute_python", {"code": OFFLINE_CODE, "data": DATA})
    say(f"  exit={result['exit_code']} · {result['duration_ms']}ms · "
        f"stdout={result['stdout'].strip()}")
    say()
    say("③ 模型把工具结果写进答复（模型只组织语言，数字来自沙箱）：")
    say(f"  合计金额 {result['result']['total']:,.2f} 元，")
    say(f"  税额合计 {result['result']['tax']:,.2f} 元，")
    say(f"  含税总额 {result['result']['with_tax']:,.2f} 元。")
    say()
    say("④ 顺便演示「模型想走捷径」时会发生什么：")
    bad = dispatch("execute_python", {
        "code": "import os\nos.remove('/app/data.db')",
        "data": None,
    })
    say(f"  violations = {json.dumps(bad['result'].get('violations'), ensure_ascii=False)}")
    say(f"  （duration_ms={bad['duration_ms']}，一次容器都没启动）")
    return 0


def run_online(base: str, key: str, model: str) -> int:
    say(f"模式：在线 · {model} · {base}")
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"{QUESTION}\n\n数据：{json.dumps(DATA, ensure_ascii=False)}"},
    ]
    for turn in range(1, 5):
        msg = call_llm(base, key, model, messages)
        messages.append(msg)
        calls = msg.get("tool_calls") or []
        if not calls:
            say()
            say(f"最终答复（第 {turn} 轮）：")
            say("  " + (msg.get("content") or "").replace("\n", "\n  "))
            return 0

        for call in calls:
            fn = call["function"]
            args = json.loads(fn.get("arguments") or "{}")
            say()
            say(f"[第 {turn} 轮] 模型要求执行代码（{fn['name']}）：")
            for line in (args.get("code") or "").strip().splitlines():
                say(f"  │ {line}")
            result = dispatch(fn["name"], args)
            say(f"  沙箱：exit={result['exit_code']} · {result['duration_ms']}ms · "
                f"stdout={result['stdout'].strip()[:120]}")
            messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": json.dumps({"stdout": result["stdout"],
                                       "exit_code": result["exit_code"],
                                       "stderr": result["stderr"]}, ensure_ascii=False),
            })
    say("超过 4 轮仍未收敛，停止（真实系统这里要设上限 + 兜底话术）")
    return 1


def main() -> int:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    if "--offline" in sys.argv or not key:
        if not key:
            say("（没检测到 OPENAI_API_KEY，自动切离线模式）")
        return run_offline()
    return run_online(base, key, model)


if __name__ == "__main__":
    sys.exit(main())
