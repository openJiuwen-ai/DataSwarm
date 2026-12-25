# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""databases schema-snapshot 批量探测单测（方案批次 2 / G18）。

POST /api/dataagent/databases/schema-snapshot 一次返回全表 schema/索引/DDL，消除 schema-inspector 快照
33 表×4-5 查询的 150+ 次 HTTP 往返。接口层的用例经 ``/v1`` 路由：
``POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables:schema-snapshot``。
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.databases import service as svc
from dataswarm.knowledge.engine.datasource import access
from dataswarm.knowledge.service.v1.domains import data_sources  # noqa: F401 —— 导入即登记接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of


class _FakeConnector:
    """模拟 db_connector 进程内批量探测。fail_tables 里的表 schema 抛错。"""

    def __init__(self, table_names, fail_tables=()):
        self._names = table_names
        self._fail = set(fail_tables)
        self.calls: list[tuple] = []

    def tables(self, db_ref):
        self.calls.append(("tables", db_ref))
        return {"tables": self._names, "table_count": len(self._names), "db": {"type": "doris"}}

    def schema(self, db_ref, table):
        self.calls.append(("schema", table))
        if table in self._fail:
            raise RuntimeError(f"schema fail {table}")
        return {"table": table, "columns": [{"name": "id", "type": "int", "null": False, "key": "PRI"}],
                "db": {}}

    def list_indexes(self, db_ref, table):
        self.calls.append(("indexes", table))
        if table in self._fail:
            raise RuntimeError(f"index fail {table}")
        return {"table": table, "indexes": [{"name": "PRIMARY", "columns": ["id"], "unique": True}],
                "db": {}}

    def show_create_table(self, db_ref, table):
        self.calls.append(("show_create", table))
        if table in self._fail:
            raise RuntimeError(f"show create fail {table}")
        return {"table": table, "create_sql": f"CREATE TABLE {table} (id int)", "db": {}}


@pytest.fixture
def patch_connector(monkeypatch):
    fake = _FakeConnector(["ods_a", "dwd_b", "dws_c"], fail_tables={"dws_c"})
    monkeypatch.setattr(svc, "db_connector", fake)
    return fake


# --------------------------------------------------------------------------
# service 层
# --------------------------------------------------------------------------
def test_schema_snapshot_all_tables(patch_connector):
    """无 tables 参数 → 全表快照，每表含 columns/indexes/create_sql。"""
    out = svc.schema_snapshot("doris://h/d")
    assert out["ok"] is True
    assert out["table_count"] == 3
    assert {t["table"] for t in out["tables"]} == {"ods_a", "dwd_b", "dws_c"}
    a = next(t for t in out["tables"] if t["table"] == "ods_a")
    assert a["columns"][0]["name"] == "id"
    assert a["indexes"][0]["unique"] is True
    assert "CREATE TABLE ods_a" in a["create_sql"]


def test_schema_snapshot_selected_tables(patch_connector):
    """tables 参数指定子集 → 只快照指定表。"""
    out = svc.schema_snapshot("doris://h/d", tables=["ods_a"])
    assert out["ok"] is True
    assert out["table_count"] == 1
    assert out["tables"][0]["table"] == "ods_a"


def test_schema_snapshot_single_table_failure_isolated(patch_connector):
    """单表探测失败不炸整体：失败表记 error 字段，其余正常。"""
    out = svc.schema_snapshot("doris://h/d")
    assert out["ok"] is True
    bad = next(t for t in out["tables"] if t["table"] == "dws_c")
    assert bad["error"]
    good = next(t for t in out["tables"] if t["table"] == "ods_a")
    assert "error" not in good


def test_schema_snapshot_elapsed_ms_reported(patch_connector):
    out = svc.schema_snapshot("doris://h/d")
    assert isinstance(out["elapsed_ms"], int)


def test_schema_snapshot_tables_failure(patch_connector, monkeypatch):
    """tables() 本身失败 → ok:false envelope。"""
    def boom(db_ref):
        raise RuntimeError("conn refused")
    monkeypatch.setattr(patch_connector, "tables", boom)
    out = svc.schema_snapshot("doris://h/d")
    assert out["ok"] is False
    assert "conn refused" in out["error"]


# --------------------------------------------------------------------------
# 接口层（/v1 路由）
# --------------------------------------------------------------------------
SNAPSHOT = "/v1/workspaces/ws1/data-sources/orders/catalog/tables:schema-snapshot"


@pytest.fixture
def workspace(monkeypatch):
    """/v1 路由分发前会解析路径里的工作空间：让它认可 ``ws1``。"""
    context = workspace_context.WorkspaceContext("ws1", "ws1", "", "sqlite:///unused.db")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)


def test_controller_post_schema_snapshot(patch_connector, workspace, monkeypatch):
    # 数据源编号在路径里，接口先把它解析成连接串（数据源 orders 对应 doris://h/d）
    resolved = access.ResolvedSource("ws1", {"source_id": "orders", "db_ref": "doris://h/d"})
    monkeypatch.setattr(access, "resolve_source", lambda *args, **kwargs: resolved)
    status, payload = call("POST", SNAPSHOT, {"tables": ["ods_a"]})
    assert status == 200
    snapshot = data_of(payload)
    assert snapshot["table_count"] == 1 and "ok" not in snapshot


def test_controller_post_schema_snapshot_without_source_returns_404(patch_connector, workspace, monkeypatch):
    """路径里没有数据源编号：匹配不到接口，不会去探测任何表（旧接口是 400）。"""
    monkeypatch.setattr(access, "resolve_source", lambda *args, **kwargs: pytest.fail("source resolved"))
    status, _payload = call("POST", "/v1/workspaces/ws1/data-sources/catalog/tables:schema-snapshot",
                            {"tables": ["ods_a"]})
    assert status == 404 and patch_connector.calls == []


def test_controller_post_unknown_route_404(patch_connector, workspace):
    assert call("POST", "/v1/workspaces/ws1/data-sources/orders/catalog/tables:unknown", {})[0] == 404
