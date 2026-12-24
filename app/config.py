"""全局配置：所有限额都在这里，方便审计与调参。"""
import os


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


# ── 执行环境 ──────────────────────────────────────────────
# 默认用官方 slim 镜像（首次运行自动 pull，约 45 MB）。
# 需要 pandas/numpy 时构建 sandbox_image/Dockerfile 并把 SANDBOX_IMAGE 指向它。
SANDBOX_IMAGE = os.environ.get("SANDBOX_IMAGE", "python:3.12-slim")
SANDBOX_RUNTIME = os.environ.get("SANDBOX_RUNTIME")  # None → 用默认 runc；装好 gVisor 后可设 runsc
# strict（默认）：用户代码跑在摘掉 eval/open 等 builtins 的命名空间里
# debug        ：旧行为，保留作对照实验（见 app/executor.py 顶部）
SANDBOX_MODE = os.environ.get("SANDBOX_MODE", "strict")

# ── 单次执行的硬限额 ──────────────────────────────────────
MEMORY_MB = _int("SANDBOX_MEMORY_MB", 256)
NANO_CPUS = _int("SANDBOX_NANO_CPUS", 500_000_000)   # 0.5 core
PIDS_LIMIT = _int("SANDBOX_PIDS_LIMIT", 64)
NOFILE_LIMIT = _int("SANDBOX_NOFILE_LIMIT", 64)
TMPFS_SIZE_MB = _int("SANDBOX_TMPFS_MB", 32)

DEFAULT_TIMEOUT_MS = _int("SANDBOX_TIMEOUT_MS", 5_000)
MAX_TIMEOUT_MS = _int("SANDBOX_MAX_TIMEOUT_MS", 30_000)

# ── 输入输出上限 ──────────────────────────────────────────
MAX_CODE_BYTES = _int("SANDBOX_MAX_CODE_BYTES", 32 * 1024)
# input 走分片环境变量传输（单片 48KB），总量受 Linux ARG_MAX（约 2MB）约束：
# 1MiB 的 JSON base64 后约 1.37MB，仍在安全区间。再大请改走挂载/对象存储，不要硬顶上限。
MAX_INPUT_BYTES = _int("SANDBOX_MAX_INPUT_BYTES", 1024 * 1024)
MAX_STDOUT_BYTES = _int("SANDBOX_MAX_STDOUT_BYTES", 64 * 1024)
MAX_STDERR_BYTES = _int("SANDBOX_MAX_STDERR_BYTES", 2 * 1024)

# ── 接口鉴权 ──────────────────────────────────────────────
API_TOKEN = os.environ.get("API_TOKEN", "")

# ── Docker 客户端 ─────────────────────────────────────────
# 单次 API 请求超时：daemon 卡住时宁可报错，也不要把调用方挂死。
# 50 并发压测时实测到过 Docker Desktop daemon 无响应（见 README「并发上限」）。
DOCKER_REQUEST_TIMEOUT = float(os.environ.get("SANDBOX_DOCKER_TIMEOUT", 30))

# ── 配额（内存实现；多副本部署时换成 Redis） ──────────────
TENANT_MAX_CONCURRENCY = _int("TENANT_MAX_CONCURRENCY", 2)
TENANT_RATE_LIMIT = _int("TENANT_RATE_LIMIT", 10)          # 每个窗口允许的次数
TENANT_RATE_WINDOW_S = float(os.environ.get("TENANT_RATE_WINDOW_S", 10))
GLOBAL_MAX_CONCURRENCY = _int("GLOBAL_MAX_CONCURRENCY", 8)
# 租户表容量上限：tenant_id 来自请求体，没上限就是「谁都能把你的内存吃干净」。
# 满了之后只回收「没在跑、速率窗口已过期」的租户，不再收就 429。
MAX_TENANTS = _int("MAX_TENANTS", 10_000)

# ── 审计 ──────────────────────────────────────────────────
# 每次执行（包括被静态策略拒掉的）追一行 JSON。空字符串 = 关闭。
AUDIT_LOG = os.environ.get("SANDBOX_AUDIT_LOG", "")

# ── 启动回收 ──────────────────────────────────────────────
# 进程被杀掉时，正在跑的容器没人删。服务启动时回收带 app=llm-sandbox 标签、
# 创建时间早于这个秒数的容器（不判定状态：正在跑但也超龄的也是上一个进程留下的）。
STALE_CONTAINER_AGE_S = _int("SANDBOX_STALE_CONTAINER_AGE_S", 600)
REAP_ON_START = os.environ.get("SANDBOX_REAP_ON_START", "1").lower() not in ("0", "false")

# ── 可复现性 ──────────────────────────────────────────────
# 固定 BLAS / OpenMP 线程数：多线程浮点归约顺序不同会让末位漂移，
# 同一代码换台核数不同的机器就算不出同一个数。代价是数值计算变慢。
BLAS_THREADS = os.environ.get("SANDBOX_BLAS_THREADS", "1")

# ── 排队等待 ──────────────────────────────────────────────
# 并发已满时最多等多久再 429（毫秒）。0 = 立刻拒（默认，保持旧行为）。
# 只对并发排队：速率超限等多久都一样（要等窗口滑动）。
QUEUE_WAIT_MS = _int("SANDBOX_QUEUE_WAIT_MS", 0)
MAX_QUEUE_WAIT_MS = _int("SANDBOX_MAX_QUEUE_WAIT_MS", 30_000)
