# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""datasource 模块分层单测。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.datasource import access
from dataswarm.knowledge.engine.datasource import registry as _registry
from dataswarm.knowledge.engine.datasource import service as svc
from dataswarm.knowledge.service.v1.domains import data_sources
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, memory_store


# --------------------------------------------------------------------------
# service 层
# --------------------------------------------------------------------------
class _FakeConnector:
    def __init__(self):
        self.acquire_exc = None
        self.acquire_calls = []

    def _acquire(self, db_ref, read_only=False):
        self.acquire_calls.append((db_ref, read_only))
        if self.acquire_exc:
            raise self.acquire_exc

        class _Conn:
            def close(self_inner):
                pass

        return _Conn(), {}

    def ping(self, db_ref):
        if self.acquire_exc:
            raise self.acquire_exc
        return {"ok": True}


@pytest.fixture
def patch_connector(monkeypatch):
    fake = _FakeConnector()
    monkeypatch.setattr(svc, "db_connector", fake)
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", "D:/")
    monkeypatch.setattr(
        "dataswarm.knowledge.engine.common.workspace_context.validate_ref_in_workspace",
        lambda ws, role, ref: None,
    )
    return fake


def test_probe_ok(patch_connector):
    out = svc.probe_datasource("doris://h/d")
    assert out == {"ok": True, "db_ref": "doris://h/d"}


def test_probe_error(patch_connector):
    patch_connector.acquire_exc = RuntimeError("no conn")
    out = svc.probe_datasource("doris://h/d")
    assert out["ok"] is False
    assert "no conn" in out["error"]


def test_probe_managed_csv_uses_file_adapter(monkeypatch, tmp_path, patch_connector):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    csv_path = tmp_path / "bank.csv"
    csv_path.write_text("id,name\n1,Alice\n", encoding="utf-8")
    monkeypatch.setattr(
        svc._store,
        "find_local_source",
        lambda source_id, workspace_id=None: (
            {
                "source_type": "csv",
                "db_ref": str(csv_path),
                "config": {"path": str(csv_path)},
            }
            if source_id == "bank_csv"
            else None
        ),
    )

    out = svc.probe_datasource(str(csv_path), workspace_id="test", source_id="bank_csv")

    assert out["ok"] is True
    assert out["db_ref"] == str(csv_path)
    assert patch_connector.acquire_calls == []


def test_probe_managed_csv_reports_missing_file(monkeypatch, tmp_path, patch_connector):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    csv_path = tmp_path / "missing.csv"
    monkeypatch.setattr(
        svc._store,
        "find_local_source",
        lambda source_id, workspace_id=None: (
            {
                "source_type": "csv",
                "db_ref": str(csv_path),
                "config": {"path": str(csv_path)},
            }
            if source_id == "bank_csv"
            else None
        ),
    )

    out = svc.probe_datasource(str(csv_path), workspace_id="test", source_id="bank_csv")

    assert out["ok"] is False
    assert "file not found" in out["error"]
    assert patch_connector.acquire_calls == []


def test_infer_csv_file(tmp_path, patch_connector):
    f = tmp_path / "a.csv"
    f.write_text("id,name\n1,foo\n2,bar\n3,baz\n", encoding="utf-8")
    out = svc.infer_csv_schema(str(f), sample_rows=10)
    assert out["ok"] is True
    assert out["file"] == "a.csv"
    assert out["row_count"] == 3
    cols = {c["name"]: c["type"] for c in out["columns"]}
    assert cols == {"id": "INT", "name": "TEXT"}


def test_infer_csv_dir(tmp_path, patch_connector):
    (tmp_path / "a.csv").write_text("id\n1\n2\n", encoding="utf-8")
    (tmp_path / "b.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    out = svc.infer_csv_schema(str(tmp_path), sample_rows=10)
    assert out["ok"] is True
    assert {f["file"] for f in out["files"]} == {"a.csv", "b.csv"}


def test_infer_csv_missing(patch_connector):
    out = svc.infer_csv_schema("/no/such/file.csv")
    assert out["ok"] is False
    assert "file not found" in out["error"]


def test_infer_type_text():
    assert svc._infer_type(["a", "b"]) == "TEXT"


def test_infer_type_int():
    assert svc._infer_type(["1", "2", "3"]) == "INT"


def test_infer_type_double():
    assert svc._infer_type(["1.5", "2", "3.0"]) == "DOUBLE"


def test_infer_type_empty():
    assert svc._infer_type([]) == "TEXT"


def test_list_datasources_lists_registered_sources_without_secrets(monkeypatch):
    """列出当前工作空间里登记的数据源：带连接信息，但不带密码。"""
    from dataswarm.knowledge.engine.common import workspace_context

    context = workspace_context.WorkspaceContext("ws1", "生产空间", "", "sqlite:///meta.db")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda workspace_id: False)
    registered = {
        "source_id": "prod",
        "source_type": "mysql",
        "name": "生产库",
        "db_ref": "mysql://h:3306/olist",
        "workspace_id": "ws1",
        "config": {"host": "h", "port": 3306, "user": "admin", "password": "secret", "database": "olist"},
        "description": "订单库",
        "created_at": "2026-01-01",
        "updated_at": "2026-01-01",
    }
    monkeypatch.setattr(svc, "_store", type("Store", (), {
        "list_sources": staticmethod(lambda workspace_id=None: [dict(registered)]),
    })())

    out = svc.list_datasources()

    assert out["ok"] is True and out["yaml_workspace"] is False
    [source] = out["datasources"]
    assert source["source_id"] == "prod" and source["type"] == "mysql"
    assert source["host"] == "h" and source["port"] == 3306
    assert source["user"] == "admin" and source["database"] == "olist"
    assert source["description"] == "订单库"
    assert "password" not in source
    assert "secret" not in json.dumps(source)
    assert source["bound"] is True and source["workspace_id"] == "ws1"


def test_list_datasources_uses_current_workspace_when_not_given(monkeypatch):
    """没有指定工作空间时，列出当前工作空间的数据源。"""
    from dataswarm.knowledge.engine.common import workspace_context

    context = workspace_context.WorkspaceContext("ws1", "ws1", "", "sqlite:///meta.db")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda workspace_id: False)
    seen = {}

    def list_sources(workspace_id=None):
        seen["workspace_id"] = workspace_id
        return [{"source_id": "registered", "source_type": "sqlite", "name": "Registered",
                 "db_ref": "sqlite:///registered.db", "config": {"path": "registered.db"}}]

    monkeypatch.setattr(svc, "_store", type("Store", (), {"list_sources": staticmethod(list_sources)})())

    out = svc.list_datasources()

    assert out["ok"] is True
    assert out["yaml_workspace"] is False
    assert [source["source_id"] for source in out["datasources"]] == ["registered"]
    assert seen["workspace_id"] == "ws1"


def test_list_datasources_lists_the_selected_workspace(monkeypatch):
    """指定了工作空间时，只列这个工作空间的数据源，它们都归属于这个空间。"""
    from dataswarm.knowledge.engine.common import workspace_context

    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda workspace_id: False)
    rows = [
        {"source_id": "orders", "source_type": "sqlite", "name": "Orders",
         "db_ref": "sqlite:///selected.db", "workspace_id": "selected", "config": {"path": "selected.db"}},
        {"source_id": "other", "source_type": "sqlite", "name": "Other",
         "db_ref": "sqlite:///other.db", "workspace_id": "other-ws", "config": {"path": "other.db"}},
    ]

    def list_sources(workspace_id=None):
        return [dict(row) for row in rows if row["workspace_id"] == workspace_id]

    monkeypatch.setattr(svc, "_store", type("Store", (), {"list_sources": staticmethod(list_sources)})())

    out = svc.list_datasources(workspace_id="selected")

    assert [(source["source_id"], source["bound"]) for source in out["datasources"]] == [("orders", True)]


def test_list_datasources_does_not_list_yaml_connections(monkeypatch):
    """YAML 配置里写的连接不作为数据源列出：列表里只有工作空间中登记的数据源。"""
    from dataswarm.knowledge.engine.common import workspace_context

    context = workspace_context.WorkspaceContext("default", "ws", "doris://business", "sqlite:///tmp/meta.db")
    yaml_config = {
        "default_db": "doris://business",
        "metadata_db": "sqlite:///tmp/meta.db",
        "doris": {
            "host": "doris-host",
            "port": 9030,
            "user": "admin",
            "password": "secret",
        },
    }
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda workspace_id: True)
    monkeypatch.setattr(workspace_context, "list_workspaces", lambda: [context])
    monkeypatch.setattr(workspace_context, "_load_yaml", lambda: yaml_config)
    managed = {"source_id": "managed", "source_type": "csv", "name": "Managed", "db_ref": "duckdb:///x.csv",
               "workspace_id": "default", "config": {"path": "/x.csv"}}
    monkeypatch.setattr(svc, "_store", type("Store", (), {
        "list_sources": staticmethod(lambda workspace_id=None: [dict(managed)]),
    })())

    out = svc.list_datasources()

    assert out["ok"] is True and out["yaml_workspace"] is True
    assert [source["source_id"] for source in out["datasources"]] == ["managed"]
    assert all(source.get("config_source") != "yaml" for source in out["datasources"])


def test_list_business_sources_preserves_registered_csv_type(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.workspace import service as workspace_svc

    csv_path = tmp_path / "orders.csv"
    monkeypatch.setattr(workspace_svc.workspace_context, "list_workspaces", lambda: [])
    monkeypatch.setattr(
        workspace_svc,
        "_registered_sources",
        lambda: [
            {
                "source_id": "orders_csv",
                "name": "Orders",
                "source_type": "csv",
                "db_ref": str(csv_path),
                "workspace_id": "ws1",
                "config": {"path": str(csv_path)},
            }
        ],
    )

    out = workspace_svc.list_business_sources()

    assert out["sources"] == [
        {
            "source_id": "orders_csv",
            "name": "Orders",
            "workspace_id": "ws1",
            "ref": str(csv_path),
            "type": "csv",
            "database": "orders.csv",
            "config_source": "managed",
        }
    ]


def test_list_databases_lists_databases_of_a_registered_source(monkeypatch):
    from dataswarm.knowledge.engine.datasource import access

    class _FakeCursor:
        def execute(self, sql):
            assert sql == "SHOW DATABASES"

        def fetchall(self):
            return [("db1",), ("db2",)]

    fake = type("FakeConnector", (), {})()
    fake._acquire = lambda ref, read_only=True: (object(), {"type": "mysql"})
    fake._cursor = lambda conn: _FakeCursor()
    fake._release = lambda conn: None
    monkeypatch.setattr(svc, "db_connector", fake)
    resolved = access.ResolvedSource("ws1", {"source_id": "prod", "db_ref": "mysql://host/db"})
    monkeypatch.setattr(access, "resolve_source", lambda source_id, db_ref="", workspace_id=None: resolved)

    out = svc.list_databases("prod", workspace_id="ws1")

    assert out == {"ok": True, "db_ref": "mysql://host/db", "type": "mysql", "databases": ["db1", "db2"]}


# --------------------------------------------------------------------------
# 接口层（/v1 路由）
# --------------------------------------------------------------------------
SOURCES = "/v1/workspaces/ws1/data-sources"


class _SvcSpy:
    def __init__(self):
        self.calls = []
        self.probe_result = {"ok": True}
        self.infer_result = {"ok": True}
        self.list_result = {"ok": True, "datasources": []}
        self.types_result = {"ok": True, "types": []}

    def probe_datasource(self, db_ref, workspace_id=None, source_id=None):
        self.calls.append(("probe", db_ref, workspace_id, source_id))
        return self.probe_result

    def infer_csv_schema(self, path, sample_rows):
        self.calls.append(("infer", path, sample_rows))
        return self.infer_result

    def list_datasources(self, workspace_id=None):
        self.calls.append(("list", workspace_id))
        return self.list_result

    def list_source_types(self):
        self.calls.append(("types",))
        return self.types_result


@pytest.fixture
def patch_svc(monkeypatch):
    spy = _SvcSpy()
    monkeypatch.setattr(data_sources, "svc", spy)
    return spy


@pytest.fixture
def any_workspace(monkeypatch):
    """/v1 路由分发前会解析路径里的工作空间：认可任何编号，并原样回显。"""
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: workspace_context.WorkspaceContext(
        workspace_id, workspace_id, "", "sqlite:///unused.db"))


@pytest.fixture
def patch_source(monkeypatch):
    """数据源 ``prod`` 是已登记的数据源（连通性测试只认已登记的编号），其他都算作未登记。"""
    from dataswarm.knowledge.engine.access.connectors.errors import SourceNotFoundError

    def resolve(source_id="", db_ref="", workspace_id=None):
        if source_id != "prod":
            raise SourceNotFoundError("source not found")
        return access.ResolvedSource("ws1", {"source_id": source_id, "db_ref": "doris://h/d"})

    monkeypatch.setattr(access, "resolve_source", resolve)


def test_ctrl_get_probe(patch_svc, patch_source, ui_workspace):
    status, _payload = call("GET", f"{SOURCES}/prod:probe")
    # 连接串不再是选源通道：只认路径里已登记的数据源编号
    assert patch_svc.calls == [("probe", "", "ws1", "prod")]
    assert status == 200


def test_ctrl_get_list(patch_svc, any_workspace):
    status, payload = call("GET", "/v1/workspaces/bank/data-sources")
    assert patch_svc.calls == [("list", "bank")]
    assert status == 200 and data_of(payload)["items"] == []


def test_ctrl_get_types(patch_svc):
    status, payload = call("GET", "/v1/data-source-types")
    assert patch_svc.calls == [("types",)]
    assert status == 200 and data_of(payload) == {"types": []}


def test_ctrl_post_infer(patch_svc, ui_workspace):
    status, _payload = call("POST", f"{SOURCES}:infer-schema", {"path": "/data/x.csv", "sample_rows": 50})
    assert patch_svc.calls == [("infer", "/data/x.csv", 50)]
    assert status == 200


def test_ctrl_post_infer_default_sample_rows(patch_svc, ui_workspace):
    call("POST", f"{SOURCES}:infer-schema", {"path": "/x.csv"})
    assert patch_svc.calls[0][2] == 100


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# UI 数据源 CRUD（元数据库 dw_datasources 表）
# --------------------------------------------------------------------------
class _FakeStore:
    """内存版 store：模拟元数据库里数据源表的读写，供 service 编排层单测。"""

    def __init__(self):
        self.rows: dict[str, dict] = {}

    def list_sources(self, workspace_id=None):
        return [dict(row) for row in self.rows.values() if workspace_id is None or row["workspace_id"] == workspace_id]

    def get_source(self, source_id, workspace_id=None):
        return dict(self.rows[source_id]) if source_id in self.rows else None

    def find_local_source(self, source_id, workspace_id=None):
        row = self.rows.get(source_id)
        if row is None or (workspace_id and row["workspace_id"] != workspace_id):
            return None
        return dict(row)

    def insert_source(self, source_id, source_type, name, config, db_ref, workspace_id=None, description=""):
        if source_id in self.rows:
            raise ValueError(f"source_id already exists: {source_id}")
        self.rows[source_id] = {
            "source_id": source_id,
            "source_type": source_type,
            "name": name,
            "description": description,
            "config": dict(config),
            "db_ref": db_ref,
            "workspace_id": workspace_id,
            "created_at": "2026-01-01",
            "updated_at": "2026-01-01",
        }
        return {"source_id": source_id, "db_ref": db_ref}

    def update_source_row(self, source_id, source_type, name, config, db_ref, workspace_id=None, description=""):
        if source_id not in self.rows:
            raise ValueError(f"source not found: {source_id}")
        row = self.rows[source_id]
        row.update({"source_type": source_type, "description": description, "config": dict(config), "db_ref": db_ref})
        return {"source_id": source_id, "db_ref": db_ref}

    def delete_source_row(self, source_id, workspace_id=None):
        if source_id not in self.rows:
            raise ValueError(f"source not found: {source_id}")
        del self.rows[source_id]


@pytest.fixture
def patch_store(monkeypatch):
    fake = _FakeStore()
    monkeypatch.setattr(svc, "_store", fake)
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", "D:/;C:/;/data;/x.csv")
    monkeypatch.setattr(svc, "_probe_blocked", lambda adapter, config: None)
    # 登记成功后触发的语义采集和知识派生各有自己的测试，这里只记录它们被触发
    monkeypatch.setattr(svc, "_trigger_binding_collection", lambda source_id, workspace_id: {"status": "queued"})
    monkeypatch.setattr(svc, "_trigger_schema_derivation", lambda db_ref, source_id, workspace_id: {"status": "queued"})
    return fake


@pytest.fixture
def ui_workspace(monkeypatch):
    """固定一个可以登记数据源的工作空间 ws1（不是只读的 YAML 工作空间）。"""
    from dataswarm.knowledge.engine.common import workspace_context

    context = workspace_context.WorkspaceContext("ws1", "ws1", "", "sqlite:///meta.db")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda workspace_id: False)
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: "ws1")
    monkeypatch.setattr(workspace_context, "normalize_db_ref", lambda ref: ref)
    return context


def test_create_source_ok(patch_store, ui_workspace):
    out = svc.create_source(
        {
            "source_id": "prod_doris",
            "type": "doris",
            "host": "10.0.0.1",
            "port": 9030,
            "user": "root",
            "password": "secret",
            "database": "olist",
        }
    )
    assert out["ok"] is True
    assert out["db_ref"] == "doris://10.0.0.1:9030/olist"
    assert out["workspace_id"] == "ws1"
    assert out["semantic_collection"] == {"status": "queued"}
    assert patch_store.rows["prod_doris"]["config"]["password"] == "secret"
    assert patch_store.rows["prod_doris"]["workspace_id"] == "ws1"


def test_create_source_requires_a_workspace(patch_store, monkeypatch):
    """既没有传工作空间，也确定不了当前工作空间：拒绝登记，不留下来路不明的数据源。"""
    from dataswarm.knowledge.engine.common import workspace_context

    def missing():
        raise workspace_context.WorkspaceContextRequired(["a", "b"])

    monkeypatch.setattr(workspace_context, "current_workspace", missing)
    out = svc.create_source({"source_id": "s9", "type": "csv", "path": "/x.csv"})
    assert out["ok"] is False
    assert out["error_code"] == "WORKSPACE_CONTEXT_REQUIRED"
    assert patch_store.rows == {}


def test_create_source_rejects_readonly_yaml_workspace(patch_store, ui_workspace, monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context

    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda workspace_id: True)
    out = svc.create_source({"source_id": "s8", "type": "csv", "path": "/x.csv", "workspace_id": "ws1"})
    assert out["ok"] is False
    assert out["error_code"] == "YAML_WORKSPACE_READ_ONLY"
    assert patch_store.rows == {}


def test_create_source_duplicate(patch_store, ui_workspace):
    params = {"source_id": "s1", "type": "csv", "path": "D:/a.csv"}
    assert svc.create_source(params)["ok"] is True
    assert svc.create_source(params)["ok"] is False


def test_create_source_bad_id(patch_store):
    out = svc.create_source({"source_id": "bad id!", "type": "csv", "path": "/x"})
    assert out["ok"] is False


def test_create_source_missing_host(patch_store):
    out = svc.create_source({"source_id": "s", "type": "doris", "host": "", "database": "d"})
    assert out["ok"] is False
    assert "host" in out["error"]


def test_create_source_unknown_type(patch_store):
    out = svc.create_source({"source_id": "s", "type": "unknown_db", "host": "h"})
    assert out["ok"] is False
    assert "unknown source type" in out["error"]


@pytest.mark.parametrize(
    "params",
    [
        {"source_id": "bad id!", "type": "csv", "path": "/x.csv"},
        {"source_id": "unknown", "type": "unknown_db"},
        {"source_id": "redis-set", "type": "redis", "host": "localhost", "datasets": "set:users"},
    ],
)
def test_ctrl_create_validation_failure_is_422_without_insert(patch_store, ui_workspace, monkeypatch, params):
    # Type availability is independent of installed optional drivers in this test.
    monkeypatch.setattr(svc, "_unavailable_error", lambda adapter: None)
    with memory_store():
        status, payload = call("POST", SOURCES, params, {"Idempotency-Key": "create-invalid"})
    assert status == 422
    assert payload["error"]["code"] == "VALIDATION_FAILED" and payload["error"]["message"]
    assert patch_store.rows == {}


@pytest.mark.parametrize(
    "code,status",
    [
        ("WORKSPACE_ALREADY_BOUND", 409),
        ("SOURCE_ALREADY_BOUND", 409),
        ("SOURCE_TYPE_UNAVAILABLE", 400),
        ("CONNECTION_FAILED", 422),
    ],
)
def test_ctrl_create_preserves_failure_payload(monkeypatch, ui_workspace, code, status):
    result = {"ok": False, "error_code": code, "error": "Cannot create source", "detail": {"workspace_id": "ws"}}
    monkeypatch.setattr(svc, "create_source", lambda params: result)
    with memory_store():
        got, payload = call("POST", SOURCES, {"source_id": "test", "type": "csv", "path": "/x.csv"},
                            {"Idempotency-Key": f"create-{code}"})
    assert got == status
    # 登记过的错误码原样成为稳定错误码；没登记过的（CONNECTION_FAILED）按校验失败回答，原码留在 details 里
    error = payload["error"]
    assert error["code"] == ("VALIDATION_FAILED" if code == "CONNECTION_FAILED" else code)
    assert error["message"] == "Cannot create source"
    assert error["details"]["detail"] == {"workspace_id": "ws"}


def test_ctrl_create_success_then_duplicate(patch_store, ui_workspace):
    params = {"source_id": "csv-http", "type": "csv", "path": "/x.csv"}
    with memory_store():
        first = call("POST", SOURCES, params, {"Idempotency-Key": "create-first"})
        again = call("POST", SOURCES, params, {"Idempotency-Key": "create-again"})
    assert first[0] == 201 and data_of(first[1])["source_id"] == "csv-http"
    # 同一个编号再登记一次是冲突，不会静默替换（旧接口是 400 + ok:false）
    assert again[0] == 409 and again[1]["error"]["code"] == "RESOURCE_ID_CONFLICT"
    assert len(patch_store.rows) == 1


def test_ctrl_create_internal_failure_is_500(monkeypatch, ui_workspace):
    def fail(params):
        raise RuntimeError("metadata storage unavailable")

    monkeypatch.setattr(svc, "create_source", fail)
    with memory_store():
        status, payload = call("POST", SOURCES, {"source_id": "test", "type": "csv", "path": "/x.csv"},
                               {"Idempotency-Key": "create-crash"})
    assert status == 500
    assert payload["error"]["code"] == "INTERNAL_ERROR"


def test_update_source_keeps_password(patch_store, ui_workspace):
    svc.create_source(
        {
            "source_id": "s1",
            "type": "doris",
            "host": "h",
            "port": 9030,
            "user": "u",
            "password": "old",
            "database": "d",
        }
    )
    # 编辑时密码留空：沿用已保存的密码；这里只改说明，不改连接地址
    out = svc.update_source({"source_id": "s1", "type": "doris", "description": "生产库"})
    assert out["ok"] is True
    entry = patch_store.rows["s1"]["config"]
    assert entry["host"] == "h"
    assert entry["password"] == "old"
    assert patch_store.rows["s1"]["description"] == "生产库"


def test_update_source_type_change_rejected(patch_store, ui_workspace):
    svc.create_source({"source_id": "s1", "type": "csv", "path": "/x.csv"})
    out = svc.update_source({"source_id": "s1", "type": "doris", "host": "h", "database": "d"})
    assert out["ok"] is False
    assert "type" in out["error"]


def test_delete_source(patch_store, ui_workspace, monkeypatch):
    from dataswarm.knowledge.engine.semantic import source_changes

    def delete_with_impact(source_id, workspace_id, operation_id):
        if source_id not in patch_store.rows:
            raise ValueError("source is unavailable in the current workspace")
        del patch_store.rows[source_id]
        return {"ok": True, "source_id": source_id}

    monkeypatch.setattr(source_changes, "delete_source", delete_with_impact)
    svc.create_source({"source_id": "s1", "type": "csv", "path": "/x.csv"})

    # 删除要连同它对语义、指标的影响一起处理，所以交给影响传播流程，并带上所属的工作空间
    assert svc.delete_source({"source_id": "s1"}) == {"ok": True, "source_id": "s1"}
    assert "s1" not in patch_store.rows
    assert svc.delete_source({"source_id": "s1"})["ok"] is False


def test_test_connection_csv(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    f = tmp_path / "a.csv"
    f.write_text("x\n1\n", encoding="utf-8")
    assert svc.test_connection({"type": "csv", "path": str(f)})["ok"] is True
    assert svc.test_connection({"type": "csv", "path": str(tmp_path / "no-such")})["ok"] is False


def test_test_connection_edit_keep_password(monkeypatch, tmp_path):
    """编辑态密码留空（KEEP 哨兵）：测试连接回填已存密码，不再以空密码连库。"""
    from dataswarm.knowledge.engine.datasource import store as ds_store
    from dataswarm.knowledge.engine.common import workspace_context

    meta_db = tmp_path / "metadata.db"
    meta_ref = f"sqlite:///{meta_db.as_posix()}"

    class _Ctx:
        workspace_id = "test"
        name = "test"
        business_db_ref = meta_ref
        metadata_db_ref = meta_ref

    monkeypatch.setattr(workspace_context, "current_workspace", lambda: _Ctx())
    repo_schema = Path(__file__).resolve().parents[3] / "deploy" / "schema"
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(repo_schema))
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", str(meta_db))
    ds_store._initialized_refs.clear()

    ds_store.insert_source(
        "prod",
        "doris",
        "prod",
        {"host": "10.0.0.1", "port": 9030, "user": "admin", "password": "pw", "database": "olist"},
        "doris://10.0.0.1:9030/olist",
        workspace_id="test",
    )

    captured = {}

    class _FakeAdapter:
        def secret_keys(self):
            return {"password"}

        def validate(self, params):
            captured["validate"] = dict(params)

        def test_connection(self, params):
            captured["test"] = dict(params)
            return {"ok": True}

    class _FakeRegistry:
        @staticmethod
        def get_source_type(type_id):
            return _FakeAdapter()

    monkeypatch.setattr(svc, "_registry", _FakeRegistry)
    result = svc.test_connection(
        {
            "type": "doris",
            "source_id": "prod",
            "workspace_id": "test",
            "host": "10.0.0.1",
            "port": 9030,
            "user": "admin",
            "password": "__KEEP__",
            "database": "olist",
        }
    )
    assert result["ok"] is True
    assert captured["test"]["password"] == "pw"
    # 无哨兵（新建态密码留空）：原样透传，不回填
    svc.test_connection(
        {
            "type": "doris",
            "source_id": "prod",
            "workspace_id": "test",
            "host": "10.0.0.1",
            "port": 9030,
            "user": "admin",
            "password": "",
            "database": "olist",
        }
    )
    assert captured["test"]["password"] == ""


def test_test_connection_csv_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    (tmp_path / "a.csv").write_text("x\n1\n", encoding="utf-8")
    assert svc.test_connection({"type": "csv", "path": str(tmp_path)})["ok"] is True

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    result = svc.test_connection({"type": "csv", "path": str(empty_dir)})
    assert result["ok"] is False
    # 文案以 0c027e005 错误通道批次为准（directory contains no CSV workbooks/files）
    assert "no CSV workbooks/files" in result["error"]


def test_test_connection_excel(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    from openpyxl import Workbook

    f = tmp_path / "orders.xlsx"
    workbook = Workbook()
    workbook.active.title = "orders"
    workbook.active.append(["id", "name"])
    workbook.active.append([1, "foo"])
    workbook.save(f)
    workbook.close()

    assert svc.test_connection({"type": "excel", "path": str(f)})["ok"] is True
    assert svc.test_connection({"type": "excel", "path": str(tmp_path / "no-such.xlsx")})["ok"] is False


def test_test_connection_excel_legacy_xls(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "JIUWENSWARM_DATA_ROOTS",
        str(Path(__file__).parent.resolve()) + os.pathsep + str(tmp_path),
    )
    """.xls（BIFF8）连通性校验走 xlrd 分支；损坏文件报错。"""
    pytest.importorskip("xlrd", reason="xlrd is not installed")
    fixture = Path(__file__).parent / "fixtures" / "legacy.xls"
    assert fixture.exists(), "missing fixture: tests/unit/channel/fixtures/legacy.xls"

    assert svc.test_connection({"type": "excel", "path": str(fixture)})["ok"] is True

    broken = tmp_path / "broken.xls"
    broken.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    result = svc.test_connection({"type": "excel", "path": str(broken)})
    assert result["ok"] is False
    assert result["error"]


# --------------------------------------------------------------------------
# 类型注册器（可扩展性）
# --------------------------------------------------------------------------
def test_registry_lists_builtin_types():
    types = {t["type_id"] for t in _registry.list_source_types()}
    assert {"doris", "mysql", "csv", "excel"}.issubset(types)


def test_registry_catalog_has_categories_and_planned_types():
    catalog = {t["type_id"]: t for t in _registry.list_source_types()}
    assert catalog["doris"]["category"] == "message"
    assert catalog["csv"]["category"] == "file"
    # PostgreSQL 有真实实例证据；Hologres 仅验证 PG 兼容端，未完成原厂验收。
    for type_id in ("postgresql", "hologres"):
        assert catalog[type_id]["available"] is True
        assert catalog[type_id]["engine"] == "sqlalchemy"
        assert catalog[type_id]["unavailable_reason"] == ""
    # 文件和对象存储映射到 DuckDB；S3 / OSS 的兼容端验证边界见验收 README。
    for type_id in ("parquet", "json", "s3", "oss"):
        assert catalog[type_id]["available"] is True
        assert catalog[type_id]["engine"] == "duckdb"
        assert catalog[type_id]["unavailable_reason"] == ""
    # FTP / SFTP 通过 staged 暂存后交由 DuckDB 查询。
    assert catalog["ftp"]["available"] is True
    assert catalog["ftp"]["engine"] == "staged"
    # HBase 使用 sampled 引擎，standalone / Thrift 实例记录见验收 README。
    assert catalog["hbase"]["available"] is True
    assert catalog["hbase"]["engine"] == "sampled"
    assert catalog["hbase"]["unavailable_reason"] == ""
    # HDFS 经 WebHDFS 暂存，与 FTP 共用 staged 引擎。
    assert catalog["hdfs"]["available"] is True
    assert catalog["hdfs"]["engine"] == "staged"
    assert catalog["hdfs"]["unavailable_reason"] == ""
    # SQL Server 的 LocalDB 实例范围见验收 README。
    assert catalog["sqlserver"]["available"] is True
    assert catalog["sqlserver"]["engine"] == "sqlalchemy"
    assert catalog["sqlserver"]["unavailable_reason"] == ""
    for type_id, entry in catalog.items():
        if _registry.get_source_type(type_id).released:
            continue
        assert entry["available"] is False
        # 发布状态与驱动缺失分别报告。
        assert entry["unavailable_reason"] == "not_released"
    # 已实现适配器须声明连接字段；实现状态与发布状态分别检查。
    for type_id in ("sqlserver",):
        assert catalog[type_id]["fields"], type_id
    # 纯占位类型没有可填写的连接字段。
    for type_id in ("kafka", "rest_api", "erp"):
        assert catalog[type_id]["fields"] == [], type_id
    # MongoDB 经采样建模后物化到 DuckDB。
    assert catalog["mongodb"]["available"] is True
    assert catalog["mongodb"]["engine"] == "sampled"
    for type_id in ("json", "parquet", "ftp", "oss", "s3", "hdfs"):
        assert catalog[type_id]["category"] == "file"
    for type_id in ("redis", "hbase", "mongodb"):
        assert catalog[type_id]["category"] == "nosql"
    # Redis 使用 sampled 引擎。
    assert catalog["redis"]["available"] is True
    assert catalog["redis"]["engine"] == "sampled"
    for type_id in ("rest_api", "webhook", "erp", "crm", "oa"):
        assert catalog[type_id]["category"] == "api"
    for type_id in ("kafka", "rabbitmq", "rocketmq", "hive", "spark"):
        assert catalog[type_id]["category"] == "message"


def test_registry_planned_type_rejects_create_and_test(patch_store):
    out = svc.create_source({"source_id": "s", "type": "oracle", "host": "h"})
    assert out["ok"] is False
    assert "not available yet" in out["error"]
    out = svc.test_connection({"type": "oracle", "host": "h", "port": 1521, "database": "d"})
    assert out["ok"] is False
    assert "not available yet" in out["error"]


def test_implemented_but_unreleased_type_is_still_refused(patch_store, monkeypatch):
    """发布闸门须先于合法配置的引用构造和连接探测。"""

    class UnreleasedAdapter(_registry.SourceTypeAdapter):
        type_id = "unreleased_fixture"
        released = False
        fields = [_registry.SourceField("host", "Host", required=True)]

        def validate(self, params):
            assert params["host"] == "fixture.invalid"

        def build_ref(self, config):
            pytest.fail("unreleased source must not build a reference")

        def test_connection(self, config):
            pytest.fail("unreleased source must not probe a connection")

    monkeypatch.setitem(_registry._SOURCE_TYPE_REGISTRY, UnreleasedAdapter.type_id, UnreleasedAdapter)
    valid = {"source_id": "unreleased-fixture", "type": UnreleasedAdapter.type_id, "host": "fixture.invalid"}
    _registry.get_source_type(UnreleasedAdapter.type_id).validate(valid)
    for operation in (svc.create_source, svc.test_connection):
        out = operation(valid)
        assert out["ok"] is False
        assert "not available yet" in out["error"]
        assert out["unavailable_reason"] == "not_released"


def test_registry_type_catalog_has_fields():
    catalog = _registry.list_source_types()
    doris = next(t for t in catalog if t["type_id"] == "doris")
    keys = [f["key"] for f in doris["fields"]]
    assert "password" in keys
    assert any(f["secret"] for f in doris["fields"])
    assert "be_host" in keys
    assert "be_http_port" in keys
    be_port = next(f for f in doris["fields"] if f["key"] == "be_http_port")
    assert be_port["required"] is False


def test_registry_doris_validate_optional_be_port():
    adapter = _registry.get_source_type("doris")
    base = {"host": "10.0.0.1", "port": 9030, "database": "olist"}
    adapter.validate({**base, "be_host": "10.0.0.2", "be_http_port": 8040})
    adapter.validate({**base, "be_host": "", "be_http_port": ""})
    with pytest.raises(ValueError, match="be_http_port"):
        adapter.validate({**base, "be_http_port": "abc"})
    with pytest.raises(ValueError, match="be_http_port"):
        adapter.validate({**base, "be_http_port": 70000})


def test_registry_unknown_type():
    with pytest.raises(ValueError, match="unknown source type"):
        _registry.get_source_type("nonexistent_db")


def test_registry_public_config_masks_secrets():
    adapter = _registry.get_source_type("doris")
    public = adapter.public_config({"host": "h", "user": "u", "password": "secret"})
    assert public["host"] == "h"
    assert public["password"] == ""


def test_list_source_types_service():
    out = svc.list_source_types()
    assert out["ok"] is True
    assert len(out["types"]) >= 3


# --------------------------------------------------------------------------
# store 层：真实 sqlite 元数据库（验证 DDL + CRUD SQL + 凭据查找）
# --------------------------------------------------------------------------
def test_store_crud_against_sqlite(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.datasource import store as ds_store
    from dataswarm.knowledge.engine.common import workspace_context

    meta_db = tmp_path / "metadata.db"
    meta_ref = f"sqlite:///{meta_db.as_posix()}"

    class _Ctx:
        workspace_id = "test"
        name = "test"
        business_db_ref = meta_ref
        metadata_db_ref = meta_ref

    monkeypatch.setattr(workspace_context, "current_workspace", lambda: _Ctx())
    # 运行时 schema 目录（~/.jiuwenswarm/deploy-schema）是同步副本，可能没有新 DDL；
    # 测试显式指向仓库 deploy/schema（ensure.py 支持的 env 覆盖）。
    repo_schema = Path(__file__).resolve().parents[3] / "deploy" / "schema"
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(repo_schema))
    # store 层走全局 db_ref：显式指向 tmp 元数据库，避免污染 ~/.jiuwenswarm/datasources.db
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", str(meta_db))
    ds_store._initialized_refs.clear()

    ds_store.insert_source(
        "prod",
        "doris",
        "prod",
        {"host": "10.0.0.1", "port": 9030, "user": "admin", "password": "pw", "database": "olist"},
        "doris://10.0.0.1:9030/olist",
    )
    row = ds_store.get_source("prod")
    assert row is not None
    assert row["db_ref"] == "doris://10.0.0.1:9030/olist"
    assert row["config"]["password"] == "pw"

    creds = ds_store.find_credentials("doris", "10.0.0.1", 9030, "olist")
    assert creds == {"user": "admin", "password": "pw"}

    # 连接地址不变，只改凭据：允许直接更新
    ds_store.update_source_row(
        "prod",
        "doris",
        "prod",
        {"host": "10.0.0.1", "port": 9030, "user": "dba", "password": "new", "database": "olist"},
        "doris://10.0.0.1:9030/olist",
    )
    assert ds_store.find_credentials("doris", "10.0.0.1", 9030, "olist") == {"user": "dba", "password": "new"}

    # 改连接地址会影响依赖这个数据源的指标和语义快照，必须走影响传播，这里直接拒绝
    with pytest.raises(ValueError, match="impact propagation"):
        ds_store.update_source_row(
            "prod",
            "doris",
            "prod",
            {"host": "10.0.0.2", "port": 9030, "user": "dba", "password": "new", "database": "olist"},
            "doris://10.0.0.2:9030/olist",
        )

    assert len(ds_store.list_sources()) == 1
    ds_store.delete_source_row("prod")
    assert ds_store.get_source("prod") is None


def test_store_find_credentials_exposes_be_endpoint(monkeypatch, tmp_path):
    """doris 源带 be_host/be_http_port 时随凭据一起透出（建仓 HTTP 导入用）。"""
    from dataswarm.knowledge.engine.datasource import store as ds_store
    from dataswarm.knowledge.engine.common import workspace_context

    meta_db = tmp_path / "metadata.db"
    meta_ref = f"sqlite:///{meta_db.as_posix()}"

    class _Ctx:
        workspace_id = "test"
        name = "test"
        business_db_ref = meta_ref
        metadata_db_ref = meta_ref

    monkeypatch.setattr(workspace_context, "current_workspace", lambda: _Ctx())
    repo_schema = Path(__file__).resolve().parents[3] / "deploy" / "schema"
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(repo_schema))
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", str(meta_db))
    ds_store._initialized_refs.clear()

    ds_store.insert_source(
        "prod",
        "doris",
        "prod",
        {
            "host": "10.0.0.1",
            "port": 9030,
            "user": "admin",
            "password": "pw",
            "database": "olist",
            "be_host": "10.0.0.2",
            "be_http_port": 8041,
        },
        "doris://10.0.0.1:9030/olist",
    )
    creds = ds_store.find_credentials("doris", "10.0.0.1", 9030, "olist")
    assert creds == {"user": "admin", "password": "pw", "be_host": "10.0.0.2", "be_http_port": 8041}

    # 去掉 BE 字段之后：凭据结构不变（严格相等保证消费方 spec.update 只补已知 key）
    ds_store.update_source_row(
        "prod",
        "doris",
        "prod",
        {"host": "10.0.0.1", "port": 9030, "user": "admin", "password": "pw", "database": "olist"},
        "doris://10.0.0.1:9030/olist",
    )
    assert ds_store.find_credentials("doris", "10.0.0.1", 9030, "olist") == {"user": "admin", "password": "pw"}


# --------------------------------------------------------------------------
# store 层：工作空间元数据库隔离（注册隔离 + 消费跨空间）
# --------------------------------------------------------------------------
def _patch_two_workspaces(monkeypatch, tmp_path):
    """两个 UI 工作空间，各自独立 sqlite 元数据库。"""
    from dataswarm.knowledge.engine.datasource import store as ds_store
    from dataswarm.knowledge.engine.common import workspace_context

    meta_a = tmp_path / "workspace_a.db"
    meta_b = tmp_path / "workspace_b.db"
    ref_a = f"sqlite:///{meta_a.as_posix()}"
    ref_b = f"sqlite:///{meta_b.as_posix()}"

    class _CtxA:
        workspace_id = "ws_a"
        name = "A"
        business_db_ref = ""
        metadata_db_ref = ref_a

    class _CtxB:
        workspace_id = "ws_b"
        name = "B"
        business_db_ref = ""
        metadata_db_ref = ref_b

    contexts = {"ws_a": _CtxA(), "ws_b": _CtxB()}
    monkeypatch.setattr(workspace_context, "resolve", lambda wid=None: contexts[wid])
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: contexts["ws_a"])
    monkeypatch.setattr(workspace_context, "list_workspaces", lambda: list(contexts.values()))
    monkeypatch.delenv("JIUWENSWARM_DATASOURCE_DB", raising=False)
    repo_schema = Path(__file__).resolve().parents[3] / "deploy" / "schema"
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(repo_schema))
    ds_store._initialized_refs.clear()
    return ds_store, ref_a, ref_b


def test_store_workspace_isolation(monkeypatch, tmp_path):
    """A 空间注册的源对 B 空间不可见（注册隔离）。"""
    ds_store, ref_a, ref_b = _patch_two_workspaces(monkeypatch, tmp_path)

    ds_store.insert_source(
        "src_a",
        "csv",
        "src_a",
        {"path": "/data/a.csv"},
        "/data/a.csv",
        workspace_id="ws_a",
    )
    assert [s["source_id"] for s in ds_store.list_sources(workspace_id="ws_a")] == ["src_a"]
    assert ds_store.list_sources(workspace_id="ws_b") == []
    assert ds_store.get_source("src_a", workspace_id="ws_a") is not None
    assert ds_store.get_source("src_a", workspace_id="ws_b") is None
    # 未指定空间 = 当前空间（ws_a）
    assert ds_store.get_source("src_a") is not None

    # 同名 source_id 可在不同空间各自注册
    ds_store.insert_source(
        "src_a",
        "csv",
        "src_a",
        {"path": "/data/b.csv"},
        "/data/b.csv",
        workspace_id="ws_b",
    )
    assert ds_store.get_source("src_a", workspace_id="ws_b")["config"]["path"] == "/data/b.csv"

    # 按空间删除互不影响
    ds_store.delete_source_row("src_a", workspace_id="ws_a")
    assert ds_store.get_source("src_a", workspace_id="ws_a") is None
    assert ds_store.get_source("src_a", workspace_id="ws_b") is not None


def test_store_find_source_cross_workspace(monkeypatch, tmp_path):
    """消费语义：B 空间可查到 A 空间注册的源（绑定/探测用）。"""
    ds_store, ref_a, ref_b = _patch_two_workspaces(monkeypatch, tmp_path)

    ds_store.insert_source(
        "shared",
        "csv",
        "shared",
        {"path": "/data/s.csv"},
        "/data/s.csv",
        workspace_id="ws_a",
    )
    assert ds_store.get_source("shared", workspace_id="ws_b") is None
    found = ds_store.find_source("shared", workspace_id="ws_b")
    assert found is not None
    assert found["config"]["path"] == "/data/s.csv"
    assert ds_store.find_source("missing", workspace_id="ws_b") is None


def test_store_find_credentials_cross_workspace(monkeypatch, tmp_path):
    """凭据补全不得跨工作空间扫描 secret。"""
    ds_store, ref_a, ref_b = _patch_two_workspaces(monkeypatch, tmp_path)

    ds_store.insert_source(
        "doris_prod",
        "doris",
        "doris_prod",
        {"host": "10.0.0.9", "port": 9030, "user": "admin", "password": "pw", "database": "olist"},
        "doris://10.0.0.9:9030/olist",
        workspace_id="ws_a",
    )
    # ws_b 未注册或绑定该源时，不得读取 ws_a 的凭据。
    creds = ds_store.find_credentials("doris", "10.0.0.9", 9030, "olist", workspace_id="ws_b")
    assert creds == {}
    # 完全未命中返回空
    assert ds_store.find_credentials("doris", "10.9.9.9", 9030, "olist", workspace_id="ws_b") == {}


def test_store_find_credentials_without_workspace_context(monkeypatch, tmp_path):
    """多空间缺少明确上下文时返回空凭据，不遍历其他空间补全 secret。"""
    from dataswarm.knowledge.engine.common import workspace_context

    ds_store, ref_a, ref_b = _patch_two_workspaces(monkeypatch, tmp_path)

    def _raise_ctx_required():
        raise workspace_context.WorkspaceContextRequired(["ws_a", "ws_b"])

    monkeypatch.setattr(workspace_context, "current_workspace", _raise_ctx_required)

    ds_store.insert_source(
        "doris_prod",
        "doris",
        "doris_prod",
        {"host": "10.0.0.9", "port": 9030, "user": "admin", "password": "pw", "database": "olist"},
        "doris://10.0.0.9:9030/olist",
        workspace_id="ws_a",
    )
    creds = ds_store.find_credentials("doris", "10.0.0.9", 9030, "olist")
    assert creds == {}


def test_lookup_source_credentials_caches_misses(monkeypatch, tmp_path):
    """缓存当前凭据查找范围内的未命中，避免重复解析时反复查询。"""
    from dataswarm.knowledge.engine.access import db_connector

    ds_store, ref_a, ref_b = _patch_two_workspaces(monkeypatch, tmp_path)
    db_connector.invalidate_source_credentials_cache()

    calls = {"count": 0}
    original = ds_store.find_credentials

    def _counting(db_type, host, port, database, workspace_id=None):
        calls["count"] += 1
        return original(db_type, host, port, database, workspace_id=workspace_id)

    monkeypatch.setattr(ds_store, "find_credentials", _counting)

    key = ("doris", "10.0.0.1", 9030, "olist")
    assert db_connector._lookup_source_credentials(*key) == {}
    assert db_connector._lookup_source_credentials(*key) == {}
    assert calls["count"] == 1

    db_connector.invalidate_source_credentials_cache()
    assert db_connector._lookup_source_credentials(*key) == {}
    assert calls["count"] == 2
