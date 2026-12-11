# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Datasource labels and encoded path segments must retain workspace binding."""
from types import SimpleNamespace
from urllib.parse import quote, urlparse, parse_qs

import pytest

from dataswarm.knowledge.engine.common import workspace_context as wc
from dataswarm.knowledge.engine.access.business_data.base import TableNotFoundError
from dataswarm.knowledge.engine.databases import controller as ctrl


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


def test_encoded_ref_and_table_are_preserved_by_controller(monkeypatch):
    ref, table = "redis://host:6379/0", "hash:orders/2026:*"
    url = (
        f"/api/dataagent/databases/{quote(ref, safe='')}/tables/{quote(table, safe='')}"
        "/preview?workspace_id=test&source_id=orders&offset=10&limit=5"
    )
    seen = []
    def resolve(source_id, db_ref="", workspace_id=None):
        seen.append((source_id, db_ref, workspace_id))
        return SimpleNamespace(row={"db_ref": ref})
    monkeypatch.setattr(ctrl, "resolve_source", resolve)
    monkeypatch.setattr(ctrl.svc, "preview_table", lambda *args: {"arguments": args})

    class Handler:
        _query_arg = staticmethod(lambda parsed, key: (parse_qs(parsed.query).get(key) or [""])[0])

        def _write_json(self, status, body):
            self.response = status, body

    handler = Handler()
    ctrl.handle_get(handler, urlparse(url))
    assert seen == [("orders", "", "test")]
    assert handler.response == (200, {"arguments": (ref, table, 5, 10)})


class _Handler:
    _query_arg = staticmethod(lambda parsed, key: (parse_qs(parsed.query).get(key) or [""])[0])

    def _write_json(self, status, body):
        self.response = status, body


def _detail_url(ref: str, table: str) -> str:
    return (f"/api/dataagent/databases/stockindex.duckdb/tables/{quote(table, safe='')}"
            f"?db_ref={quote(ref, safe='')}&workspace_id=test&source_id=orders")


def _route(monkeypatch, raises):
    monkeypatch.setattr(ctrl, "resolve_source", lambda source_id, db_ref="", workspace_id=None:
                        SimpleNamespace(row={"db_ref": db_ref}))

    def detail(*args):
        raise raises

    monkeypatch.setattr(ctrl.svc, "get_table_detail", detail)


def test_table_not_found_maps_to_404(monkeypatch):
    _route(monkeypatch, TableNotFoundError("table 'index_info' not found in this datasource"))
    handler = _Handler()
    ctrl.handle_get(handler, urlparse(_detail_url("duckdb://D:/s.duckdb?source_type=duckdb", "index_info")))
    assert handler.response == (
        404, {"error": "not_found", "detail": "table 'index_info' not found in this datasource"})


def test_key_error_is_not_masked_as_table_not_found(monkeypatch):
    """LookupError 是 KeyError 的基类：按基类捕获会把服务端缺陷伪装成 404。"""
    _route(monkeypatch, KeyError("workspace_business_db_ref"))
    handler = _Handler()
    ctrl.handle_get(handler, urlparse(_detail_url("duckdb://D:/s.duckdb?source_type=duckdb", "t1")))
    status, body = handler.response
    assert status == 500 and body["error"] == "internal_error"


def test_missing_source_does_not_browse(monkeypatch):
    monkeypatch.setattr(ctrl.svc, "get_table_detail", lambda *args: pytest.fail("DAO opened"))
    handler = _Handler()
    ctrl.handle_get(handler, urlparse("/api/dataagent/databases/db/tables/orders"))
    assert handler.response == (400, {"error": "bad_request", "detail": "source_id is required for business access"})
