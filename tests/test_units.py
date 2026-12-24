"""不需要 Docker 的小单元：输出截断、审计记录。"""
from __future__ import annotations

import json

from app import audit, config
from app.executor import ExecResult, _truncate


def test_truncate_keeps_ascii():
    assert _truncate(b"hello world", 5) == ("hello", True)
    assert _truncate(b"hi", 5) == ("hi", False)


def test_truncate_does_not_split_a_multibyte_char():
    """旧实现直接 raw[:limit].decode(...) 会把半个汉字变成 U+FFFD。"""
    raw = "你好世界".encode()            # 每个字 3 字节
    text, cut = _truncate(raw, 7)        # 7 = 两个完整字 + 1 字节
    assert cut is True
    assert text == "你好"
    assert "\ufffd" not in text


def test_truncate_exact_boundary_no_replacement():
    raw = "你好".encode()                # 6 字节
    text, cut = _truncate(raw, 6)
    assert (text, cut) == ("你好", False)


def test_truncate_all_cut():
    text, cut = _truncate("你".encode(), 1)
    assert cut is True
    assert text == ""


# ── 审计 ────────────────────────────────────────────────────


def test_audit_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "AUDIT_LOG", "")
    audit.record(tenant_id="t", code="print(1)", result={"exit_code": 0})
    assert list(tmp_path.iterdir()) == []


def test_audit_appends_one_json_line(tmp_path, monkeypatch):
    p = tmp_path / "audit.jsonl"
    monkeypatch.setattr(config, "AUDIT_LOG", str(p))

    audit.record(tenant_id="t1", code="import json\nprint(1)",
                 result={"exit_code": 0, "duration_ms": 12,
                         "timed_out": False, "oom_killed": False})
    audit.record(tenant_id="t1", code="import os",
                 result={"exit_code": None, "duration_ms": 0,
                         "timed_out": False, "oom_killed": False},
                 violations=[{"line": 1, "rule": "import", "detail": "x"}])

    lines = p.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    first, second = (json.loads(x) for x in lines)

    assert first["tenant"] == "t1"
    assert first["exit_code"] == 0
    assert first["violations"] == 0
    assert len(first["code_fingerprint"]) == 16
    assert "print(1)" not in json.dumps(first)      # 不存源码，只存指纹

    assert second["violations"] == 1
    assert second["exit_code"] is None


def test_audit_write_failure_does_not_raise(tmp_path, monkeypatch):
    """审计是旁路：写不进去（比如目录不存在）也不能让执行抛错。"""
    monkeypatch.setattr(config, "AUDIT_LOG", str(tmp_path / "nope" / "audit.jsonl"))
    audit.record(tenant_id="t", code="print(1)", result={"exit_code": 0})


def test_code_fingerprint_is_stable_and_short():
    a = audit.code_fingerprint("print(1)")
    assert a == audit.code_fingerprint("print(1)")
    assert a != audit.code_fingerprint("print(2)")
    assert len(a) == 16


# ── 服务层接审计（不需要 Docker） ────────────────────────────


class _StubExecutor:
    image = "stub"
    runtime = None
    mode = "strict"

    def __init__(self):
        self.calls = []

    def run(self, code, *, input_data=None, timeout_ms=None):
        self.calls.append(code)
        return ExecResult(stdout='{"ok": true}', exit_code=0, duration_ms=3,
                          truncated={"stdout": False, "stderr": False})


def test_service_audits_both_blocked_and_executed(tmp_path, monkeypatch):
    from app.quota import QuotaManager
    from app.service import SandboxService

    p = tmp_path / "audit.jsonl"
    monkeypatch.setattr(config, "AUDIT_LOG", str(p))
    svc = SandboxService(executor=_StubExecutor(),
                         quota=QuotaManager(tenant_concurrency=5, rate_limit=100))

    svc.execute("t1", "import os\nos.remove('/x')")            # 静态拦截
    svc.execute("t1", "print(1)")                              # 进执行器

    lines = [json.loads(x) for x in p.read_text(encoding="utf-8").strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["violations"] >= 1 and lines[0]["exit_code"] is None
    assert lines[1]["violations"] == 0 and lines[1]["exit_code"] == 0


# ── 服务关闭 / 池大小约束 ──────────────────────────────


def test_service_close_calls_executor_close_and_is_idempotent():
    from app.service import SandboxService

    class _Closable(_StubExecutor):
        def __init__(self):
            super().__init__()
            self.closed = 0

        def close(self):
            self.closed += 1

    ex = _Closable()
    svc = SandboxService(executor=ex)
    svc.close()
    svc.close()                                       # 第二次不该报错
    assert ex.closed == 1
    assert svc._executor is None


def test_effective_pool_size_is_capped_by_global_concurrency(monkeypatch):
    """池开多大就是多少常驻容器，不能超过全局并发上限。"""
    from app.service import effective_pool_size

    monkeypatch.setattr(config, "GLOBAL_MAX_CONCURRENCY", 8)
    assert effective_pool_size(0) == 0
    assert effective_pool_size(-1) == 0
    assert effective_pool_size(2) == 2
    assert effective_pool_size(8) == 8
    assert effective_pool_size(64) == 8
