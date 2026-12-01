"""预热容器池的用例：性能是次要的，**不变式**才是重点。

要证明三件事：
  1. 一个容器只被执行一次（两次执行必然是两个不同容器）
  2. 执行之间没有状态泄漏（/tmp 里写的文件不会出现在下一次执行里）
  3. 超时 / OOM 在池化路径上照样收得住，且不留残骸
"""
from __future__ import annotations

import time

import pytest
from escape_kit import PREAMBLE

from app.pool import PooledExecutor

pytestmark = pytest.mark.escape


@pytest.fixture(scope="module")
def pool(executor):
    ex = PooledExecutor(size=2, async_teardown=True)
    ex.ensure_image()
    time.sleep(1.0)                 # 等预热线程把容器建起来
    yield ex
    ex.close()


def test_pool_serves_from_warm_queue(pool):
    res = pool.run("print('warm')")
    assert res.stdout.strip() == "warm"
    assert res.phases.get("warm") is True, f"没命中预热池：{res.phases}"
    assert pool.stats()["hits"] >= 1


def test_each_execution_gets_a_fresh_container(pool):
    """同一段代码连跑两次，必须是两个不同容器 —— 这就是「不复用」的证据。"""
    pool.run("print(1)")
    pool.run("print(2)")
    ids = pool.served_ids()[-2:]
    assert len(set(ids)) == 2, f"同一个容器被用了两次：{ids}"


def test_no_state_leak_between_executions(pool):
    first = pool.run(
        PREAMBLE + "_open('/tmp/leak.txt', 'w').write('secret')\nprint('wrote')"
    )
    assert first.exit_code == 0
    second = pool.run(
        PREAMBLE + "print('EXISTS', os.path.exists('/tmp/leak.txt'))"
    )
    assert "EXISTS False" in second.stdout, "池化容器被复用了！这是安全事故"


def test_timeout_still_bounded(pool):
    res = pool.run("while True:\n    pass\n", timeout_ms=800)
    assert res.timed_out is True
    assert res.exit_code == 137
    assert res.duration_ms >= 700


# OOM 在池化路径上的行为与冷路径差异较大（PID 1 是 hold 进程，容器不会整体退出），
# 完整验证在 tests/test_escape.py::test_memory_bomb（冷路径，2 秒内完成）。
# 这里只保证池化路径不会挂死。
def test_oom_does_not_hang_pool(pool):
    res = pool.run("hog = []\nwhile True:\n    hog.append(bytearray(8 * 1024 * 1024))",
                   timeout_ms=6000)
    assert res.exit_code in (1, 137) or res.oom_killed or res.timed_out


def _sandbox_ids(docker_client) -> set[str]:
    return {c.id for c in docker_client.containers.list(all=True,
                                                       filters={"label": "app=llm-sandbox"})}


def test_pool_leaves_no_containers(pool, docker_client):
    """池子只能留下 size 个 hold 容器，跑过用户代码的容器必须销毁。"""
    before = _sandbox_ids(docker_client)
    assert pool.run("print('ok')").exit_code == 0
    time.sleep(1.2)                 # 等异步销毁
    new = _sandbox_ids(docker_client) - before
    assert len(new) <= pool.size, f"多出了 {len(new)} 个容器：{new}"


def test_stats_shape(pool):
    s = pool.stats()
    assert s["size"] == 2
    assert "hits" in s and "misses" in s
