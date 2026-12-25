# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Datasource labels and encoded path segments must retain workspace binding."""
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from dataswarm.knowledge.engine.access.business_data.base import TableNotFoundError
from dataswarm.knowledge.engine.common import workspace_context as wc
from dataswarm.knowledge.engine.databases import service as svc
from dataswarm.knowledge.engine.datasource import access
from dataswarm.knowledge.service.v1.domains import data_sources  # noqa: F401 —— 导入即登记接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

TABLES = "/v1/workspaces/test/data-sources/orders/catalog/tables"


@pytest.fixture
def workspace(monkeypatch):
    """/v1 路由分发前会解析路径里的工作空间：让它认可 ``test``。"""
    monkeypatch.setattr(wc, "resolve", lambda workspace_id=None: SimpleNamespace(workspace_id="test"))


@pytest.mark.parametrize("ref,name", [
    ("postgresql://host:5432/warehouse", "warehouse"),
    ("sqlserver://host:1433/warehouse", "warehouse"),
    ("redis://host:6379/0", "0"),
    ("hbase://host:9090", "hbase"),
    ("ddl://0123456789abcdef", "ddl"),
    ("duckdb://D:/fixture/orders.parquet?source_type=parquet&table_name=orders", "orders.parquet"),
    ("duckdb://sftp://host:22/orders.csv?source_type=ftp&table_name=orders", "orders"),
    ("duckdb://hdfs://host:9870/orders.csv?source_type=hdfs&table_name=orders", "orders"),
])
def test_public_selector_is_constrained_to_the_bound_ref(monkeypatch, ref, name):
    monkeypatch.setattr(wc, "resolve", lambda workspace_id: SimpleNamespace(workspace_id="test", business_db_ref=ref))
    assert wc.business_database_name(ref) == name
    assert wc.validate_business_database_name("test", name) == ref
    with pytest.raises(wc.WorkspaceRefNotAllowed):
        wc.validate_business_database_name("test", "other-source")


def test_encoded_ref_and_table_are_preserved_by_route(monkeypatch, workspace):
    ref, table = "redis://host:6379/0", "hash:orders/2026:*"
    seen = []
    def resolve(source_id, db_ref="", workspace_id=None):
        seen.append((source_id, db_ref, workspace_id))
        return access.ResolvedSource("test", {"source_id": source_id, "db_ref": ref})
    monkeypatch.setattr(access, "resolve_source", resolve)
    monkeypatch.setattr(svc, "preview_table", lambda *args: {"arguments": args})

    status, payload = call("GET", f"{TABLES}/{quote(table, safe='')}/page?offset=10&limit=5")
    assert seen == [("orders", "", "test")]
    assert status == 200
    assert data_of(payload) == {"arguments": (ref, table, 5, 10), "workspace_id": "test"}


def _detail_route(monkeypatch, raises):
    monkeypatch.setattr(access, "resolve_source", lambda source_id, db_ref="", workspace_id=None:
                        access.ResolvedSource("test", {"source_id": source_id, "db_ref": db_ref}))

    def detail(*args):
        raise raises

    monkeypatch.setattr(svc, "get_table_detail", detail)


def test_table_not_found_maps_to_404(monkeypatch, workspace):
    message = "table 'index_info' not found in this datasource"
    _detail_route(monkeypatch, TableNotFoundError(message))
    status, payload = call("GET", f"{TABLES}/index_info")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    assert payload["error"]["message"] == message


def test_key_error_is_not_masked_as_table_not_found(monkeypatch, workspace):
    """LookupError 是 KeyError 的基类：按基类捕获会把服务端缺陷伪装成 404。"""
    _detail_route(monkeypatch, KeyError("workspace_business_db_ref"))
    status, payload = call("GET", f"{TABLES}/t1")
    assert status == 500 and payload["error"]["code"] == "INTERNAL_ERROR"
    assert "workspace_business_db_ref" not in str(payload)


def test_missing_source_does_not_browse(monkeypatch, workspace):
    """路径里没有数据源编号的请求匹配不到接口（旧接口是 400 bad_request），表浏览不会被调用。"""
    monkeypatch.setattr(svc, "get_table_detail", lambda *args: pytest.fail("DAO opened"))
    status, payload = call("GET", "/v1/workspaces/test/data-sources/catalog/tables/orders")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
