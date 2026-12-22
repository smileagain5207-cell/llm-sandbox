"""残留容器回收（需要 Docker）。

场景：进程被 kill -9 时，正在跑的容器没人删（finally 没机会执行）。
服务启动时 `reap_stale()` 删掉带标签且超龄的容器。
"""
from __future__ import annotations

import time

import pytest
from docker.errors import NotFound

from app.executor import EMPTY_INPUT_ENV, reap_stale_containers

pytestmark = pytest.mark.escape


def _make_old_container(executor):
    """建一个带标签但没跑起来的容器，模拟「上个进程留下的残骸」。"""
    kwargs = executor._create_kwargs(["sleep", "30"], EMPTY_INPUT_ENV, 1000)
    return executor.client.containers.create(**kwargs)


def test_reap_deletes_stale_labelled_container(executor, no_leftover_containers):
    c = _make_old_container(executor)
    assert c.status == "created"

    removed = reap_stale_containers(executor.client, max_age_s=0)
    assert removed >= 1

    with pytest.raises(NotFound):
        executor.client.containers.get(c.id)


def test_reap_keeps_fresh_containers(executor, no_leftover_containers):
    c = _make_old_container(executor)
    try:
        removed = reap_stale_containers(executor.client, max_age_s=3600)
        assert removed == 0
        assert executor.client.containers.get(c.id).id == c.id
    finally:
        c.remove(force=True)


def test_reap_ignores_containers_without_label(executor, no_leftover_containers):
    """不能把别人（其它服务）的容器删了 —— 只认 app=llm-sandbox 这个标签。"""
    c = executor.client.containers.create(
        image=executor.image, command=["sleep", "30"], labels={"app": "other-service"},
    )
    try:
        reap_stale_containers(executor.client, max_age_s=0)
        assert executor.client.containers.get(c.id).id == c.id
    finally:
        c.remove(force=True)


def test_reap_is_fast_enough_for_startup(executor, no_leftover_containers):
    """启动时调用，不能把启动拖慢（列表操作 + 无容器可删时几乎为零）。"""
    t0 = time.monotonic()
    reap_stale_containers(executor.client, max_age_s=3600)
    assert time.monotonic() - t0 < 2.0
