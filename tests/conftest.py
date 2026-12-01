"""共享 fixture。Docker 不可用时整个执行类测试 skip（而不是 fail），
这样 CI 里没有 Docker 也能至少跑到静态策略的用例。"""
from __future__ import annotations

import pytest

from app.executor import SandboxExecutor, SandboxUnavailable


@pytest.fixture(scope="session")
def executor() -> SandboxExecutor:
    try:
        ex = SandboxExecutor()
    except SandboxUnavailable as e:
        pytest.skip(f"Docker 不可用，跳过执行类用例：{e}")
    ex.ensure_image()
    return ex


@pytest.fixture(scope="session")
def docker_client(executor: SandboxExecutor):
    return executor.client


@pytest.fixture()
def no_leftover_containers(docker_client):
    """每个用例结束后确认**本用例新创建的**容器没有残留。

    只比对前后差集，而不是要求全局为空：
      * 并行跑测试、或上一个进程刚结束还没清理完时，全局为空这个断言会误报；
      * 真正要保证的是「这次执行自己离开后没留下东西」。
    """
    before = {c.id for c in docker_client.containers.list(
        all=True, filters={"label": "app=llm-sandbox"})}
    yield
    after = {c.id for c in docker_client.containers.list(
        all=True, filters={"label": "app=llm-sandbox"})}
    new = after - before
    assert new == set(), f"本用例残留容器：{sorted(new)}"
