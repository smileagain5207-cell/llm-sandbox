"""第二道防线：容器隔离执行（本仓库的核心，约 250 行）。

一次执行的生命周期：
    create（一次性容器，参数全在下面） → start → 轮询等待/超时 SIGKILL
    → 收 stdout/stderr（截断） → remove(force=True)

设计要点：
  * 容器**不复用**。池化能省冷启动，但会让「上一次执行留下的状态」泄漏到下一次，
    多租户场景下这是安全事故，不是性能优化。要池化必须配合「每租户独立容器池 + 执行后清理校验」。
  * 所有限额都在 create 时定死，运行期不可调 —— 避免「先跑起来再收紧」的窗口。
  * 不把宿主目录挂进来。输入走环境变量（base64 分片），输出走 stdout。
  * 用户代码不在裸命名空间里跑：`strict` 模式会先摘掉 eval/open/exec 等 builtins，
    再把用户代码 exec 进一份收窄过的 globals（见 `_BOOTSTRAP`）。这不是安全边界
    （想逃逸总有路，比如 `random._os`），是让「手滑」和「绕过静态检查的笨办法」先撞墙。

两种模式（`SANDBOX_MODE` 或 `SandboxExecutor(mode=...)`）：
    strict（默认）：用户代码跑在收窄 builtins 的命名空间里，看不到 `_os`/`_json`/`_b64`。
    debug        ：旧行为（prelude 直接拼在用户代码前面）—— 保留它是为了做对照实验：
                   `tests/test_jail.py::test_debug_mode_leaks_os_but_strict_does_not`
                   证明「同一个泄漏在两种模式下的差别」，而不是嘴上说收紧过。
"""
from __future__ import annotations

import base64
import contextlib
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import docker
import requests
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container
from docker.types import Ulimit

from app import config

VALID_MODES = ("strict", "debug")

# ── 输入传输 ────────────────────────────────────────────────
# 为什么不整块塞进一个环境变量：Linux 对**单个** argv/envp 字符串有 MAX_ARG_STRLEN
# （128KB）上限，超了 `container.start()` 不报错，容器里的 exec 直接失败：
#     exec /usr/local/bin/python: argument list too long   （exit=255）
# 实测 80KB input 能跑、100KB 就死 —— 也就是旧版 MAX_INPUT_BYTES=256KB 这个承诺是假的。
# 现在按 48KB 一片拆成 SANDBOX_INPUT_0..N，单片远低于 128KB，
# 总量受 ARG_MAX（默认约 2MB）约束，所以 config.MAX_INPUT_BYTES 上限设在 1MiB。
CHUNK_CHARS = 48 * 1024
INPUT_PARTS_KEY = "SANDBOX_INPUT_PARTS"
INPUT_PART_PREFIX = "SANDBOX_INPUT_"

# 旧版单块环境变量的名字：仅用于 README/排错时对着旧日志看
LEGACY_INPUT_KEY = "SANDBOX_INPUT_B64"


def encode_input_env(input_data: Any) -> dict[str, str]:
    """把 input_data 编码成分片环境变量。超上限抛 ValueError（HTTP 层翻成 413）。"""
    raw = b"null" if input_data is None else json.dumps(
        input_data, ensure_ascii=False).encode()
    if len(raw) > config.MAX_INPUT_BYTES:
        raise ValueError(f"input {len(raw)}B 超过 {config.MAX_INPUT_BYTES}B 上限")
    blob = base64.b64encode(raw).decode()
    parts = max(1, -(-len(blob) // CHUNK_CHARS))       # 向上取整，空输入也留一片
    env = {INPUT_PARTS_KEY: str(parts)}
    for i in range(parts):
        env[f"{INPUT_PART_PREFIX}{i}"] = blob[i * CHUNK_CHARS:(i + 1) * CHUNK_CHARS]
    return env


# 「没有输入」的编码（DATA == None）。预热池创建空容器时用它。
EMPTY_INPUT_ENV: dict[str, str] = encode_input_env(None)


def check_input_size(input_data: Any) -> None:
    """只做尺寸校验，不编码 —— 服务层在拿配额之前先问一次，省掉白占一个名额。"""
    if input_data is None:
        return
    size = len(json.dumps(input_data, ensure_ascii=False).encode())
    if size > config.MAX_INPUT_BYTES:
        raise ValueError(f"input {size}B 超过 {config.MAX_INPUT_BYTES}B 上限")


# ── 用户代码的包装 ──────────────────────────────────────────
# 这些 builtins 在 strict 模式下一律不给用户代码：能拿命名空间 / 能执行任意代码 / 能碰文件。
_STRIP_BUILTINS = (
    "eval", "exec", "compile", "open", "input",
    "globals", "locals", "vars", "getattr", "setattr", "delattr",
    "breakpoint", "help", "memoryview", "exit", "quit",
)

# 为什么能做到“全掉”而不会把 import 机制一起打死：
# 过滤的是 builtins 模块 `__dict__` 的**一份副本**（作为用户命名空间的
# `__builtins__`），**没有动全局的 builtins 模块**。importlib 自己解 builtin 名字时
# 用的是真模块（里面的 exec/compile/getattr 一个不少），所以 `import datetime`
# 这种要现场编译 .py 的模块照样能加载；用户代码片只能看到副本。
#
# 这个写法是踩过坑换来的，两条都可复现：
#   1) 先试的「直接 del 全局 builtins」→ `import datetime` 报 NameError: exec is not defined
#      （importlib 加载源码模块必须用 exec/compile）
#   2) 再试的「只在导入期间临时装回去 + 引用计数」→ 又要 rearm eval/globals，
#      越打越长，就是打地鼠。换成副本方案后一条都不要了。
# 一句不修饰的限定：这仍然不是安全边界 —— 想绕过总有路（`random._os`），
# 它挡的是「手滑」和「靠 builtins 赌一把」的笨办法，真正的边界在容器。
_ALLOWED_BUILTINS_OVERRIDE = "__import__"      # 唯一被替换而不是删掉的：换成白名单包装

_BOOTSTRAP = '''\
import base64 as _sb_b64, json as _sb_json, os as _sb_os, builtins as _sb_b
_sb_exec = exec
_sb_parts = int(_sb_os.environ.get({parts_key!r}) or "0", 10)
_sb_blob = "".join(
    _sb_os.environ.get({prefix!r} + str(_i), "") for _i in range(_sb_parts)
)
_sb_data = _sb_json.loads(_sb_b64.b64decode(_sb_blob)) if _sb_blob else None
_sb_allowed = frozenset({allowed!r})
_sb_real_import = _sb_b.__import__


def _sb_import(name, globals=None, locals=None, fromlist=(), level=0):
    # Allow-list wrapper: catches module names the static policy never saw
    # (dynamically built strings) and the `import os` case if policy is bypassed.
    _root = name.split(".")[0]
    if _root not in _sb_allowed:
        raise ImportError("module %r is not allowed in sandbox" % (_root,))
    return _sb_real_import(name, globals, locals, fromlist, level)


# A *copy* of the builtins module minus the dangerous names. The real builtins
# module is left untouched on purpose: importlib resolves builtin names from it
# (exec/compile/getattr when loading a .py module), so mutating it would break
# `import datetime` and friends. Only user code sees this copy.
_sb_safe = {{_k: _v for _k, _v in _sb_b.__dict__.items() if _k not in {strip!r}}}
_sb_safe["__import__"] = _sb_import
_sb_ns = {{"__builtins__": _sb_safe, "__name__": "__main__", "DATA": _sb_data}}
_sb_exec({code!r}, _sb_ns)
'''

# debug 模式：旧行为 —— prelude 直接拼在用户代码前面。`_os` / `_json` / `_b64`
# 三个名字会留在用户命名空间里，用户代码 `print(_os.getpid())` 静态策略零违规。
# 注：整段生成物刻意保持纯 ASCII（中文只放在本文件注释里），避免容器 locale 不同
# 导致 `python -c` 的 argv 解码出问题。
_LEGACY_PRELUDE = (
    "import base64 as _b64, json as _json, os as _os\n"
    "_parts = int(_os.environ.get({parts_key!r}) or '0', 10)\n"
    "_blob = ''.join(_os.environ.get({prefix!r} + str(_i), '') "
    "for _i in range(_parts))\n"
    "DATA = _json.loads(_b64.b64decode(_blob)) if _blob else None\n"
)


def sandbox_source(code: str, *, mode: str = "strict") -> str:
    """把用户代码包成最终交给 `python -c` 的程序文本。

    冷路径（本文件）和预热池（app/pool.py）共用这一份，避免两条路径的包装逻辑漂移 ——
    「安全相关的逻辑一旦有两条实现，迟早有一条会漏」。
    """
    if mode == "debug":
        return _LEGACY_PRELUDE.format(
            parts_key=INPUT_PARTS_KEY, prefix=INPUT_PART_PREFIX) + code
    if mode != "strict":
        raise ValueError(f"未知 mode {mode!r}，只支持 {VALID_MODES}")
    from app.policy import ALLOWED_MODULES
    return _BOOTSTRAP.format(
        parts_key=INPUT_PARTS_KEY,
        prefix=INPUT_PART_PREFIX,
        allowed=tuple(sorted(ALLOWED_MODULES)),
        strip=_STRIP_BUILTINS,
        code=code,
    )


class SandboxUnavailable(RuntimeError):
    """Docker 守护进程不可用 / 镜像缺失。"""


@dataclass
class ExecResult:
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    duration_ms: int = 0
    timed_out: bool = False
    oom_killed: bool = False
    truncated: dict[str, bool] = field(default_factory=dict)
    phases: dict[str, Any] = field(default_factory=dict)   # 各阶段耗时，排查性能用

    def parsed_stdout(self) -> Any:
        """把 stdout 当成 JSON 解析；解析不出来返回 None（不抛异常）。"""
        try:
            return json.loads(self.stdout)
        except (json.JSONDecodeError, TypeError):
            return None

    def as_dict(self) -> dict:
        return {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "oom_killed": self.oom_killed,
            "truncated": self.truncated,
        }


def _truncate(raw: bytes, limit: int) -> tuple[str, bool]:
    """按字节截断，但回退到 UTF-8 字符边界。

    直接 `raw[:limit].decode("utf-8", "replace")` 会把一个多字节能字符切成两半，
    末尾变成 U+FFFD（``）。中文输出里这很常见，对调用方来说也多了一个脏字符。
    """
    cut = len(raw) > limit
    if cut:
        end = limit
        while end > 0 and (raw[end] & 0xC0) == 0x80:    # 回退过掉续字节
            end -= 1
        raw = raw[:end]
    return raw.decode("utf-8", "replace"), cut


def _parse_docker_time(value: str) -> datetime | None:
    """Docker 的 Created 是 2024-01-01T12:00:00.123456789Z（纳秒），
    fromisoformat 对 9 位小数不一定吃得下，所以只取到秒。"""
    try:
        return datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None


def reap_stale_containers(client: docker.DockerClient, *, max_age_s: float) -> int:
    """删除带 app=llm-sandbox 标签、创建时间早于 max_age_s 秒的容器，返回删除数量。

    为何需要：进程被杀掉时，正在跑的那个容器没人删（finally 没机会执行）。
    服务启动时调一次。用**创建时间**而不是状态判断 —— 正在跑但也超龄的也是上一个
    进程留下的，单机部署下没有别的 owner。
    """
    removed = 0
    now = datetime.now(UTC)
    for c in client.containers.list(all=True, filters={"label": "app=llm-sandbox"}):
        created = _parse_docker_time(str(c.attrs.get("Created") or ""))
        if created is None or (now - created).total_seconds() < max_age_s:
            continue
        with contextlib.suppress(APIError, NotFound):
            c.kill()
        with contextlib.suppress(APIError, NotFound):
            c.remove(force=True)
            removed += 1
    return removed


class SandboxExecutor:
    def __init__(
        self,
        image: str | None = None,
        runtime: str | None = None,
        client: docker.DockerClient | None = None,
        mode: str | None = None,
    ) -> None:
        self.image = image or config.SANDBOX_IMAGE
        self.runtime = runtime or config.SANDBOX_RUNTIME
        self.mode = mode or config.SANDBOX_MODE
        if self.mode not in VALID_MODES:
            raise ValueError(f"未知 SANDBOX_MODE {self.mode!r}，只支持 {VALID_MODES}")
        try:
            self.client = client or docker.from_env(timeout=config.DOCKER_REQUEST_TIMEOUT)
            self.client.ping()
        except (DockerException, requests.exceptions.ConnectionError,
                requests.exceptions.ReadTimeout) as e:
            raise SandboxUnavailable(f"Docker 守护进程不可用：{e}") from e

    # ── 镜像 ────────────────────────────────────────────────
    def ensure_image(self) -> None:
        try:
            self.client.images.get(self.image)
        except ImageNotFound:
            try:
                self.client.images.pull(self.image)
            except (APIError, requests.exceptions.RequestException) as e:
                raise SandboxUnavailable(f"无法获取镜像 {self.image}：{e}") from e

    # ── 残留回收 ──────────────────────────────────────────
    def reap_stale(self, max_age_s: float | None = None) -> int:
        age = config.STALE_CONTAINER_AGE_S if max_age_s is None else max_age_s
        return reap_stale_containers(self.client, max_age_s=age)

    # ── 容器参数：所有加固都在这一处 ────────────────────────
    def _create_kwargs(self, command: list[str], input_env: dict[str, str],
                       timeout_ms: int) -> dict[str, Any]:
        """加固参数集中在这里：冷路径和预热池（app/pool.py）共用同一份，
        避免两条代码路径的安全策略漂移。"""
        kwargs: dict[str, Any] = {
            "image": self.image,
            "command": command,
            # 网络：断网。模型生成的代码没有任何理由需要外网。
            "network_mode": "none",
            # 文件系统：根只读，/tmp 给一块 noexec 的小 tmpfs（Python 需要临时目录）
            "read_only": True,
            "tmpfs": {"/tmp": f"rw,noexec,nosuid,nodev,size={config.TMPFS_SIZE_MB}m"},
            # 身份与能力：非 root，拔掉全部 capability，禁止提权
            "user": "65534:65534",
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            # 资源：内存（含 swap，防止换页逃逸限额）、CPU、PID、文件句柄
            "mem_limit": f"{config.MEMORY_MB}m",
            "memswap_limit": f"{config.MEMORY_MB}m",
            "nano_cpus": config.NANO_CPUS,
            "pids_limit": config.PIDS_LIMIT,
            "ulimits": [Ulimit(name="nofile",
                            soft=config.NOFILE_LIMIT,
                            hard=config.NOFILE_LIMIT)],
            # 环境：输入数据 + 确定性
            "environment": {
                **input_env,
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONHASHSEED": "0",
                "TZ": "UTC",
                # BLAS/OpenMP 线程数固定成 1：多线程归约顺序不同会让浮点结果末位漂移，
                # 同一份代码换台机器（核数不同）就跑不出同一个数。代价是数值计算变慢。
                "OPENBLAS_NUM_THREADS": config.BLAS_THREADS,
                "OMP_NUM_THREADS": config.BLAS_THREADS,
                "MKL_NUM_THREADS": config.BLAS_THREADS,
            },
            "working_dir": "/",
            "detach": True,
            "stdin_open": False,
            "tty": False,
            "labels": {"app": "llm-sandbox", "timeout_ms": str(timeout_ms),
                       "mode": self.mode},
        }
        if self.runtime:
            kwargs["runtime"] = self.runtime
        return kwargs

    def _create(self, program: str, input_env: dict[str, str],
                timeout_ms: int) -> Container:
        kwargs = self._create_kwargs(["python", "-I", "-u", "-c", program],
                                     input_env, timeout_ms)
        return self.client.containers.create(**kwargs)

    # ── 执行 ────────────────────────────────────────────────
    def run(
        self,
        code: str,
        *,
        input_data: Any = None,
        timeout_ms: int | None = None,
    ) -> ExecResult:
        timeout_ms = min(timeout_ms or config.DEFAULT_TIMEOUT_MS, config.MAX_TIMEOUT_MS)
        input_env = encode_input_env(input_data)     # 超上限 → ValueError → 413

        t_create = time.monotonic()
        program = sandbox_source(code, mode=self.mode)
        container = self._create(program, input_env, timeout_ms)
        started = time.monotonic()
        timed_out = False
        phases: dict[str, Any] = {"create_ms": int((started - t_create) * 1000),
                                  "start_ms": 0, "wait_ms": 0,
                                  "logs_ms": 0, "remove_ms": 0,
                                  "warm": False, "mode": self.mode}
        try:
            container.start()
            started_running = time.monotonic()
            phases["start_ms"] = int((started_running - started) * 1000)
            # 自己轮询而不是 container.wait(timeout=)：
            # 后者在 Docker Desktop / Windows 上偶发连接重置，且超时语义依赖 urllib3。
            deadline = started + timeout_ms / 1000
            while time.monotonic() < deadline:
                container.reload()
                if container.status in ("exited", "dead"):
                    break
                time.sleep(0.05)
            else:
                timed_out = True
                self._kill(container)

            finished = time.monotonic()
            phases["wait_ms"] = int((finished - started_running) * 1000)
            duration_ms = int((finished - started) * 1000)
            container.reload()
            state = container.attrs.get("State", {})

            stdout_raw = container.logs(stdout=True, stderr=False)
            stderr_raw = container.logs(stdout=False, stderr=True)
            phases["logs_ms"] = int((time.monotonic() - finished) * 1000)
            stdout, cut_out = _truncate(stdout_raw, config.MAX_STDOUT_BYTES)
            stderr, cut_err = _truncate(stderr_raw, config.MAX_STDERR_BYTES)

            return ExecResult(
                stdout=stdout,
                stderr=stderr,
                exit_code=state.get("ExitCode"),
                duration_ms=duration_ms,
                timed_out=timed_out,
                oom_killed=bool(state.get("OOMKilled")),
                truncated={"stdout": cut_out, "stderr": cut_err},
                phases=phases,
            )
        finally:
            t0 = time.monotonic()
            with contextlib.suppress(APIError):
                container.remove(force=True)
            # 这里改的是同一个 dict 对象，ExecResult 已经持有引用，所以返回值里能看到
            phases["remove_ms"] = int((time.monotonic() - t0) * 1000)

    @staticmethod
    def _kill(container: Container) -> None:
        with contextlib.suppress(APIError):
            container.kill()
        # 给 kill 一点时间落地，避免紧接着 reload 时还读到 running
        for _ in range(20):
            try:
                container.reload()
            except APIError:
                return
            if container.status in ("exited", "dead"):
                return
            time.sleep(0.05)
