# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""后台定时循环 jobs 的单测：逐个工作空间驱动三个定时任务，一个工作空间失败不影响其余。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine import jobs
from dataswarm.knowledge.engine.common import workspace_context as wc


@pytest.fixture()
def recorded(monkeypatch):
    """用记录调用的假函数替换三个定时任务和工作空间配置。

    进入、离开工作空间时真的设置和恢复上下文变量，这样任务函数里读到的
    「当前工作空间」和线上的行为一致。
    """
    calls: list[tuple] = []
    workspaces = [SimpleNamespace(workspace_id="ecommerce"), SimpleNamespace(workspace_id="bank")]

    def fake_set_current(workspace_id):
        calls.append(("enter", workspace_id))
        return wc._current_workspace_id.set(workspace_id)

    def fake_reset(token):
        calls.append(("leave", wc._current_workspace_id.get()))
        wc._current_workspace_id.reset(token)

    monkeypatch.setattr(jobs.release_binding_jobs, "tick", lambda ws: calls.append(("binding", ws)))
    monkeypatch.setattr(wc, "list_workspaces", lambda: workspaces)
    monkeypatch.setattr(wc, "set_current", fake_set_current)
    monkeypatch.setattr(wc, "reset", fake_reset)
    monkeypatch.setattr(
        jobs.semantic_scheduler, "tick", lambda now: calls.append(("daily", wc._current_workspace_id.get()))
    )
    monkeypatch.setattr(
        jobs.semantic_side_effects, "schedule", lambda ws: calls.append(("cleanup", wc._current_workspace_id.get(), ws))
    )
    monkeypatch.setattr(
        jobs.glossary_sync, "reconcile_tick", lambda: calls.append(("glossary", wc._current_workspace_id.get()))
    )
    monkeypatch.setattr(
        jobs.task_worker, "tick",
        lambda workspace_id=None, now=None: calls.append(("tasks", wc._current_workspace_id.get())),
    )
    monkeypatch.setattr(
        jobs.task_maintenance, "expire_artifacts",
        lambda now=None: calls.append(("artifacts", wc._current_workspace_id.get())),
    )
    monkeypatch.setattr(jobs.task_maintenance, "cleanup_orphan_objects", lambda: calls.append(("orphans",)))
    return calls


def test_tick_drives_all_three_jobs_in_each_workspace(recorded):
    now = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)

    jobs.tick(now)

    assert recorded == [
        ("enter", "ecommerce"),
        ("daily", "ecommerce"),
        ("cleanup", "ecommerce", "ecommerce"),
        ("glossary", "ecommerce"),
        ("tasks", "ecommerce"),
        ("binding", "ecommerce"),
        ("artifacts", "ecommerce"),
        ("leave", "ecommerce"),
        ("enter", "bank"),
        ("daily", "bank"),
        ("cleanup", "bank", "bank"),
        ("glossary", "bank"),
        ("tasks", "bank"),
        ("binding", "bank"),
        ("artifacts", "bank"),
        ("leave", "bank"),
        ("orphans",),
    ]
    assert wc._current_workspace_id.get() is None  # 一轮结束后不残留上下文


def test_tick_resets_context_even_when_a_workspace_fails(recorded, monkeypatch):
    """一个工作空间的任务抛错：上下文照常恢复，下一个工作空间照常执行。"""

    def tick_failing_in_ecommerce(now):
        if wc._current_workspace_id.get() == "ecommerce":
            raise RuntimeError("boom")
        recorded.append(("daily", wc._current_workspace_id.get()))

    monkeypatch.setattr(jobs.semantic_scheduler, "tick", tick_failing_in_ecommerce)

    jobs.tick()

    assert recorded == [
        ("enter", "ecommerce"),
        ("leave", "ecommerce"),  # 失败：跳过同工作空间的后续任务，上下文照常恢复
        ("enter", "bank"),
        ("daily", "bank"),
        ("cleanup", "bank", "bank"),
        ("glossary", "bank"),
        ("tasks", "bank"),
        ("binding", "bank"),
        ("artifacts", "bank"),
        ("leave", "bank"),
        ("orphans",),
    ]
    assert wc._current_workspace_id.get() is None


def test_start_is_idempotent_and_runs_in_daemon_thread(monkeypatch):
    started = []
    monkeypatch.setattr(jobs, "_started", False)
    monkeypatch.setattr(jobs, "_thread", None)
    monkeypatch.setattr(
        jobs.threading, "Thread", lambda **kw: (started.append(kw), SimpleNamespace(start=lambda: None))[1]
    )

    jobs.start()
    jobs.start()

    assert len(started) == 1
    assert started[0]["daemon"] is True
    assert started[0]["target"] is jobs._loop
    assert jobs._started is True


def test_loop_keeps_running_after_a_failed_tick(monkeypatch):
    """循环体：一轮失败只记日志，随后休眠并继续。第二轮用异常结束无限循环。"""
    rounds: list = []

    def fake_tick():
        rounds.append("tick")
        if len(rounds) > 1:
            raise KeyboardInterrupt  # 模拟进程退出，用来结束无限循环
        raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "tick", fake_tick)
    monkeypatch.setattr(jobs.time, "sleep", lambda seconds: rounds.append(("slept", seconds)))

    with pytest.raises(KeyboardInterrupt):
        jobs._loop()

    assert rounds == ["tick", ("slept", jobs._POLL_INTERVAL_S), "tick"]
