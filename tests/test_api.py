"""HTTP 层用例：鉴权、静态策略短路、正常执行、超时、配额。

用 TestClient 而不是真的起 uvicorn —— 断言的是接口契约，不是网络栈。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.quota import QuotaManager
from app.service import service

HEADERS = {"X-API-Key": "test-token"}


@pytest.fixture(scope="module")
def client(executor):
    config.API_TOKEN = "test-token"
    service._executor = executor          # 复用 session 级 executor，省掉重复拉镜像
    with TestClient(main.app) as c:
        yield c


@pytest.fixture()
def fresh_quota(monkeypatch):
    monkeypatch.setattr(service, "quota", QuotaManager(
        tenant_concurrency=2, rate_limit=3, window_s=10, global_concurrency=4))


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_requires_api_key(client):
    assert client.post("/v1/execute", json={"tenant_id": "t", "code": "print(1)"}).status_code == 401


def test_execute_happy_path(client):
    r = client.post("/v1/execute", headers=HEADERS, json={
        "tenant_id": "t1",
        "code": "import json\ntotal = sum(r['amount'] for r in DATA['rows'])\n"
                "print(json.dumps({'total': total}))",
        "input": {"rows": [{"amount": 1}, {"amount": 2}, {"amount": 4}]},
    })
    assert r.status_code == 200
    body = r.json()
    assert body["exit_code"] == 0
    assert body["result"] == {"total": 7}


def test_static_policy_short_circuits(client):
    """第一道防线命中时不该启动容器：duration 为 0，且返回 violations。"""
    r = client.post("/v1/execute", headers=HEADERS, json={
        "tenant_id": "t1", "code": "import os\nos.system('rm -rf /')",
    })
    body = r.json()
    assert body["exit_code"] is None
    assert body["duration_ms"] == 0
    assert body["result"]["violations"][0]["rule"] == "import"


def test_timeout_is_reported(client):
    r = client.post("/v1/execute", headers=HEADERS, json={
        "tenant_id": "t2", "code": "while True:\n    pass\n", "timeout_ms": 1200,
    })
    body = r.json()
    assert body["timed_out"] is True
    assert body["exit_code"] == 137


def test_code_too_large_is_rejected(client):
    r = client.post("/v1/execute", headers=HEADERS, json={
        "tenant_id": "t3", "code": "#" * (config.MAX_CODE_BYTES + 1),
    })
    assert r.status_code == 413


def test_input_too_large_is_rejected(client):
    """尺寸类校验要在拿配额、起容器之前就拒掉，且状态码是 413 而不是 200+容器报错。"""
    r = client.post("/v1/execute", headers=HEADERS, json={
        "tenant_id": "t3", "code": "print(1)",
        "input": {"blob": "x" * (config.MAX_INPUT_BYTES + 1024)},
    })
    assert r.status_code == 413
    assert "input" in r.json()["detail"]


def test_large_but_legal_input_survives_the_transport(client):
    """回归：旧版把 input 整块塞进一个环境变量，>~96KB 就 E2BIG（exit=255）。"""
    blob = "y" * (200 * 1024)
    r = client.post("/v1/execute", headers=HEADERS, json={
        "tenant_id": "big", "code": "print(len(DATA['blob']))",
        "input": {"blob": blob},
    })
    assert r.status_code == 200
    assert r.json()["exit_code"] == 0, r.json()["stderr"]
    assert r.json()["stdout"].strip() == str(len(blob))


def test_runtime_jail_applies_to_http_path(client):
    """静态策略看不见 `_os`，所以这条只能靠容器内层捕 —— 走完整 HTTP 链路验证。"""
    r = client.post("/v1/execute", headers=HEADERS, json={
        "tenant_id": "jail", "code": "print(_os.getpid())",
    })
    body = r.json()
    assert body["exit_code"] != 0
    assert src_name_error(body["stderr"])
    assert body["stdout"].strip() == ""


def src_name_error(stderr: str) -> bool:
    return "NameError" in stderr


def test_rate_limit(client, fresh_quota):
    codes = [client.post("/v1/execute", headers=HEADERS, json={
        "tenant_id": "burst", "code": "print(1)",
    }).status_code for _ in range(4)]
    assert codes[-1] == 429, codes
    assert codes.count(200) == 3


def test_limits_endpoint_reports_quota(client):
    body = client.get("/v1/limits", headers=HEADERS).json()
    assert body["memory_mb"] == config.MEMORY_MB
    assert body["mode"] == config.SANDBOX_MODE
    assert body["max_input_bytes"] == config.MAX_INPUT_BYTES
    assert "quota" in body
    assert "queue_wait_ms" in body and "pool_size" in body
    assert body["max_total_memory_mb"] == (config.GLOBAL_MAX_CONCURRENCY
                                           * config.MEMORY_MB)
    assert body["quota"]["rate_window"] == "sliding"
