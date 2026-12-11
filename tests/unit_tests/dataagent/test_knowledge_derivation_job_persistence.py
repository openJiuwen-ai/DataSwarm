# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""知识派生任务状态落盘：进程重启后仍能读回上次的任务状态。

重启用「清空进程内 ``_JOBS`` + 换一个进程标记」模拟：落盘记录还在，写它的进程已经不在。
"""

from __future__ import annotations

import time

import pytest

from dataswarm.knowledge.engine.knowledge import derivation_job_store, schema_enrichment
from tests.unit_tests.dataagent.test_schema_enrichment import _prepare

WORKSPACE = "ws-test"
SOURCE = "src-a"
DB_REF = "mysql://source_a"


class _DeferredThread:
    """提交后不真正启动线程：任务停在 queued，模拟重启前还没跑完。"""

    def __init__(self, *, target, args, **_kwargs):
        self.target, self.args = target, args

    def start(self):
        pass


def _restart(monkeypatch):
    schema_enrichment._JOBS.clear()
    monkeypatch.setattr(derivation_job_store, "PROCESS_OWNER", "restarted-process")


def _wait_finished(source_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = schema_enrichment.job_status(WORKSPACE, source_id)
        if job and job["status"] not in {"queued", "running"}:
            return job
        time.sleep(0.02)
    pytest.fail(f"派生任务未在 {timeout}s 内结束: {schema_enrichment.job_status(WORKSPACE, source_id)}")


def test_finished_job_and_its_failure_reason_survive_restart(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)

    def fail(*_args):
        raise ConnectionError("mysql://user:secret@host/db")

    monkeypatch.setattr(schema_enrichment, "_run_inner", fail)
    assert schema_enrichment.submit(WORKSPACE, db_ref=DB_REF, source_id=SOURCE) == {"status": "queued"}
    before = _wait_finished(SOURCE)
    assert before["status"] == "failed" and "connection_failed" in before["error"]

    _restart(monkeypatch)
    after = schema_enrichment.derivation_status(WORKSPACE, SOURCE)
    assert after["status"] == "failed"
    assert after["error"] == before["error"], "重启后仍要看到上次的失败原因"
    assert after["finished_at"] == before["finished_at"]
    assert "secret" not in str(after)
    # 不指定数据源时取该工作空间最近的任务（与进程内 _JOBS[workspace_id] 别名同义）
    assert schema_enrichment.derivation_status(WORKSPACE)["error"] == before["error"]


def test_job_left_unfinished_by_a_dead_process_reads_back_as_interrupted(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(schema_enrichment.threading, "Thread", _DeferredThread)
    assert schema_enrichment.submit(WORKSPACE, db_ref=DB_REF, source_id=SOURCE) == {"status": "queued"}
    assert derivation_job_store.load(WORKSPACE, SOURCE)["status"] == "queued"

    _restart(monkeypatch)
    job = schema_enrichment.job_status(WORKSPACE, SOURCE)
    assert job["status"] == "failed"
    assert job["error"] == derivation_job_store.INTERRUPTED_ERROR
    assert job["interrupted"] is True and job["finished_at"]
    # 判定结果写回元库：再读不再重复判定，状态稳定
    again = derivation_job_store.load(WORKSPACE, SOURCE)
    assert again["status"] == "failed" and "interrupted" not in again
    # 前端按失败显示重试按钮；重试能正常提交，不会被旧记录当成「运行中」挡住
    assert schema_enrichment.submit(WORKSPACE, db_ref=DB_REF, source_id=SOURCE) == {"status": "queued"}
    assert schema_enrichment.derivation_status(WORKSPACE, SOURCE)["status"] == "queued"


def test_live_process_does_not_mark_its_own_job_interrupted(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(schema_enrichment.threading, "Thread", _DeferredThread)
    schema_enrichment.submit(WORKSPACE, db_ref=DB_REF, source_id=SOURCE)
    schema_enrichment._JOBS.clear()  # 只丢内存，进程标记不变
    assert schema_enrichment.job_status(WORKSPACE, SOURCE)["status"] == "queued"


def test_every_state_change_is_written_through(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(schema_enrichment.threading, "Thread", _DeferredThread)
    schema_enrichment.submit(WORKSPACE, db_ref=DB_REF, source_id=SOURCE)
    token = schema_enrichment._ACTIVE_SOURCE.set(SOURCE)
    try:
        schema_enrichment._update(WORKSPACE, status="running", phase="enrich", tables_total=3, tables_done=1,
                                  failed_tables=["orders: timeout"])
    finally:
        schema_enrichment._ACTIVE_SOURCE.reset(token)
    stored = derivation_job_store.load(WORKSPACE, SOURCE)
    assert stored["status"] == "running" and stored["phase"] == "enrich"
    assert (stored["tables_done"], stored["tables_total"]) == (1, 3)
    assert stored["failed_tables"] == ["orders: timeout"]


def test_no_job_anywhere_is_still_idle(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    assert schema_enrichment.job_status(WORKSPACE, SOURCE) is None
    assert schema_enrichment.derivation_status(WORKSPACE, SOURCE)["status"] == "idle"


def test_unwritable_job_table_does_not_break_the_job(monkeypatch, tmp_path):
    """落盘尽力而为：元库里没有这张表（或写不进去）时任务照常排队、内存状态照常可读。"""
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(schema_enrichment.threading, "Thread", _DeferredThread)
    monkeypatch.setattr(derivation_job_store, "_TABLE", "dw_table_not_created_yet")
    assert derivation_job_store.save(WORKSPACE, SOURCE, {"status": "queued"}) is False
    assert derivation_job_store.load(WORKSPACE, SOURCE) is None
    assert schema_enrichment.submit(WORKSPACE, db_ref=DB_REF, source_id=SOURCE) == {"status": "queued"}
    assert schema_enrichment.job_status(WORKSPACE, SOURCE)["status"] == "queued"


def test_unreachable_metadata_store_leaves_caller_workspace_untouched(monkeypatch):
    """连不上元库时读写都降级，且调用方的工作空间上下文原样恢复（请求线程会被复用）。"""
    from dataswarm.knowledge.engine.common import meta_db as orch_db
    from dataswarm.knowledge.engine.common import workspace_context

    def unreachable():
        raise ConnectionError("metadata store down")

    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: None)
    monkeypatch.setattr(orch_db, "_connect", unreachable)
    token = workspace_context.set_current("caller-ws")
    try:
        assert derivation_job_store.load("other-ws", SOURCE) is None
        assert derivation_job_store.save("other-ws", SOURCE, {"status": "running"}) is False
        assert workspace_context.selected_workspace_id() == "caller-ws"
    finally:
        workspace_context.reset(token)
    assert workspace_context.selected_workspace_id() is None
