# llm-sandbox

[![ci](https://github.com/smileagain5207-cell/llm-sandbox/actions/workflows/ci.yml/badge.svg)](https://github.com/smileagain5207-cell/llm-sandbox/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

多租户代码执行服务：把模型生成的 Python 放进一次性 Docker 容器里执行。断网、根文件系统只读、非 root，内存 / CPU / PID / 超时都是硬限额，执行完立即删除容器。

## 快速开始

需要 Docker Desktop（Linux containers 模式）。

```powershell
python -m pip install -r requirements.txt

# 起服务
$env:API_TOKEN = "dev-token"
python -m uvicorn app.main:app --port 8000

# 跑一次
curl -X POST http://127.0.0.1:8000/v1/execute `
  -H "X-API-Key: dev-token" -H "Content-Type: application/json" `
  -d '{"tenant_id":"demo","code":"print(DATA[\"a\"] + DATA[\"b\"])","input":{"a":2,"b":3}}'

# 全套用例（约 80 秒）
python -m pytest tests -v
```

## 执行接口

`POST /v1/execute`，设了 `API_TOKEN` 时请求头要带 `X-API-Key`。

| 字段 | 说明 |
|---|---|
| `tenant_id` | 租户标识，用于并发和限速 |
| `code` | Python 代码，最大 32 KB |
| `input` | 注入为代码里的 `DATA` 变量，任意 JSON，最大 1 MiB |
| `timeout_ms` | 覆盖默认超时（默认 5s，最大 30s） |

代码里直接使用 `DATA`，结果用 stdout 的 JSON 返回：

```python
import json
total = sum(row["amount"] for row in DATA["rows"])
print(json.dumps({"total": total}))
```

只有 `app/policy.py` 里 `ALLOWED_MODULES` 列出的模块能 import（math、json、statistics、datetime、random、pandas 等）。

响应：

```json
{"stdout": "{\"total\": 42}", "stderr": "", "exit_code": 0,
 "duration_ms": 312, "timed_out": false, "oom_killed": false,
 "truncated": {"stdout": false, "stderr": false}, "result": {"total": 42}}
```

`result` 是 stdout 按 JSON 解析的结果，解析不了就是 null。被静态策略拦下时不启动容器：`exit_code` 为 null、`duration_ms` 为 0，`result.violations` 给出违规行号和原因。

另有两个观测接口：`GET /healthz`、`GET /v1/limits`。

## 限额与配额

| 项 | 默认值 |
|---|---|
| 内存 / CPU / PID | 256 MB / 0.5 核 / 64 |
| 超时 | 5 s（上限 30 s） |
| 代码 / input | 32 KB / 1 MiB |
| stdout / stderr | 64 KB / 2 KB，超出截断 |
| 单租户并发 / 速率 | 2 / 10 次每 10 秒（滑动窗口） |
| 全局并发 | 8 |
| 并发满时 | 直接 429，可设 `SANDBOX_QUEUE_WAIT_MS` 排队 |

都在 `app/config.py`，大部分可用环境变量覆盖。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `API_TOKEN` | 空（不鉴权） | 对应请求头 `X-API-Key` |
| `SANDBOX_IMAGE` | `python:3.12-slim` | 执行用户代码的镜像 |
| `SANDBOX_MODE` | `strict` | `debug` 关掉容器内 builtins 收窄，仅用于对照 |
| `SANDBOX_RUNTIME` | 无（runc） | 设 `runsc` 换 gVisor |
| `SANDBOX_POOL_SIZE` | 0（关闭） | 预热池大小，不超过全局并发上限 |
| `SANDBOX_QUEUE_WAIT_MS` | 0 | 并发满时最多排队多久再 429（上限 `SANDBOX_MAX_QUEUE_WAIT_MS`，默认 30s） |
| `SANDBOX_AUDIT_LOG` | 空（关闭） | 每次执行追加一行 JSON 审计记录 |
| `SANDBOX_REAP_ON_START` | 1 | 启动时清理残留容器 |
| `SANDBOX_STALE_CONTAINER_AGE_S` | 600 | 残留容器的判定阈值 |
| `SANDBOX_BLAS_THREADS` | 1 | 固定 BLAS 线程数，保证数值结果可复现 |

## 安全设计

三层：

1. `app/policy.py`：AST 白名单。`import os/socket/subprocess`、`eval/exec/open`、`__import__` 这类在启动容器前就拒掉（约 7ms）。
2. `app/executor.py`：容器加固。断网、只读根文件系统、`/tmp` 为 32MB noexec tmpfs、user 65534、`cap_drop=ALL`、`no-new-privileges`、memory / memswap / pids / nofile / nano_cpus 限额、超时 SIGKILL。
3. `app/executor.py`：容器内 builtins 收窄。`open / eval / exec / compile / getattr / globals` 不可见，`__import__` 换成模块白名单。

第 1、3 层都可以绕过。例如 `random._os` 就是完整的 os 模块，这段代码 AST 检查零违规，属性访问也不经过 builtins。兜底靠容器。

8 类逃逸用例在 `tests/test_escape.py`，每次 pytest 都会跑：

| 攻击 | 防护 |
|---|---|
| fork 炸弹 | pids-limit |
| 内存炸弹 | memory / memory-swap |
| 外联 | network=none |
| 写根文件系统 | read-only |
| 读 /etc/shadow | user 65534 + cap-drop |
| 软链穿越 | 非 root + 只读挂载 |
| 枚举 /proc、杀 PID 1 | PID namespace |
| 死循环 | 超时 SIGKILL |

完整结果由 `python scripts/threat_report.py` 生成，见 `docs/threat-report.md`。

## 性能

单次执行 p50 约 766ms（Windows + Docker Desktop + WSL2 实测）：

```
create 144ms · start 223ms · python 启动 312ms · 收日志 47ms · 销毁 40ms
```

只有 create / start 能通过预热池省掉，python 启动的 312ms 是硬成本。

| 模式 | 顺序 p50 | 24 并发 RPS |
|---|---|---|
| 冷路径 | 833 ms | 2.4 |
| 池化 size=8 | — | 3.9 |

预热池默认关闭（`SANDBOX_POOL_SIZE=0`）。打开后仍是一个容器只跑一次：预创建并启动的空容器，用 `docker exec` 送代码进去，跑完销毁。代价是 OOM 判定从 `OOMKilled` 变成 exit=137 的启发式判断。

本机 50 并发会把 Docker Desktop 的 daemon 压到无响应，更高并发需要换 Linux 宿主机。

## 接入 Agent

- **MCP**：`python -m app.mcp_server`（stdio），提供 `execute_python` 和 `sandbox_limits` 两个工具。Pi 挂载：`pi mcp add sandbox -- <python> -m app.mcp_server`
- **OpenAI function calling**：把 `app/tools.py` 的 `OPENAI_TOOL` 传给 `tools=[...]`，返回的 tool_call 交给 `dispatch(name, args)`
- **HTTP**：直接调 `/v1/execute`

演示脚本：

```powershell
python scripts/demo.py                # 端到端演示，输出写到 docs/demo.md
python scripts/demo.py --full         # 另加 MCP、池化、并发对比
python scripts/agent_demo.py --offline
```

## 已知限制

- 单机部署：配额在进程内内存里，多副本需要挪到 Redis
- seccomp 用 Docker 默认 profile
- 只支持 Python
- 共享内核：不防容器逃逸、内核提权这类攻击。要更强隔离设 `SANDBOX_RUNTIME=runsc`（需另装 gVisor，本机未实测）
- 没有结果落库和查询接口；审计可选写 JSONL，无保留策略
- 50 并发以上需换 Linux 宿主机（Docker Desktop 的 daemon 会无响应）

## 目录

```
app/policy.py     AST 白名单
app/executor.py   容器隔离执行 + 容器内 builtins 收窄
app/pool.py       预热容器池（SANDBOX_POOL_SIZE）
app/service.py    执行服务（HTTP / MCP / function calling 共用）
app/quota.py      租户并发 + 滑动窗口限速 + 有界租户表
app/audit.py      审计记录（JSONL）
app/main.py       FastAPI 接口
app/mcp_server.py MCP server（stdio）
app/tools.py      function calling schema + 分派
app/config.py     全部配置项

tests/            单元 + 集成 + 逃逸用例（含 escape_kit.py 越狱前缀）
scripts/          demo / agent_demo / threat_report / bench / bench_pool
sandbox_image/    可选：带 pandas / numpy 的镜像 Dockerfile
docs/             实测输出（demo.md、demo-full.md、threat-report.md）
```

## 测试与 CI

```
125 passed
```

CI 三个 job：`lint`（ruff）、`unit`（不依赖 Docker，Python 3.11 / 3.12 / 3.13）、`isolation`（真跑容器：全套用例 + 冷启动基线 + 威胁报告）。

MIT License
