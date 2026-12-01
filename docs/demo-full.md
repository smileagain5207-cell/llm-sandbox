> 由 `python scripts/demo.py --md docs/demo.md` 自动生成，内容为真实运行输出

```text
llm-sandbox · 让 AI 生成的代码「能跑但不许乱跑」
镜像 python:3.12-slim · mem 256MB · cpu 0.50 · pids 64 · timeout 5000ms

━━ 0. 服务自检 ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  GET /healthz → {"ok": true, "image": "python:3.12-slim", "runtime": "runc", "mode": "strict"}

━━ 1. 正常任务：合同金额与税额合计（模型生成的代码） ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  生成的代码：
    │ import json
    │ rows = DATA['rows']
    │ total = sum(r['amount'] for r in rows)
    │ tax = sum(r['amount'] * r['rate'] for r in rows)
    │ print(json.dumps({'total': round(total, 2), 'tax': round(tax, 2),
    │                   'with_tax': round(total + tax, 2)}))
  → HTTP 200 · 629ms · exit=0
  → 结果 {"total": 310700.5, "tax": 20463.04, "with_tax": 331163.54}
  （语言模型直接口算这四个数会错，所以必须真跑代码）

━━ 2. 模型跑偏了：想直接删你的文件（第一道防线：AST 白名单） ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  生成的代码：
    │ import os
    │ os.remove('/app/data.db')
    │ print('done')
  → HTTP 200 · 整条链路 9ms（duration_ms=0，没启动容器）
  → 违规 [{"line": 1, "rule": "import", "detail": "模块 'os' 不在白名单内"}]
  （静态检查是省钱的筛子，不是安全边界 —— 下面全是它拦不住的）

━━ 3. 静态检查能被绕过（这是已知缺口，不是意外） ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  生成的代码：
    │ import random
    │ print(type(random._os).__module__)
  静态检查违规数 0 · exit=0 · stdout='builtins'
  random 模块自己 import 了 os，所以 random._os 是完整的 os 模块。
  容器里那层 builtins 收窄（摘掉 os/open/eval）也拦不住它 ——
  模块对象上的属性引用本来就不经过 builtins。
  这就是为什么说：静态检查只是省钱的筛子，真正的边界在容器 ↓

━━ 4. 绕过静态策略的恶意代码（第二道防线：容器隔离） ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  ▪ 读 /etc/shadow    →   880ms  BLOCKED PermissionError
  ▪ 写根文件系统           →   752ms  rc 256 exists False / touch: cannot touch '/etc/pwned': Read-only 
  ▪ 外联打点（子进程）        →  1084ms  rc 256
  ▪ fork 炸弹          →  2303ms  超时强杀 / exit=137
  ▪ 内存炸弹             →  1907ms  OOM killed / exit=137
  ▪ 死循环              →  2190ms  超时强杀 / exit=137

━━ 5. 限额与配额：一次执行最多能花多少资源 ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  内存 256MB · CPU 0.50 · PID 64 · 超时 5000ms（上限 30000ms）
  stdout 上限 64KB · 代码上限 32KB · input 上限 1024KB · 模式 strict
  配额：租户并发 2 · 10 次/10s · 全局并发 8

━━ 6. MCP 接入：任何支持 MCP 的 agent 挂上去就能调（--full） ━━━━━━━━━━━━━━━━━━━━━
  initialize → 协议 2025-11-25
  tools/list → execute_python, sandbox_limits
  tools/call → exit=0 702ms stdout={"total": 15}
  两边都是真进程：MCP 走 stdio，执行层起的是容器，没有 mock

━━ 7. 预热容器池：把 create+start 挪出关键路径（--full） ━━━━━━━━━━━━━━━━━━━━━━━━
  冷路径    3 次：[889, 1209, 1131]  ms（均值 1076）
  预热池    3 次：[690, 676, 669]  ms（均值 678）
  池命中：{'size': 2, 'warm_free': 2, 'hits': 4, 'misses': 0}
  注意：池化只省 create+start，省不掉 python 启动那 ~300ms，所以上限就在那

━━ 8. 12 并发：冷路径 vs 池化（--full） ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  冷路径      12/12 成功 · 墙钟 5.4s · 2.2 RPS
  池化(4)     12/12 成功 · 墙钟 4.1s · 2.9 RPS
  瓶颈不在容器创建，而在 docker daemon 的串行化：加机器比调参数有效

━━ 收尾 ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  8 类逃逸用例的完整结果：docs/threat-report.md
  每次执行都是新容器，执行完即删除（不复用 → 无状态泄漏）

```
