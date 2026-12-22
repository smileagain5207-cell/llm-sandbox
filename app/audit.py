"""最小审计记录：每次执行追加一行 JSON 到 `SANDBOX_AUDIT_LOG`（默认关闭）。

为什么是 JSONL 而不是数据库：单机部署、零外部依赖、能被 jq 或日志采集器直接吃。
审计是旁路 —— 写失败只记日志，不影响执行结果的返回。

记什么：谁（tenant）、什么时候、跑了什么（代码哈希，不存源码）、结果如何、被哪条规则拦下。
不存源码是有意的：审计日志本身也需要保护，存哈希能把「同一次提交」关联起来就够了。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any

from app import config

log = logging.getLogger("llm_sandbox.audit")

_lock = threading.Lock()


def code_fingerprint(code: str) -> str:
    """代码的短指纹。同样代码重试能对上是同一个值，不需要存原文。"""
    return hashlib.sha256(code.encode("utf-8", "replace")).hexdigest()[:16]


def record(*, tenant_id: str, code: str, result: dict[str, Any],
           violations: list[dict] | None = None) -> None:
    path = config.AUDIT_LOG
    if not path:
        return
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tenant": tenant_id,
        "code_fingerprint": code_fingerprint(code),
        "code_bytes": len(code.encode("utf-8", "replace")),
        "exit_code": result.get("exit_code"),
        "duration_ms": result.get("duration_ms"),
        "timed_out": bool(result.get("timed_out")),
        "oom_killed": bool(result.get("oom_killed")),
        "violations": len(violations or []),
    }
    line = json.dumps(entry, ensure_ascii=False)
    try:
        with _lock, open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:                      # 审计不能把执行带崩
        log.warning("audit 写入失败（不影响执行）：%s", e)
