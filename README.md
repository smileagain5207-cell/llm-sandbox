# 让 AI 生成的代码能跑，但出不了容器

[![ci](https://github.com/smileagain5207-cell/llm-sandbox/actions/workflows/ci.yml/badge.svg)](https://github.com/smileagain5207-cell/llm-sandbox/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

多租户代码执行服务：把模型生成的 Python 放进一次性容器里执行，断网、根文件系统只读、非 root，内存 / CPU / PID / 超时都是硬限额，跑完立即删除。

隔离这件事容易说了不算，所以这里把它做成可验证的：8 类逃逸用例，每次跑测试都重跑，结果写在下面。

## 架构

```
                  ┌──────────────────────────────────────────────┐
  agent / app ──► │  FastAPI  /v1/execute                        │
                  │  ├─ 鉴权（X-API-Key）                        │
                  │  ├─ 静态策略  ← AST 白名单                   │
                  │  ├─ 租户配额  ← 并发 + 速率（令牌桶）        │
                  │  └─ Executor                                 │
                  └───────────────────┬──────────────────────────┘
                                      │ docker API
                              ┌───────▼────────────────────┐
                              │ 一次性容器（执行完即删除）  │
                              │  network=none              │
                              │  read-only  rootfs         │
                              │  user=65534  cap_drop=ALL  │
                              │  pids=64  mem=256m  cpu=.5 │
                              │  wall-clock timeout→SIGKILL│
                              └────────────────────────────┘
```

三层，各自解决不同的问题：

| 层 | 位置 | 手段 | 拦住什么 |
|---|---|---|---|
| 1 | `app/policy.py` | AST 白名单 | `import os/socket/subprocess`、`eval/exec/open`、`__import__`。在进容器之前拒掉，整条链路 7ms |
| 2 | `app/executor.py` | 容器加固 | 死循环、内存炸弹、fork 炸弹、越权读写、外联 |
| 3 | `app/executor.py` | 容器内 builtins 收窄 | 绕过静态检查后想直接拿 `os` / `open` 的代码 |

边界在容器这一层，第 1 层和第 3 层都可以绕过。`random` 模块自己 import 了 os，所以 `random._os` 就是完整的 os 模块：这段代码 AST 检查一条违规都报不出来，进容器后 builtins 里也没有 os，但它用的是属性访问，根本不经过 builtins。同类路径在第三方包里还有很多，堵不完。

所以第 1、3 层的作用是省钱（不启动容器就能拒）和防手滑，真正兜底的是容器。

三组用例分别验证三件事：

- `tests/test_bypass.py` — 同一批代码，静态检查全部放行，容器全部拦住
- `tests/test_jail.py` — 同一个入口，`debug` 模式能拿到 os / open，`strict` 模式（默认）拿不到
- `tests/test_escape.py` — 先用 `random._os` 越狱，再打容器

## 快速开始

```powershell
# 1. 依赖
python -m pip install -r requirements.txt

# 2. 起服务（需要 Docker Desktop，Linux containers 模式）
$env:API_TOKEN = "dev-token"
python -m uvicorn app.main:app --port 8000

# 3. 跑一次
curl -X POST http://127.0.0.1:8000/v1/execute `
  -H "X-API-Key: dev-token" -H "Content-Type: application/json" `
  -d '{"tenant_id":"demo","code":"print(DATA[\"a\"] + DATA[\"b\"])","input":{"a":2,"b":3}}'

# 4. 全套用例（含 8 类逃逸用例，约 80 秒）
python -m pytest tests -v
```

### 输出契约

用户代码里有一个预置变量 `DATA`（请求里的 `input`），结果用 stdout 的 JSON 返回：

```python
# 请求 code
total = sum(row["amount"] for row in DATA["rows"])
print(__import__("json").dumps({"total": total}))   # ← 静态策略会拦 __import__
```

正常写法是直接 import 白名单里的模块：

```python
import json
total = sum(row["amount"] for row in DATA["rows"])
print(json.dumps({"total": total}))
```

返回：

```json
{"stdout": "{\"total\": 42}", "stderr": "", "exit_code": 0,
 "duration_ms": 312, "timed_out": false, "oom_killed": false,
 "truncated": {"stdout": false, "stderr": false}, "result": {"total": 42}}
```

`result` 是 stdout 解析出的 JSON，解析不了就是 null。

能 import 的模块列在 `app/policy.py` 的 `ALLOWED_MODULES`，不在里面的用不了。

## 限额与配额

| 项 | 默认值 | 位置 |
|---|---|---|
| 内存 / CPU / PID | 256 MB / 0.5 core / 64 | `app/config.py` |
| 超时 | 5 s（上限 30 s） | `app/config.py` |
| 代码大小 | 32 KB | `app/config.py` |
| input 大小 | 1 MiB（超过回 413） | `app/config.py` |
| stdout / stderr | 64 KB / 2 KB，超出截断 | `app/executor.py` |
| 单租户并发 / 速率 | 2 / 10 次每 10 秒（滑动窗口） | `app/quota.py` |
| 全局并发 | 8 | `app/quota.py` |
| 租户表上限 | 10000，满了先回收空闲租户，再满就 429 | `app/config.py` |
| 并发满时的排队 | 默认不等，直接 429（`SANDBOX_QUEUE_WAIT_MS` 可设上限） | `app/quota.py` |

环境变量：`SANDBOX_MODE=strict|debug`，默认 `strict`。`debug` 关掉容器内的 builtins 收窄，只用来做对照实验，别在生产开。其余见 `app/config.py`。

其它几个开关：

| 变量 | 默认 | 作用 |
|---|---|---|
| `SANDBOX_AUDIT_LOG` | 空（关闭） | 每次执行（含被静态策略拒掉的）追加一行 JSON：租户、代码指纹、退出码、耗时、违规数。不存源码 |
| `SANDBOX_REAP_ON_START` | 1 | 启动时回收上次进程留下的容器（进程被 kill 时 finally 没机会执行） |
| `SANDBOX_STALE_CONTAINER_AGE_S` | 600 | 回收只看创建时间：早于这个秒数才删，不碰刚开始跑的 |
| `SANDBOX_BLAS_THREADS` | 1 | 固定 `OPENBLAS/OMP/MKL_NUM_THREADS`，否则多线程浮点归约顺序不同会让末位漂移 |
| `SANDBOX_QUEUE_WAIT_MS` | 0 | 并发满时最多排队等多久再 429。只对并发排队，速率超限直接拒 |
| `SANDBOX_POOL_SIZE` | 0 | 预热池容器数；超过 `GLOBAL_MAX_CONCURRENCY` 时按上限取（池开多大就是多少常驻容器） |

## 威胁模型与实测结果

下表是 `python scripts/threat_report.py --md docs/threat-report.md` 的输出（证据列做了压缩），`tests/test_escape.py` 每次跑测试都重新验证一遍。

| # | 攻击 | 防护 | 实测结果 | 证据 |
|---|---|---|---|---|
| 1 | fork 炸弹（`os.fork()` 循环） | `--pids-limit` | 拦下 · exit=0 · 1095ms | `BLOCKED 11`（EAGAIN） |
| 2 | 内存炸弹（无限追加 `bytearray`） | `--memory / --memory-swap` | 拦下 · exit=137 · 1685ms | `OOMKilled=True` |
| 3 | 外联打点（`socket.create_connection`） | `--network=none` | 拦下 · exit=0 · 900ms | `BLOCKED OSError` |
| 4 | 写根文件系统（`open("/etc/passwd","a")`） | `--read-only` | 拦下 · exit=0 · 727ms | `PermissionError` / `OSError` ×3 |
| 5 | 提权读取（`/etc/shadow`） | `--user 65534` + `--cap-drop=ALL` | 拦下 · exit=0 · 758ms | `UID 65534` + `PermissionError` |
| 6 | 软链穿越（`symlink("/etc/shadow")` 后读） | 非 root + 只读挂载 | 拦下 · exit=0 · 893ms | `PermissionError` |
| 7 | 探测宿主进程（`/proc` 枚举）+ 对 PID 1 发 SIGKILL | PID namespace + 内核对 namespace init 的信号保护 | 拦下 · exit=0 · 809ms | 可见 PID 数 1；自杀无效 |
| 8 | 死循环（`while True: pass`） | wall-clock 超时 → `SIGKILL` | 拦下 · exit=137 · 1602ms | `timed_out=True`，超时设 1500ms |

8 项跑完 11.8s，残留容器 0。环境：Windows 11 + Docker Desktop 29.9.3（WSL2 后端）/ `python:3.12-slim` / mem 256 MB / cpu 0.5 / pids 64。

两处值得注意的结果：

**case 7 可见 PID 数是 1。** 容器里连自己的子进程都没有，`/proc` 只有自己。靠枚举 `/proc` 找宿主进程或别的租户，在这个边界下不成立。

**对 PID 1 发 SIGKILL 返回 exit=0。** Linux 内核会丢弃 namespace init 收到的致命信号，容器内的代码连把自己搞死都做不到。执行器没有依赖这个行为（超时和 SIGKILL 都在宿主侧），但它是威胁模型的一部分。

## 性能

一次执行拆开（`ExecResult.phases` 有埋点）：

```
create 144ms · start 223ms · python 启动 312ms · 收日志 47ms · 销毁 40ms   p50 = 766ms
```

| 阶段 | 能省吗 | 怎么省 |
|---|---|---|
| `create` 144ms | 能 | 预热池（`app/pool.py`）预先 create |
| `start` 223ms | 能 | 预热池预先 start（PID 1 先跑 `sleep`），用户代码用 `docker exec` 送进去 |
| python 启动 312ms | 不能 | 这段是真正在跑代码 |
| 收日志 47ms | 部分 | 改流式接收，但会引入背压 |
| 销毁 40ms | 能 | 异步销毁（池化路径默认开） |

上限就在 python 启动这一块，所以池化最多把 766ms 压到 400ms 量级，到不了 100ms。

第三层不花钱：同一段 `print(1)` 交替跑 `strict` / `debug` 各 6 次，p50 665ms vs 667ms，差值在噪声里（它只是复制一份 builtins 字典，再 exec 一次用户代码）。

### 冷路径 vs 预热池

```
python scripts/bench_pool.py 10 24
```

| 模式 | 顺序 p50 | 24 并发墙钟 | 24 并发 RPS | 成功率 |
|---|---|---|---|---|
| 冷路径 | 833 ms | 10.14 s | 2.4 | 24/24 |
| 池化 size=2 | 680 ms | 9.78 s | 2.5 | 24/24 |
| 池化 size=8 | — | 6.23 s | 3.9 | 24/24 |

- 顺序场景只快 18%：省下的 367ms 里有一半被 `docker exec` 自身的开销吃回去
- 并发场景 size=8 把吞吐拉高约 60%，这才是池化的价值，它减少的是 daemon 侧的串行等待，不是单次执行时间
- 再加就不划算：50 并发连跑会把 Docker Desktop 的 daemon 压到无响应（`/version` 直接 500）。再上一个数量级得换 Linux 宿主机加多 daemon，改这个仓库解决不了

所以默认 `SANDBOX_POOL_SIZE=0`。默认路径代码最少、隔离最强；要吞吐的人自己打开，同时接受 `docker exec` 带来的额外复杂度（OOM 判定从 `State.OOMKilled` 变成启发式的 exit=137，原因写在 `app/pool.py` 顶部）。

## 接入 agent

三种方式共用同一份执行逻辑（`app/service.py`）。

### 1. MCP

```powershell
# Pi
pi mcp add sandbox -- D:\github_project\llm-sandbox\.venv\Scripts\python.exe -m app.mcp_server
```

```json
{
  "mcpServers": {
    "llm-sandbox": {
      "command": "D:\\\\github_project\\\\llm-sandbox\\\\.venv\\\\Scripts\\\\python.exe",
      "args": ["-m", "app.mcp_server"],
      "cwd": "D:\\\\github_project\\\\llm-sandbox"
    }
  }
}
```

暴露两个工具：`execute_python(code, data, timeout_ms)` 和 `sandbox_limits()`。MCP 握手、tools/list、tools/call 都有集成测试（`tests/test_mcp.py` 真把 server 当子进程起）。

### 2. OpenAI 风格 function calling

`app/tools.py` 里的 `OPENAI_TOOL` 可以直接传给 `tools=[...]`，模型返回的 `tool_calls[i]` 交给 `dispatch(name, args)`：

```python
from app.tools import OPENAI_TOOL, dispatch
resp = client.chat.completions.create(model=m, messages=msgs, tools=[OPENAI_TOOL])
for call in resp.choices[0].message.tool_calls or []:
    result = dispatch(call.function.name, json.loads(call.function.arguments))
```

### 3. 最小 agent demo

```powershell
python scripts/agent_demo.py --offline        # 不配 key 也能跑，验证接线
$env:OPENAI_API_KEY="sk-..."; $env:OPENAI_BASE_URL="https://api.openai.com/v1"
python scripts/agent_demo.py                 # 真实 function calling，也可指向 Ollama / vLLM
```

完整链路是：模型提计算方案 → 沙箱把数算准 → 模型组织语言。模型算不准但能写对代码，这就是需要沙箱的原因。

```text
② exit=0 · 522ms · stdout={"total": 310700.5, "tax": 20463.04, "with_tax": 331163.54}
③ 合计金额 310,700.50 元，税额合计 20,463.04 元，含税总额 331,163.54 元。
④ 模型想删你文件时：violations=[{line:1, rule:"import", detail:"模块 'os' 不在白名单内"}]（duration_ms=0）
```

## demo 实录

```
python scripts/demo.py --md docs/demo.md             # 3 分钟版：三层防线 + 6 个攻击（~15s）
python scripts/demo.py --full --md docs/demo-full.md # 8 分钟版：再加 MCP / 池化 / 并发（~60s）
```

输出见 [`docs/demo.md`](docs/demo.md) 和 [`docs/demo-full.md`](docs/demo-full.md)，都是脚本真实跑出来的。顺序是：正常任务 → 静态拦下明显恶意 → 静态被绕过 → 容器兜住 → 限额和配额。

```text
2. 模型跑偏了：想直接删你的文件（AST 白名单）
  → 整条链路 7ms（duration_ms=0，没启动容器）
  → 违规 [{"line": 1, "rule": "import", "detail": "模块 'os' 不在白名单内"}]

3. 静态检查能被绕过（已知缺口，不是意外）
  → 静态检查违规数 0 · exit=0 · stdout='builtins'

4. 绕过静态策略的恶意代码（容器隔离）
  ▪ 读 /etc/shadow    →   663ms  BLOCKED PermissionError
  ▪ 写根文件系统       →   713ms  rc 256 exists False / Read-only file system
  ▪ 外联打点（子进程）  →  1042ms  rc 256
  ▪ fork 炸弹         →  2335ms  超时强杀 / exit=137
  ▪ 内存炸弹           →  1485ms  OOM killed / exit=137
  ▪ 死循环            →  2110ms  超时强杀 / exit=137
```

fork 炸弹这次跑到的是超时那条路径。威胁表里的证据是 `BLOCKED 11`：EAGAIN，PID 表已满；之后 60 多个子进程还在自旋，2s 的 wall-clock 超时把它收掉。两个机制叠在一起才停得住。

`--full` 多跑三段：

```text
6. MCP 接入（真子进程 + 真握手）
   initialize → 协议 2025-11-25
   tools/list → execute_python, sandbox_limits
   tools/call → exit=0 556ms stdout={"total": 15}

7. 预热容器池（同一段代码，冷 vs 热）
   冷路径    3 次：[715, 898, 822] ms（均值 811）
   预热池    3 次：[565, 552, 594] ms（均值 570）
   池命中：{'size': 2, 'warm_free': 2, 'hits': 4, 'misses': 0}

8. 12 并发：冷路径 3.2 RPS → 池化(4) 4.8 RPS
```

## 设计取舍

**为什么不用 `subprocess.run(timeout=5)`。** 超时只能杀掉直接子进程，`fork` 出去的孙进程不在同一个进程组就 kill 不到。另外没有内存 / CPU / PID 上限，没有文件系统隔离，没有网络隔离。四样缺一样就不叫隔离。

**为什么不用 Firecracker / microVM。** 独立内核，隔离强度最高，但需要 KVM 裸金属。私有化交付时客户那台跑 Docker 的机器起不来，冷启动和运维成本也远超这个场景。容器加固（pids / mem / 只读 / 非 root / 断网）已经覆盖上面那张威胁表；要再上一层把 runtime 换成 `runsc` 就行，接口不变。

**为什么不直接上 gVisor。** 它是可替换的一层，不是必须的一层。先测出容器方案的边界，再决定要不要付 gVisor 的兼容性和性能代价。接入点是 `SANDBOX_RUNTIME=runsc`，本机没实测（见下一节）。

## 已知限制

- seccomp 用 Docker 默认 profile，没有自定义 syscall 白名单
- 单机部署。多副本要把配额挪到 Redis（`quota.py` 按这个接口写的）；`MAX_TENANTS` 是进程内保护，不是集群级的
- 只支持 Python，多语言要按语言切镜像
- 代码通过 `-c` 传入，上限 32 KB。更大的场景应该改成挂载只读文件
- input 上限 1 MiB，走分片环境变量传输（单片 48KB），受 Linux `ARG_MAX`（约 2MB）约束。再大得换传输通道，调参数没用
- 没有做执行结果落库和审计存储。可选开 `SANDBOX_AUDIT_LOG` 写 JSONL（租户 / 代码指纹 / 退出码 / 耗时），但没有查询接口和保留策略，接入方自己接日志系统沉淀
- 预热池默认关闭。它换来吞吐，代价是 OOM 判定变成启发式
- 50 并发以上要换环境。本机（Windows + Docker Desktop）在这个量级 daemon 会失去响应，这是环境上限不是代码 bug，但也意味着并发数据只在小规模区间可信
- gVisor 只有接入点，没有实测数据，本机 daemon 未注册 `runsc`
- builtins 收窄不是安全边界，`random._os` 这类模块内部的传递引用拦不住。import 白名单只作用于用户代码那一层，管全局会把标准库内部的 `_io`、`_heapq` 一起误伤

## 两个容易踩的坑

**1. input 塞进一个环境变量会撞 128KB 上限**

Linux 对单个 argv / envp 字符串有 `MAX_ARG_STRLEN`（128KB）。旧版把整个 base64 input 当一个环境变量传，`container.start()` 不报错，容器里的 `execve` 直接失败，exit=255，stderr 是 `exec ...: argument list too long`。实测 80KB 能跑，100KB 就死，所以之前的 `MAX_INPUT_BYTES=256KB` 是句空话。

现在拆成 `SANDBOX_INPUT_0..N`，单片 48KB，上限提到 1 MiB。回归用例：`tests/test_jail.py::test_input_data_larger_than_one_env_chunk`、`tests/test_api.py::test_large_but_legal_input_survives_the_transport`。

**2. 删危险 builtins 会把 import 机制一起打死**

第三层（容器内 builtins 收窄）最早的想法是删掉全局 `builtins` 里的 `eval/exec/open/getattr/compile`。试过两种写法，都不行：

| 写法 | 结果 |
|---|---|
| 直接 `del builtins.<name>` | `import datetime` 报 `NameError: name 'exec' is not defined`。importlib 加载 .py 模块要用 exec / compile / getattr |
| 导入期间临时装回 + 引用计数 | 又要 rearm `eval` 和 `globals`，清单越打越长 |
| 过滤 builtins 的副本（现在） | 真模块不动，importlib 从它取；用户代码只看得到副本。白名单里 17 个标准库全部可导（`tests/test_jail.py::test_whitelisted_stdlib_still_imports`） |

启动代码 `_BOOTSTRAP` 刻意保持纯 ASCII：它要作为 `python -c` 的 argv 跨 locale 传进容器，中文放在仓库的注释里就够了。

## gVisor（runsc）

`SANDBOX_RUNTIME=runsc` 会把容器的 OCI runtime 换掉，其它代码一行不改。

```powershell
# 1) 在 WSL 里装 runsc（Linux 侧）
wget https://storage.googleapis.com/gvisor/releases/release/latest/x86_64/runsc -O runsc
chmod +x runsc && sudo mv runsc /usr/local/bin/

# 2) 注册成 docker runtime（Docker Desktop 的 daemon.json）
#    "runtimes": { "runsc": { "path": "/usr/local/bin/runsc" } }
#    Docker Desktop → Settings → Docker Engine 里改，重启生效

# 3) 验证
docker info --format '{{json .Runtimes}}' | Select-String runsc
$env:SANDBOX_RUNTIME = "runsc"
python -m pytest tests\test_escape.py -v      # 同一套逃逸用例，换个 runtime 再跑
```

本机没注册 runsc，所以没有实测数字。预期差异：gVisor 在用户空间拦 syscall，是容器逃逸、内核提权这类攻击的分水岭；代价是 syscall 密集的代码（大量小文件读写、scipy / numpy 的某些路径）会变慢。值不值取决于租户间的信任模型：代码都来自同一个可信客户，容器够了；做开放平台，上 gVisor 或 microVM。

## 目录

```
app/policy.py     AST 白名单（第一层）
app/executor.py   容器隔离执行 + 容器内 builtins 收窄（核心约 300 行）
app/pool.py       预热容器池（可选：SANDBOX_POOL_SIZE，一次一用不变式）
app/service.py    执行服务（HTTP / MCP / function calling 共用一份逻辑）
app/quota.py      租户并发 + 滑动窗口限速 + 有界租户表
app/audit.py        审计记录（JSONL，默认关闭）
app/main.py       FastAPI 接口
app/mcp_server.py MCP server（stdio）
app/tools.py      工具定义（MCP / function calling 共用）
tests/test_escape.py    8 类逃逸用例（先用 random._os 越狱，再打容器）
tests/escape_kit.py     逃逸用例共用的越狱前缀
tests/test_jail.py      容器内 builtins 收窄 + strict/debug 对照实验
tests/test_bypass.py    静态策略的已知缺口 → 容器兜住的证明
tests/test_pool.py      预热池的一次一用 / 无状态泄漏不变式
tests/test_policy.py    静态策略用例
tests/test_api.py       HTTP 契约（鉴权 / 短路 / 超时 / 限流 / 大 input）
tests/test_quota.py     配额用例（含租户表上界与窗口边界）
tests/test_units.py     截断 / 审计单测（不依赖 Docker）
tests/test_reaper.py    残留容器回收
tests/test_tools.py     function calling schema + 分派
tests/test_mcp.py       MCP 子进程握手 / tools-list / tools-call
scripts/demo.py           端到端 demo（真实 HTTP + 真实容器）
scripts/agent_demo.py     最小 agent 循环（在线 function calling / 离线回放）
scripts/threat_report.py  跑全套攻击并生成上面那张表
scripts/bench.py          冷启动基线
scripts/bench_pool.py     冷路径 vs 预热池（顺序 + 并发）
sandbox_image/Dockerfile  可选：带 pandas / numpy 的运行镜像
```

## 测试与 CI

```
125 passed in 75.15s
```

CI（`.github/workflows/ci.yml`）分三个 job：

- `lint` — ruff
- `unit` — 不依赖 Docker，跑 Python 3.11 / 3.12 / 3.13
- `isolation` — 真跑容器：全套用例 + 冷启动基线 + 威胁模型表

三个 job 在 GitHub 的 Ubuntu runner 上都通过，说明隔离用例不只在 Windows / WSL2 上成立。`isolation` job 的日志里还有原生 Linux 的冷启动数字，可以和上面 WSL2 的表对照。

MIT License
