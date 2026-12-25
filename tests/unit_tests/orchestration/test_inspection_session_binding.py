# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""巡检批次的会话绑定：治理助手会话、发起会话删除标记，以及落库时保留绑定。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access import db_connector as real_dc
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.governance import inspection_api
from dataswarm.knowledge.engine.governance import inspection_service as svc
from dataswarm.knowledge.service.v1 import router
from dataswarm.knowledge.service.v1.domains import inspection  # noqa: F401 —— 显式导入，登记巡检接口
from dataswarm.knowledge.service.v1.request import V1Request
from tests.unit_tests.knowledge_engine.v1.edke_helpers import data_of, memory_store

_DDL = Path(__file__).resolve().parents[3] / "deploy" / "schema" / "ddl"


@pytest.fixture
def meta_ref(monkeypatch, tmp_path) -> str:
    ref = f"sqlite://{(tmp_path / 'meta.db').as_posix()}"
    for table in ("dw_inspection_runs", "dw_inspection_findings"):
        real_dc.execute(ref, (_DDL / f"{table}.ddl.sqlite.sql").read_text(encoding="utf-8"), commit=True)
    monkeypatch.setattr(svc, "dc", real_dc)
    svc._runs_columns_ensured.clear()
    yield ref
    svc._runs_columns_ensured.clear()


def _persist(ref: str, status: str, session_id: str = "s-origin") -> None:
    result = {
        "meta": {
            "run_id": "run-1",
            "db": "sqlite:///biz.db",
            "run_at": "2026-12-14T10:00:00",
            "session_id": session_id,
            "workspace_id": "ws-a",
        },
        "status": status,
    }
    if status != "running":
        result["finished_at"] = "2026-12-14T10:05:00"
    assert svc.persist_run(result, meta_db_ref=ref)["status"] == "ok"


def _run(ref: str) -> dict:
    runs = svc.list_runs(ref, workspace_id="ws-a")
    assert len(runs) == 1
    return runs[0]


def test_final_persist_keeps_assistant_session(meta_ref):
    _persist(meta_ref, "running")
    out = svc.bind_assistant_session(meta_ref, "run-1", "s-gov")
    assert out == {"status": "ok", "run_id": "run-1", "assistant_session_id": "s-gov", "affected_rows": 1}

    _persist(meta_ref, "success")

    run = _run(meta_ref)
    assert run["status"] == "success"
    assert run["assistant_session_id"] == "s-gov"
    assert run["session_id"] == "s-origin"
    assert run["origin_session_deleted_at"] == ""


def test_final_persist_keeps_bound_origin_when_pipeline_has_none(meta_ref):
    _persist(meta_ref, "running", session_id="")
    assert svc.bind_session(meta_ref, "run-1", "s-current")["affected_rows"] == 1

    _persist(meta_ref, "success", session_id="")

    assert _run(meta_ref)["session_id"] == "s-current"


def test_mark_origin_deleted_clears_session_and_survives_final_persist(meta_ref):
    _persist(meta_ref, "running")
    out = svc.mark_origin_session_deleted(meta_ref, "run-1", "s-origin", deleted_at="2026-12-14T11:00:00")
    assert out["affected_rows"] == 1
    assert out["origin_session_deleted_at"] == "2026-12-14T11:00:00"

    _persist(meta_ref, "success")

    run = _run(meta_ref)
    assert run["session_id"] == ""
    assert run["origin_session_deleted_at"] == "2026-12-14T11:00:00"


def test_mark_origin_deleted_ignores_other_session(meta_ref):
    _persist(meta_ref, "success")
    out = svc.mark_origin_session_deleted(meta_ref, "run-1", "s-other")
    assert out["affected_rows"] == 0
    assert out["origin_session_deleted_at"] == ""
    assert _run(meta_ref)["session_id"] == "s-origin"


def test_bind_session_skips_run_with_deleted_origin(meta_ref):
    _persist(meta_ref, "success")
    svc.mark_origin_session_deleted(meta_ref, "run-1", "s-origin")

    out = svc.bind_session(meta_ref, "run-1", "s-current")

    assert out["status"] == "ok"
    assert out["affected_rows"] == 0
    assert _run(meta_ref)["session_id"] == ""


def test_binding_functions_reject_empty_args(meta_ref):
    for fn in (svc.bind_assistant_session, svc.mark_origin_session_deleted):
        assert fn(meta_ref, "", "s")["status"] == "failed"
        assert fn(meta_ref, "run-1", "")["status"] == "failed"


def test_existing_table_gets_binding_columns(monkeypatch, tmp_path):
    """元库里已有的批次表没有绑定列时，首次落库补列。"""
    ref = f"sqlite://{(tmp_path / 'old.db').as_posix()}"
    ddl = (_DDL / "dw_inspection_runs.ddl.sqlite.sql").read_text(encoding="utf-8")
    old_ddl = "\n".join(
        line
        for line in ddl.splitlines()
        if "assistant_session_id" not in line and "origin_session_deleted_at" not in line
    )
    real_dc.execute(ref, old_ddl, commit=True)
    real_dc.execute(ref, (_DDL / "dw_inspection_findings.ddl.sqlite.sql").read_text(encoding="utf-8"), commit=True)
    monkeypatch.setattr(svc, "dc", real_dc)
    svc._runs_columns_ensured.clear()

    _persist(ref, "success")
    assert svc.bind_assistant_session(ref, "run-1", "s-gov")["affected_rows"] == 1
    assert _run(ref)["assistant_session_id"] == "s-gov"
    svc._runs_columns_ensured.clear()


# --------------------------------------------------------------------------
# HTTP 路由
# --------------------------------------------------------------------------
_RUNS = "/v1/workspaces/ws-a/inspection-runs"


@pytest.fixture
def workspace(monkeypatch):
    """测试进程的数据目录里没有登记工作空间：替身出一个 ``ws-a``。"""
    context = workspace_context.WorkspaceContext("ws-a", "测试工作空间", "", "sqlite:///unused.db")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)


def _post(path: str, body, monkeypatch, *, meta=("sqlite:///meta.db", None)) -> tuple[int, dict]:
    """经 /v1 路由调用会话绑定接口：替换引擎的元库解析，幂等记录放内存。"""
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    monkeypatch.setattr(inspection_api, "meta_ref", lambda workspace_id=None: meta)
    with memory_store():
        response = router.dispatch(V1Request(
            method="POST",
            path=path,
            raw_body=raw,
            headers={"content-type": "application/json", "idempotency-key": "binding-1"},
        ))
    return response.status, response.body


def test_assistant_session_route(monkeypatch, workspace):
    calls = []

    def fake_bind(ref, run_id, sid):
        calls.append((ref, run_id, sid))
        return {"status": "ok", "run_id": run_id, "assistant_session_id": sid, "affected_rows": 1}

    monkeypatch.setattr(svc, "bind_assistant_session", fake_bind)
    status, payload = _post(f"{_RUNS}/run-1:assistant-session", {"session_id": "s-gov"}, monkeypatch)
    assert status == 200
    assert data_of(payload) == {
        "run_id": "run-1", "assistant_session_id": "s-gov", "affected_rows": 1, "workspace_id": "ws-a",
    }
    assert calls == [("sqlite:///meta.db", "run-1", "s-gov")]


def test_origin_session_deleted_route(monkeypatch, workspace):
    monkeypatch.setattr(
        svc,
        "mark_origin_session_deleted",
        lambda ref, run_id, sid: {
            "status": "ok",
            "run_id": run_id,
            "origin_session_deleted_at": "2026-12-14T11:00:00",
            "affected_rows": 1,
        },
    )
    status, payload = _post(f"{_RUNS}/run-1:origin-session-deleted", {"session_id": "s-origin"}, monkeypatch)
    assert status == 200
    assert data_of(payload)["origin_session_deleted_at"] == "2026-12-14T11:00:00"


@pytest.mark.parametrize(
    ("path", "body", "status", "code"),
    [
        # 缺 session_id：请求体校验拒绝（旧实现 400 session_id_required）
        (f"{_RUNS}/run-1:assistant-session", {}, 422, "VALIDATION_FAILED"),
        (f"{_RUNS}/run-1:assistant-session", b"{", 400, "INVALID_JSON"),
        (f"{_RUNS}/..%2F:assistant-session", {"session_id": "s"}, 400, "INSPECTION_INVALID_RUN_ID"),
    ],
)
def test_binding_routes_reject_bad_requests(monkeypatch, workspace, path, body, status, code):
    got_status, payload = _post(path, body, monkeypatch)
    assert got_status == status
    assert payload["error"]["code"] == code


def test_binding_route_reports_missing_metadata_db(monkeypatch, workspace):
    status, payload = _post(
        f"{_RUNS}/run-1:assistant-session",
        {"session_id": "s"},
        monkeypatch,
        meta=(None, inspection_api.ErrorCode.METADATA_DB_NOT_CONFIGURED),
    )
    assert status == 400
    assert payload["error"]["code"] == inspection_api.ErrorCode.METADATA_DB_NOT_CONFIGURED
