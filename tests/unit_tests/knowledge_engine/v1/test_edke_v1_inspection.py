# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的巡检接口。数据目录指到临时目录，巡检子进程用替身：不启动真实进程，不写数据目录。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, SourceNotFoundError
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.datasource import access
from dataswarm.knowledge.engine.governance import inspection_api, inspection_service
from dataswarm.knowledge.service.v1 import errors as v1_errors
from dataswarm.knowledge.service.v1 import openapi
from dataswarm.knowledge.service.v1.domains import inspection  # noqa: F401 —— 显式导入，登记巡检接口
from dataswarm.knowledge.service.v1.request import Principal
from dataswarm.knowledge.service.v1.router import ROUTER
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, call_on, data_of

WS = "ws-a"
BASE = f"/v1/workspaces/{WS}"
_ROOT = "/v1/workspaces/{workspace_id}"
CODE = inspection_api.ErrorCode

_LEGACY = {
    "GET /api/inspection/runs", "POST /api/inspection/runs",
    "GET /api/inspection/runs/{run_id}", "GET /api/inspection/runs/{run_id}/manifest",
    "GET /api/inspection/{dimension}",
    "GET /api/inspection/findings", "GET /api/inspection/findings/{uid}",
    "GET /api/inspection/fix/plan", "POST /api/inspection/fix/plan", "POST /api/inspection/fix/context",
    "POST /api/inspection/fix/execute",
    "POST /api/inspection/persist", "POST /api/inspection/fix/persist",
    "POST /api/inspection/runs/{run_id}/bind-session",
    "POST /api/inspection/runs/{run_id}/assistant-session",
    "POST /api/inspection/runs/{run_id}/origin-session-deleted",
}

# 有副作用的 POST：要带 Idempotency-Key
_WRITES = {
    "POST /inspection-runs", "POST /inspection-fix-plans", "POST /inspection-results:persist",
    "POST /inspection-fixes:persist", "POST /inspection-runs/{run_id}:bind-session",
    "POST /inspection-runs/{run_id}:assistant-session", "POST /inspection-runs/{run_id}:origin-session-deleted",
}


def _code(payload: dict) -> str:
    return payload["error"]["code"]


def _write(path: Path, payload: dict, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _touch(path: Path) -> Path:
    """放一个空的本地数据库文件（建好上级目录）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


class _FakeProcess:
    """替身巡检子进程：``running`` 为假时表示已经退出。"""

    def __init__(self, running: bool = True) -> None:
        self.running = running

    def poll(self) -> int | None:
        return None if self.running else 0


@pytest.fixture(autouse=True)
def workspace(monkeypatch):
    """测试进程的数据目录是空的，没有登记任何工作空间：替身出一个 ``ws-a``，别的工作空间一律「不存在」。"""
    context = workspace_context.WorkspaceContext(WS, "测试工作空间", "", "sqlite:///unused.db")

    def resolve(workspace_id=None):
        if workspace_id not in (None, WS):
            raise workspace_context.WorkspaceNotFound(f"unknown workspace_id {workspace_id!r} (available: {WS})")
        return context

    monkeypatch.setattr(workspace_context, "resolve", resolve)


@pytest.fixture
def roots(monkeypatch, tmp_path):
    """把巡检的数据目录指到临时目录；用例之间不共享进程登记表。"""
    root = tmp_path / "artifact" / "inspection"
    monkeypatch.setattr(inspection_api, "project_root", lambda: tmp_path)
    monkeypatch.setattr(inspection_api, "inspection_processes", {})
    return SimpleNamespace(data=tmp_path, root=root, runs=root / "runs")


@pytest.fixture
def meta(monkeypatch):
    """元数据库引用固定成测试值，不碰测试进程的真实元库。"""
    monkeypatch.setattr(inspection_api, "meta_ref", lambda workspace_id=None: ("sqlite:///meta.db", None))


@pytest.fixture
def sub(monkeypatch):
    """替掉引擎模块里的 subprocess：记录命令行和参数，不启动真实进程。"""
    fake = SimpleNamespace(commands=[], options={}, popen_error=None, run_error=None, run_result=None)

    def popen(cmd, **options):
        if fake.popen_error is not None:
            raise fake.popen_error
        fake.commands.append(cmd)
        fake.options = options
        return _FakeProcess()

    def run(cmd, **options):
        fake.commands.append(cmd)
        fake.options = options
        if fake.run_error is not None:
            raise fake.run_error
        return fake.run_result or SimpleNamespace(returncode=0, stdout="{}", stderr="")

    replaced = SimpleNamespace(Popen=popen, run=run, TimeoutExpired=subprocess.TimeoutExpired)
    monkeypatch.setattr(inspection_api, "subprocess", replaced)
    return fake


@pytest.fixture
def local_source(roots, monkeypatch):
    """本地数据库 ``biz.db`` 带保存的基线，``first.db`` 没有；数据库解析直接放行。"""
    root = roots.root
    (root / "baselines").mkdir(parents=True)
    for name in ("biz.db", "first.db", "clean.sqlite"):
        (root / name).write_bytes(b"")
    (root / "baselines" / "biz.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(inspection_api, "resolve_db", lambda raw, workspace_id=None, source_id="": str(root / "biz.db"))
    return SimpleNamespace(db=root / "biz.db", baseline=root / "clean.sqlite")


@pytest.fixture
def planned_run(roots, local_source):
    """一个已经出了汇总的批次：有 schema 发现，可以生成修复方案。"""
    run = roots.runs / "run-1"
    _write(run / "manifest.json", {"run_id": "run-1", "workspace_id": WS, "source_id": "orders"})
    _write(run / "summary.json", {
        "meta": {"db": str(local_source.db)},
        "schema_findings": str(run / "schema_run-1.json"),
        "data_findings": "",
    })
    return run


# --------------------------------------------------------------------------
# 登记
# --------------------------------------------------------------------------


def test_every_inspection_operation_replaces_one_legacy_route():
    paths = {path for path in openapi.build_document(ROUTER)["paths"] if "/inspection" in path}
    assert {path.removeprefix(_ROOT) for path in paths} == {
        "/inspection-runs", "/inspection-findings", "/inspection-fix-plans", "/inspection-results:persist",
        "/inspection-fixes:persist", "/inspection-runs/{run_id}/summary", "/inspection-runs/{run_id}/manifest",
        "/inspection-runs/{run_id}/artifacts/{dimension}", "/inspection-findings/{uid}",
        "/inspection-fix-plans/{run_id}", "/inspection-fix-plans/{run_id}:context",
        "/inspection-fix-plans/{run_id}:execute", "/inspection-runs/{run_id}:bind-session",
        "/inspection-runs/{run_id}:assistant-session", "/inspection-runs/{run_id}:origin-session-deleted",
    }
    operations = [op for op in ROUTER.operations() if op.tags == ("inspection",)]
    assert {route for op in operations for route in op.legacy} == _LEGACY
    assert {f"{op.method} {op.path.removeprefix(_ROOT)}" for op in operations if op.side_effects} == _WRITES
    assert all(op.scope == "workspace" and op.capability for op in operations)


def test_every_engine_error_code_is_registered_with_the_legacy_status():
    expected = {
        CODE.INVALID_RUN_ID: 400, CODE.METADATA_DB_NOT_CONFIGURED: 400, CODE.BASELINE_DB_REQUIRED: 400,
        CODE.BASELINE_DB_NOT_ALLOWED: 403, CODE.DB_NOT_ALLOWED: 403, CODE.SOURCE_UNAVAILABLE: 503,
        CODE.RUN_NOT_FOUND: 404, CODE.SUMMARY_NOT_FOUND: 404, CODE.ARTIFACT_NOT_FOUND: 404,
        CODE.FINDING_NOT_FOUND: 404, CODE.FIX_PLAN_NOT_FOUND: 404, CODE.NO_FINDINGS: 400,
        CODE.ALREADY_RUNNING: 409, CODE.PIPELINE_START_FAILED: 500, CODE.RUNS_QUERY_FAILED: 500,
        CODE.SESSION_BINDING_FAILED: 500, CODE.SCHEMA_VERSION_UNSUPPORTED: 400, CODE.UNKNOWN_PERSIST_KIND: 400,
        CODE.PERSIST_FAILED: 500, CODE.FIX_PLAN_FAILED: 500, CODE.FIX_PLAN_NO_JSON: 500,
        CODE.FIX_PLAN_BAD_JSON: 500, CODE.FIX_PLAN_TIMEOUT: 504,
    }
    assert {value for name, value in vars(CODE).items() if not name.startswith("_")} == set(expected)
    for code, status in expected.items():
        assert v1_errors.lookup(code).status == status, code
    assert v1_errors.lookup(CODE.FIX_PLAN_TIMEOUT).retryable
    assert v1_errors.lookup(CODE.SOURCE_UNAVAILABLE).retryable


def test_inspection_operations_belong_to_one_workspace():
    status, payload = call("GET", "/v1/workspaces/ghost/inspection-runs")
    assert status == 404 and _code(payload) == "WORKSPACE_NOT_FOUND"
    status, payload = call("GET", "/api/inspection/runs")
    assert status == 404 and _code(payload) == "NOT_FOUND"


def test_writing_needs_the_inspection_write_capability(meta, monkeypatch, sub):
    monkeypatch.setattr(inspection_service, "list_runs", lambda ref, *, workspace_id=None: [])
    reader = Principal("reader", capabilities=frozenset({"inspection:read"}))
    status, payload = call_on(ROUTER, "GET", f"{BASE}/inspection-runs", principal=reader)
    assert status == 200
    status, payload = call_on(
        ROUTER, "POST", f"{BASE}/inspection-runs", {"source_id": "orders"}, {"Idempotency-Key": "reader-1"},
        principal=reader,
    )
    assert status == 403 and _code(payload) == "ACCESS_DENIED"
    assert sub.commands == []


# --------------------------------------------------------------------------
# 解析被巡检的数据库
# --------------------------------------------------------------------------


def test_resolve_db_requires_a_registered_source(roots, monkeypatch):
    """先解析已登记的数据源，再做巡检的业务访问；本地文件还要落在允许的目录里。"""
    row = {"db_ref": f"sqlite://{_touch(roots.root / 'orders.db')}"}

    def resolve_source(source_id="", db_ref="", workspace_id=None):
        if not source_id:
            raise QueryValidationError("source_id is required for business access")
        if source_id != "orders":
            raise SourceNotFoundError("source is not registered in this workspace")
        return SimpleNamespace(row=row)

    monkeypatch.setattr(access, "resolve_source", resolve_source)
    with pytest.raises(QueryValidationError):
        inspection_api.resolve_db("", "ws", "")
    with pytest.raises(SourceNotFoundError):
        inspection_api.resolve_db("", "ws", "other")
    assert inspection_api.resolve_db("", "ws", "orders") == str(roots.root / "orders.db")

    outside = _touch(roots.data / "outside.db")
    row["db_ref"] = f"sqlite://{outside}"
    with pytest.raises(inspection_api.InspectionError) as refused:
        inspection_api.resolve_db("", "ws", "orders")
    assert refused.value.code == CODE.DB_NOT_ALLOWED
    # 允许目录里的文件也要是数据库文件
    row["db_ref"] = f"sqlite://{_touch(roots.root / 'notes.txt')}"
    with pytest.raises(inspection_api.InspectionError) as not_a_database:
        inspection_api.resolve_db("", "ws", "orders")
    assert not_a_database.value.code == CODE.DB_NOT_ALLOWED

    row["db_ref"] = "mysql://host:3306/orders"
    assert inspection_api.resolve_db("", "ws", "orders") == "mysql://host:3306/orders"

    def broken(*_args, **_kwargs):
        raise KeyError("db_ref")

    monkeypatch.setattr(access, "resolve_source", broken)
    with pytest.raises(inspection_api.InspectionError) as unavailable:
        inspection_api.resolve_db("", "ws", "orders")
    assert unavailable.value.code == CODE.SOURCE_UNAVAILABLE
    assert isinstance(unavailable.value.__cause__, KeyError)


# --------------------------------------------------------------------------
# 批次与结果
# --------------------------------------------------------------------------


def test_list_runs_pages_the_metadata_records(meta, monkeypatch):
    seen = []

    def list_runs(ref, *, workspace_id=None):
        seen.append((ref, workspace_id))
        return [{"run_id": f"run-{index}", "status": "success"} for index in range(3)]

    monkeypatch.setattr(inspection_service, "list_runs", list_runs)
    status, payload = call("GET", f"{BASE}/inspection-runs?page_size=2")
    assert status == 200
    page = data_of(payload)
    assert set(page) == {"items", "next_page_token", "total", "workspace_id"} and page["workspace_id"] == WS
    assert [run["run_id"] for run in page["items"]] == ["run-0", "run-1"] and page["total"] == 3
    _status, payload = call("GET", f"{BASE}/inspection-runs?page_size=2&page_token={page['next_page_token']}")
    assert [run["run_id"] for run in data_of(payload)["items"]] == ["run-2"]
    assert data_of(payload)["next_page_token"] == ""
    assert seen == [("sqlite:///meta.db", WS)] * 2


def test_list_runs_reports_metadata_problems(monkeypatch):
    def no_meta(workspace_id=None):
        return None, CODE.METADATA_DB_NOT_CONFIGURED

    monkeypatch.setattr(inspection_api, "meta_ref", no_meta)
    status, payload = call("GET", f"{BASE}/inspection-runs")
    assert status == 400 and _code(payload) == CODE.METADATA_DB_NOT_CONFIGURED

    def unavailable(ref, *, workspace_id=None):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(inspection_api, "meta_ref", lambda workspace_id=None: ("sqlite:///meta.db", None))
    monkeypatch.setattr(inspection_service, "list_runs", unavailable)
    status, payload = call("GET", f"{BASE}/inspection-runs")
    assert status == 500 and _code(payload) == CODE.RUNS_QUERY_FAILED
    assert payload["error"]["details"] == {"detail": "database is locked"}


def test_summary_and_manifest_wrap_the_run_documents(roots):
    run = roots.runs / "run-1"
    _write(run / "summary.json", {"status": "success", "findings": 2})
    _write(run / "manifest.json", {"run_id": "run-1", "status": "success"})
    status, payload = call("GET", f"{BASE}/inspection-runs/run-1/summary")
    assert status == 200
    assert data_of(payload) == {"summary": {"status": "success", "findings": 2}, "workspace_id": WS}
    status, payload = call("GET", f"{BASE}/inspection-runs/run-1/manifest")
    assert data_of(payload)["manifest"] == {"run_id": "run-1", "status": "success"}

    status, payload = call("GET", f"{BASE}/inspection-runs/ghost/summary")
    assert status == 404 and _code(payload) == CODE.RUN_NOT_FOUND
    assert payload["error"]["details"] == {"run_id": "ghost"}
    status, payload = call("GET", f"{BASE}/inspection-runs/run.1/manifest")
    assert status == 400 and _code(payload) == CODE.INVALID_RUN_ID


def test_run_files_must_stay_inside_the_inspection_root(roots, tmp_path):
    """批次目录不能借助链接落到巡检结果目录之外。"""
    elsewhere = tmp_path / "elsewhere"
    _write(elsewhere / "run-1" / "summary.json", {"status": "success"})
    roots.root.mkdir(parents=True)
    try:
        roots.runs.symlink_to(elsewhere)
    except OSError as exc:
        pytest.skip(f"这台机器上不能创建链接：{exc}")
    status, payload = call("GET", f"{BASE}/inspection-runs/run-1/summary")
    assert status == 400 and _code(payload) == CODE.INVALID_RUN_ID
    status, payload = call("GET", f"{BASE}/inspection-runs/run-1/artifacts/schema")
    assert status == 404 and _code(payload) == CODE.RUN_NOT_FOUND


def test_artifact_is_the_newest_file_of_one_dimension(roots):
    run = roots.runs / "run-1"
    _write(run / "schema_run-1.json", {"findings": []}, mtime=1000)
    _write(run / "schema_run-1_retry.json", {"findings": [{"finding_uid": "u1"}]}, mtime=2000)
    _write(run / "data_run-1.json", {"rows": 1}, mtime=3000)
    status, payload = call("GET", f"{BASE}/inspection-runs/run-1/artifacts/schema")
    assert status == 200
    assert data_of(payload) == {"artifact": {"findings": [{"finding_uid": "u1"}]}, "workspace_id": WS}

    for dimension, run_id, code in (("metric", "run-1", CODE.ARTIFACT_NOT_FOUND),
                                    ("unknown", "run-1", CODE.ARTIFACT_NOT_FOUND),
                                    ("schema", "ghost", CODE.RUN_NOT_FOUND)):
        status, payload = call("GET", f"{BASE}/inspection-runs/{run_id}/artifacts/{dimension}")
        assert status == 404 and _code(payload) == code, (dimension, run_id)
        if code == CODE.ARTIFACT_NOT_FOUND:
            assert payload["error"]["details"] == {"dimension": dimension, "run_id": run_id}


def test_finding_detail_falls_back_to_the_result_files(roots, monkeypatch):
    finding = {"finding_uid": "u2", "summary": "from file"}
    _write(roots.runs / "run-1" / "schema_run-1.json", {"findings": [finding]})
    monkeypatch.setattr(inspection_api, "meta_ref", lambda workspace_id=None: (None, CODE.METADATA_DB_NOT_CONFIGURED))
    status, payload = call("GET", f"{BASE}/inspection-findings/u2?run_id=run-1")
    assert status == 200
    assert data_of(payload) == {
        "run_id": "run-1", "source": "file", "dimension": "schema", "finding": finding, "workspace_id": WS,
    }
    status, payload = call("GET", f"{BASE}/inspection-findings/ghost?run_id=run-1")
    assert status == 404 and _code(payload) == CODE.FINDING_NOT_FOUND
    assert payload["error"]["details"] == {"run_id": "run-1", "uid": "ghost"}
    status, payload = call("GET", f"{BASE}/inspection-findings/u2?run_id=ghost")
    assert status == 404 and _code(payload) == CODE.RUN_NOT_FOUND


def test_finding_detail_prefers_the_metadata_database(meta, roots, monkeypatch):
    _write(roots.runs / "run-1" / "schema_run-1.json", {"findings": [{"finding_uid": "u2"}]})
    row = {"finding_uid": "u2", "dimension": "schema", "summary": "from db"}
    monkeypatch.setattr(inspection_service, "get_finding_detail", lambda ref, run_id, uid: row)
    _status, payload = call("GET", f"{BASE}/inspection-findings/u2?run_id=run-1")
    assert data_of(payload)["source"] == "db" and data_of(payload)["finding"] == row


def test_fix_plan_is_the_newest_plan_of_the_run(roots):
    run = roots.runs / "run-1"
    _write(run / "fix_plan_a.json", {"plan": "old"}, mtime=1000)
    _write(run / "fix_plan_b.json", {"plan": "new"}, mtime=2000)
    status, payload = call("GET", f"{BASE}/inspection-fix-plans/run-1")
    assert status == 200 and data_of(payload) == {"fix_plan": {"plan": "new"}, "workspace_id": WS}
    _write(roots.runs / "run-2" / "summary.json", {"status": "success"})
    status, payload = call("GET", f"{BASE}/inspection-fix-plans/run-2")
    assert status == 404 and _code(payload) == CODE.FIX_PLAN_NOT_FOUND
    status, payload = call("GET", f"{BASE}/inspection-fix-plans/ghost")
    assert status == 404 and _code(payload) == CODE.RUN_NOT_FOUND


# --------------------------------------------------------------------------
# 发起巡检
# --------------------------------------------------------------------------


def _start(body, key="start-1", query=""):
    return call("POST", f"{BASE}/inspection-runs{query}", body, {"Idempotency-Key": key})


def test_start_run_registers_the_run_and_launches_the_pipeline(meta, local_source, monkeypatch, roots, sub):
    persisted = []

    def persist_run(result, *, meta_db_ref):
        persisted.append((meta_db_ref, result["status"], result["meta"]["run_id"]))
        return {"status": "ok"}

    monkeypatch.setattr(inspection_service, "persist_run", persist_run)
    body = {"source_id": "orders", "db": str(local_source.db), "session_id": " s-1 "}
    status, payload = _start(body, query="?ai=false")
    assert status == 202
    data = data_of(payload)
    run_id = data["run_id"]
    assert data == {
        "run_id": run_id, "status": "queued", "session_id": "s-1", "workspace_id": WS,
        "manifest": f"{BASE}/inspection-runs/{run_id}/manifest",
        "governance_url": f"/governance/overview?run_id={run_id}",
    }
    cmd, = sub.commands
    assert Path(cmd[1]).parts[-3:] == ("dw-inspection-orchestrator", "scripts", "run_pipeline.py")
    assert cmd[cmd.index("--run-id") + 1] == run_id and "--no-ai-report" in cmd
    assert cmd[cmd.index("--workspace-id") + 1] == WS and cmd[cmd.index("--session-id") + 1] == "s-1"
    assert sub.options["env"]["JIUWENSWARM_SESSION_ID"] == "s-1"
    manifest = json.loads((roots.runs / run_id / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "queued" and manifest["session_id"] == "s-1" and manifest["source_id"] == "orders"
    assert persisted == [("sqlite:///meta.db", "queued", run_id)]
    assert list(inspection_api.inspection_processes) == [run_id]
    status, payload = call("GET", data["manifest"])
    assert data_of(payload)["manifest"] == manifest


def test_start_run_needs_an_idempotency_key(local_source, sub):
    status, payload = call("POST", f"{BASE}/inspection-runs", {"source_id": "orders"})
    assert status == 400 and _code(payload) == "IDEMPOTENCY_KEY_REQUIRED"
    assert sub.commands == []


def test_start_run_replays_the_same_run_for_the_same_key(meta, local_source, monkeypatch, sub):
    monkeypatch.setattr(inspection_service, "persist_run", lambda result, *, meta_db_ref: {"status": "ok"})
    body = {"source_id": "orders", "db": str(local_source.db)}
    first = _start(body)
    again = _start(body)
    assert first[0] == again[0] == 202 and again[1]["data"] == first[1]["data"]
    assert len(sub.commands) == 1
    status, payload = _start({**body, "session_id": "another"})
    assert status == 409 and _code(payload) == "IDEMPOTENCY_CONFLICT"
    assert len(sub.commands) == 1


def test_start_run_rejects_databases_it_may_not_inspect(meta, monkeypatch, sub):
    def refused(*_args, **_kwargs):
        raise inspection_api.InspectionError(CODE.DB_NOT_ALLOWED)

    monkeypatch.setattr(inspection_api, "resolve_db", refused)
    status, payload = _start({"source_id": "orders"})
    assert status == 403 and _code(payload) == CODE.DB_NOT_ALLOWED

    def unknown(*_args, **_kwargs):
        raise SourceNotFoundError("source 'orders' is not registered in this workspace")

    monkeypatch.setattr(inspection_api, "resolve_db", unknown)
    status, payload = _start({"source_id": "orders"}, key="start-2")
    assert status == 404 and _code(payload) == "SOURCE_NOT_FOUND"
    assert sub.commands == []


def test_start_run_requires_an_allowed_baseline_for_a_local_database(meta, local_source, monkeypatch, roots, sub):
    monkeypatch.setattr(
        inspection_api, "resolve_db", lambda raw, workspace_id=None, source_id="": str(roots.root / "first.db")
    )
    status, payload = _start({"source_id": "orders"})
    assert status == 400 and _code(payload) == CODE.BASELINE_DB_REQUIRED

    outside = roots.data / "outside.db"
    outside.write_bytes(b"")
    status, payload = _start({"source_id": "orders", "baseline_db": str(outside)}, key="start-3")
    assert status == 403 and _code(payload) == CODE.BASELINE_DB_NOT_ALLOWED
    assert sub.commands == []

    status, payload = _start({"source_id": "orders", "baseline_db": str(local_source.baseline)}, key="start-4")
    assert status == 202
    cmd, = sub.commands
    assert cmd[cmd.index("--baseline-db") + 1] == str(local_source.baseline)


def test_only_one_inspection_runs_at_a_time(meta, local_source, monkeypatch, sub):
    monkeypatch.setattr(inspection_service, "persist_run", lambda result, *, meta_db_ref: {"status": "ok"})
    body = {"source_id": "orders"}
    inspection_api.inspection_processes["run-live"] = _FakeProcess()
    status, payload = _start(body)
    assert status == 409 and _code(payload) == CODE.ALREADY_RUNNING
    assert payload["error"]["details"] == {"run_id": "run-live"} and sub.commands == []

    # 已经退出的进程不再占位
    inspection_api.inspection_processes["run-live"] = _FakeProcess(running=False)
    assert _start(body, key="start-2")[0] == 202
    assert set(inspection_api.inspection_processes) == {_start(body, key="start-2")[1]["data"]["run_id"]}


def test_a_pipeline_that_cannot_start_leaves_no_queued_run(meta, local_source, monkeypatch, roots, sub):
    statuses = []
    monkeypatch.setattr(
        inspection_service, "persist_run", lambda result, *, meta_db_ref: statuses.append(result["status"]) or {},
    )
    sub.popen_error = OSError("python not found")
    status, payload = _start({"source_id": "orders"})
    assert status == 500 and _code(payload) == CODE.PIPELINE_START_FAILED
    run_id = payload["error"]["details"]["run_id"]
    assert payload["error"]["details"]["detail"] == "python not found"
    manifest = json.loads((roots.runs / run_id / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "failed" and manifest["errors"] == ["failed to start pipeline: python not found"]
    assert statuses == ["queued", "failed"] and inspection_api.inspection_processes == {}


def test_start_run_rejects_fields_it_does_not_accept(local_source, sub):
    status, payload = _start({"source_id": "orders", "workspace_id": "other"})
    assert status == 422 and _code(payload) == "VALIDATION_FAILED"
    assert payload["error"]["details"]["fields"][0]["name"] == "body.workspace_id"
    status, payload = _start({"source_id": "orders"}, key="start-ai", query="?ai=maybe")
    assert status == 422 and payload["error"]["details"]["fields"][0]["name"] == "ai"
    assert sub.commands == []


# --------------------------------------------------------------------------
# 保存结果、会话绑定
# --------------------------------------------------------------------------


def test_persist_result_stores_a_run(meta, monkeypatch):
    saved = []

    def persist_run(payload, *, meta_db_ref):
        saved.append((meta_db_ref, payload))
        return {"status": "ok", "runs": 1, "findings": 2, "uid_missing_skipped": 0, "db": "sqlite"}

    monkeypatch.setattr(inspection_service, "persist_run", persist_run)
    result = {"meta": {"run_id": "run-1"}, "status": "success"}
    status, payload = call("POST", f"{BASE}/inspection-results:persist",
                           {"kind": "run", "schema_version": 1, "payload": result}, {"Idempotency-Key": "persist-1"})
    assert status == 200
    assert data_of(payload) == {
        "status": "ok", "runs": 1, "findings": 2, "uid_missing_skipped": 0, "db": "sqlite", "workspace_id": WS,
    }
    assert saved == [("sqlite:///meta.db", result)]


def test_persist_result_rejects_what_it_cannot_store(meta, monkeypatch):
    monkeypatch.setattr(inspection_service, "persist_run",
                        lambda payload, *, meta_db_ref: {"status": "failed", "reason": "no such table"})
    body = {"kind": "run", "schema_version": 2, "payload": {}}
    cases = (
        (body, 400, CODE.SCHEMA_VERSION_UNSUPPORTED, {"supported": [1]}),
        ({"kind": "findings", "schema_version": 1, "payload": {}}, 400, CODE.UNKNOWN_PERSIST_KIND,
         {"kind": "findings"}),
        ({"kind": "run", "schema_version": 1, "payload": {}}, 500, CODE.PERSIST_FAILED, {"reason": "no such table"}),
        ({"kind": "run", "schema_version": 1}, 422, "VALIDATION_FAILED", None),
        ({"kind": "run", "schema_version": 1, "payload": {}, "workspace_id": WS}, 422, "VALIDATION_FAILED", None),
    )
    for index, (body, status, code, details) in enumerate(cases):
        _status, payload = call("POST", f"{BASE}/inspection-results:persist", body, {"Idempotency-Key": f"p-{index}"})
        assert (_status, _code(payload)) == (status, code), body
        if details is not None:
            assert payload["error"]["details"] == details, body


def test_persist_result_needs_a_metadata_database(monkeypatch):
    monkeypatch.setattr(inspection_api, "meta_ref", lambda workspace_id=None: (None, CODE.METADATA_DB_NOT_CONFIGURED))
    status, payload = call("POST", f"{BASE}/inspection-results:persist",
                           {"kind": "run", "schema_version": 1, "payload": {}}, {"Idempotency-Key": "persist-meta"})
    assert status == 400 and _code(payload) == CODE.METADATA_DB_NOT_CONFIGURED


def test_persist_fixes_stores_rows(meta, monkeypatch):
    saved = []

    def persist_fixes(ref, rows):
        saved.append((ref, rows))
        return {"status": "ok", "submitted": len(rows), "db": "sqlite"}

    monkeypatch.setattr(inspection_service, "persist_fixes", persist_fixes)
    fixes = [["run-1", "u1", "sql"], ["run-1", "u2", "sql"]]
    status, payload = call("POST", f"{BASE}/inspection-fixes:persist", {"schema_version": 1, "fixes": fixes},
                           {"Idempotency-Key": "fixes-1"})
    assert status == 200
    assert data_of(payload) == {"status": "ok", "submitted": 2, "db": "sqlite", "workspace_id": WS}
    assert saved == [("sqlite:///meta.db", [tuple(row) for row in fixes])]

    for index, body in enumerate((
        {"schema_version": 2, "fixes": []}, {"schema_version": 1}, {"schema_version": 1, "fixes": "u1"},
    )):
        _status, payload = call("POST", f"{BASE}/inspection-fixes:persist", body, {"Idempotency-Key": f"f-{index}"})
        assert _code(payload) == (CODE.SCHEMA_VERSION_UNSUPPORTED if index == 0 else "VALIDATION_FAILED"), body
        assert _status == (400 if index == 0 else 422), body


def test_bind_session_updates_the_manifest_and_syncs_the_database(meta, monkeypatch, roots):
    _write(roots.runs / "run-1" / "manifest.json", {"run_id": "run-1", "session_id": ""})
    bound = []
    monkeypatch.setattr(inspection_service, "bind_session", lambda ref, run_id, sid: bound.append((ref, run_id, sid)))
    path = f"{BASE}/inspection-runs/run-1:bind-session"
    status, payload = call("POST", path, {"session_id": "s-now"}, {"Idempotency-Key": "bind-1"})
    assert status == 200
    assert data_of(payload) == {"run_id": "run-1", "session_id": "s-now", "workspace_id": WS}
    manifest = json.loads((roots.runs / "run-1" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest == {"run_id": "run-1", "session_id": "s-now"}
    assert bound == [("sqlite:///meta.db", "run-1", "s-now")]

    status, payload = call("POST", f"{BASE}/inspection-runs/ghost:bind-session", {"session_id": "s-now"},
                           {"Idempotency-Key": "bind-2"})
    assert status == 404 and _code(payload) == CODE.RUN_NOT_FOUND
    status, payload = call("POST", path, {"session_id": "   "}, {"Idempotency-Key": "bind-3"})
    assert status == 422 and _code(payload) == "VALIDATION_FAILED"
    status, payload = call("POST", path, {"session_id": "s-now"})
    assert status == 400 and _code(payload) == "IDEMPOTENCY_KEY_REQUIRED"


# --------------------------------------------------------------------------
# 修复方案
# --------------------------------------------------------------------------


def test_create_fix_plan_runs_the_read_only_planner(planned_run, sub):
    sub.run_result = SimpleNamespace(returncode=0, stdout='wrote fix_plan_run-1.json\n{"plan": "p1"}', stderr="")
    status, payload = call("POST", f"{BASE}/inspection-fix-plans", {"run_id": "run-1", "finding_uids": ["u1", "u2"]},
                           {"Idempotency-Key": "plan-1"})
    assert status == 201
    assert data_of(payload) == {"fix_plan": {"plan": "p1"}, "workspace_id": WS}
    cmd, = sub.commands
    assert Path(cmd[1]).parts[-3:] == ("dw-anomaly-fixer", "scripts", "fix.py")
    assert cmd[cmd.index("--action") + 1] == "plan" and cmd[cmd.index("--run-id") + 1] == "run-1"
    assert cmd[cmd.index("--schema-findings") + 1] == str(planned_run / "schema_run-1.json")
    assert cmd[cmd.index("--finding-uids") + 1] == "u1,u2"
    # 方案落在这个批次的目录里；只读，等待有上限
    assert sub.options["env"]["JIUWENSWARM_INSPECTION_ARTIFACT_DIR"] == str(planned_run)
    assert sub.options["timeout"] == inspection_api.FIX_PLAN_TIMEOUT_SECONDS


def test_create_fix_plan_needs_an_idempotency_key(planned_run, sub):
    status, payload = call("POST", f"{BASE}/inspection-fix-plans", {"run_id": "run-1"})
    assert status == 400 and _code(payload) == "IDEMPOTENCY_KEY_REQUIRED"
    assert sub.commands == []


def test_create_fix_plan_reports_planner_failures(planned_run, sub):
    path, body = f"{BASE}/inspection-fix-plans", {"run_id": "run-1"}
    cases = (
        (subprocess.TimeoutExpired("fix.py", 120), None, 504, CODE.FIX_PLAN_TIMEOUT, True),
        (None, SimpleNamespace(returncode=1, stdout="", stderr="boom"), 500, CODE.FIX_PLAN_FAILED, False),
        (None, SimpleNamespace(returncode=0, stdout="", stderr=""), 500, CODE.FIX_PLAN_NO_JSON, False),
        (None, SimpleNamespace(returncode=0, stdout='{"plan": }', stderr=""), 500, CODE.FIX_PLAN_BAD_JSON, False),
    )
    for index, (error, result, status, code, retryable) in enumerate(cases):
        sub.run_error, sub.run_result = error, result
        _status, payload = call("POST", path, body, {"Idempotency-Key": f"plan-fail-{index}"})
        assert (_status, _code(payload)) == (status, code), index
        assert payload["error"]["retryable"] is retryable and payload["error"]["details"]["run_id"] == "run-1"
    assert len(sub.commands) == len(cases)


def test_create_fix_plan_needs_findings_in_the_summary(planned_run, sub):
    cases = (
        ("run-1", 400, CODE.NO_FINDINGS),
        ("ghost", 404, CODE.RUN_NOT_FOUND),
    )
    _write(planned_run / "summary.json", {"meta": {"db": "biz.db"}})
    for index, (run_id, status, code) in enumerate(cases):
        _status, payload = call("POST", f"{BASE}/inspection-fix-plans", {"run_id": run_id},
                                {"Idempotency-Key": f"plan-none-{index}"})
        assert (_status, _code(payload)) == (status, code), run_id
    (planned_run / "summary.json").unlink()
    _status, payload = call("POST", f"{BASE}/inspection-fix-plans", {"run_id": "run-1"},
                            {"Idempotency-Key": "plan-none-summary"})
    assert _code(payload) == CODE.SUMMARY_NOT_FOUND
    assert sub.commands == []


def test_fix_context_collects_the_selected_findings(monkeypatch, planned_run, sub):
    finding = {
        "finding_uid": "u1", "id": "NUL-001", "severity": "high", "category": "nullable", "summary": "x" * 200,
        "object": {"table": "t1", "column": "c1"}, "fix_hint": {"strategy": "fill", "risk": "low"},
    }
    _write(planned_run / "schema_run-1.json", {"findings": [finding, {"finding_uid": "u2", "object": {}}]})
    capability = SimpleNamespace(compute_capability=lambda db_ref, table: {
        "ops": {"update": {"state": "supported", "evidence": {"key_model": "pk"}}},
    })
    monkeypatch.setattr(inspection_api, "_skill_capability", lambda: capability)
    monkeypatch.setattr(inspection_api, "db_identity", lambda ref: "sqlite:abc123")
    status, payload = call("POST", f"{BASE}/inspection-fix-plans/run-1:context", {"finding_uids": ["u1", "ghost"]})
    assert status == 200
    assert data_of(payload) == {
        "run_id": "run-1", "db_type": "sqlite", "db_identity": "sqlite:abc123",
        "tables": [{"name": "t1", "key_model": "pk", "ops": {"update": "supported"}}],
        "items": [{
            "finding_uid": "u1", "source_finding_id": "NUL-001", "dimension": "schema", "severity": "high",
            "category": "nullable", "summary": "x" * 100, "strategy": "fill", "risk": "low",
            "subject": {"table": "t1", "column": "c1"},
        }],
        "missing_uids": ["ghost"], "workspace_id": WS,
    }
    # 只读、不落文件：不启动子进程，也不要幂等键
    assert sub.commands == []
    status, payload = call("POST", f"{BASE}/inspection-fix-plans/run-1:context", {"finding_uids": []})
    assert status == 422 and _code(payload) == "VALIDATION_FAILED"


def test_execute_is_refused_and_starts_nothing(roots, sub):
    status, payload = call("POST", f"{BASE}/inspection-fix-plans/run-1:execute",
                           {"run_id": "run-1", "plan_path": "fix_plan_a.json", "confirm_item_uids": ["u1"]})
    assert status == 403 and _code(payload) == "ACCESS_DENIED"
    assert "只读" in payload["error"]["message"]
    assert sub.commands == [] and not (roots.runs / "run-1").exists()
