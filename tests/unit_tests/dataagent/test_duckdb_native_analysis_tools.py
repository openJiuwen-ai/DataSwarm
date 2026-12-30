# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""真实 DuckDB 文件上的数分工具回归；仅替换 dwcli 传输，不调用模型。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import socket
import sys

import pytest

from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.common import workspace_context


SCRIPTS = Path(__file__).resolve().parents[3] / "dataswarm" / "skills" / "nl2sql" / "scripts"


def _load(name, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def tools(tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    metadata_ref = f"sqlite://{tmp_path / 'metadata.db'}"
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", metadata_ref)
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", metadata_ref)
    monkeypatch.setattr(dbc, "_read_config_section", lambda _: {})
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("network access forbidden"))
    path = tmp_path / "analysis.duckdb"
    with duckdb.connect(str(path)) as connection:
        connection.execute('CREATE SCHEMA "sales.area"')
        connection.execute('CREATE TABLE "sales.area"."订单 \"\"明细" '
                           '(id INTEGER PRIMARY KEY, region VARCHAR NOT NULL, revenue DECIMAL(8,2))')
        connection.execute('INSERT INTO "sales.area"."订单 \"\"明细" '
                           "VALUES (1, '华东', 12.50), (2, '华南', 7.25), (3, '华东', 3.00)")
        connection.execute('COMMENT ON COLUMN "sales.area"."订单 \"\"明细".region IS \'地区\'')
        connection.execute('CREATE TABLE main.orders (region VARCHAR, revenue INTEGER)')
        connection.execute("INSERT INTO main.orders VALUES ('wrong schema', 999)")
    ref = dbc.build_file_source_ref("duckdb", str(path))
    token = workspace_context.set_current(None)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    client = _load("_db_client", monkeypatch)
    # 多源通道：_db_client 经 source_id（env）选源，db_ref 已退役
    monkeypatch.setattr(client, "source_id", lambda: "native-orders")
    from dataswarm.knowledge.engine.datasource import access, store

    monkeypatch.setattr(store, "list_sources_readonly", lambda workspace_id=None: [
        {"source_id": "native-orders", "workspace_id": "test", "source_type": "duckdb",
         "enabled": True, "db_ref": ref, "config": {}}])
    monkeypatch.setattr(workspace_context, "list_workspaces", lambda: [])
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: None)
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: workspace_context.WorkspaceContext(
        "test", "test", ref, metadata_ref))
    calls = []

    def local_transport(*args, **kwargs):
        calls.append(args)
        group, action, *flags = args
        params = dict(zip(flags[::2], flags[1::2]))
        if group == "datasource" or (group, action) == ("sql", "run"):
            body = {"operation": "query" if group == "sql" else action, "source_id": params["--source-id"]}
            if "--table" in params:
                body["dataset"] = params["--table"]
            if "--columns" in params:
                body["columns"] = params["--columns"].split(",")
            if "--limit" in params:
                body["limit"] = int(params["--limit"])
            if group == "sql":
                assert params["--sql-file"] == "-"
                body["sql"] = kwargs["stdin"]
            return access.read(body)
        if (group, action) == ("semantic", "field-context"):
            body = json.loads(Path(params["--json-file"]).read_text(encoding="utf-8"))
            assert body["source_id"] == "native-orders"
            assert body["tables"] and all(table["columns"] for table in body["tables"])
            return {"packs": {"schema_tables": []}, "warnings": ["field_profiles_missing_snapshot"]}
        raise AssertionError(f"unexpected tool request: {group}/{action}")

    monkeypatch.setattr(client.db_connector, "_dwcli", local_transport)
    modules = {name: _load(name, monkeypatch)
               for name in ("get_schema", "recall_tables", "sample_dim_values", "check_table_rows")}
    monkeypatch.setattr(modules["recall_tables"], "metric_recall", lambda *_a, **_k: {
        "candidates": [], "channel_status": "no_hit"})
    modules.update(client=client, calls=calls, path=path)
    try:
        yield modules
    finally:
        workspace_context.reset(token)
        dbc._invalidate(metadata_ref, read_only=True)
        dbc._invalidate(metadata_ref, read_only=False)


TABLE = '"sales.area"."订单 ""明细"'


def test_native_table_recall_and_schema_preserve_qualified_names(tools):
    found = tools["recall_tables"]._search_duckdb("订单", 10)
    assert [item["name"] for item in found["items"]] == [TABLE]
    metadata = tools["get_schema"].get_schema(TABLE)
    assert metadata["table"] == TABLE
    region = next(column for column in metadata["columns"] if column["name"] == "region")
    assert region["comment"] == "地区" and region["nullable"] is False
    assert all(call[:2] != ("sql", "run") for call in tools["calls"])


def test_native_dimension_values_and_analysis_use_selected_schema(tools):
    before = tools["path"].read_bytes()
    values = tools["sample_dim_values"].sample_dim_values(TABLE, ["region"])
    assert values["count"] == 1
    assert set(values["dim_columns"][0]["values"]) == {"华东", "华南"}
    assert values["dim_columns"][0]["comment"] == "地区"
    client = tools["client"]
    result = client.query(f'SELECT region, SUM(revenue) FROM {client.quote_table(TABLE)} '
                          'GROUP BY region ORDER BY region')
    assert [(row[0], str(row[1])) for row in result["rows"]] == [("华东", "15.50"), ("华南", "7.25")]
    assert tools["path"].read_bytes() == before


def test_row_count_uses_resolved_schema_instead_of_file_name(tools):
    result = tools["check_table_rows"].check_table_rows([TABLE])
    assert result["ok"] and result["tables"][0]["row_count"] == 3
    assert result["tables"][0]["data_scope"]["complete"] is True


@pytest.mark.parametrize("name, expected", [
    (TABLE, TABLE),
    ("main.orders", '"main"."orders"'),
])
def test_native_table_identifier_quoting(tools, name, expected):
    assert tools["client"].quote_table(name) == expected


def test_unknown_identifier_cannot_be_used_as_an_sql_fragment(tools):
    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError

    with pytest.raises(QueryValidationError):
        tools["client"].quote_table("orders; DROP TABLE x")


def test_file_view_name_with_dot_is_one_identifier(tools, monkeypatch):
    client = tools["client"]
    # A catalog identity containing a literal dot must be returned intact by the server.
    monkeypatch.setattr(client, "schema", lambda _: {"sql_identifier": '"sales.orders"'})
    assert client.quote_table("sales.orders") == '"sales.orders"'


def test_sampled_redis_uses_catalog_recall_and_duckdb_quoting(tools, monkeypatch):
    client = tools["client"]
    monkeypatch.setattr(client, "source_id", lambda: "redis-src")
    profile_requests = []

    def transport(*args, **kwargs):
        if args[0] == "datasource":
            assert args[-2:] == ("--source-id", "redis-src")
            body = {"operation": args[1]}
            if body["operation"] == "context":
                return {"sql_dialect": "duckdb", "database": "0", "identifier_quote": '"',
                        "identifier_quote_close": '"'}
            if body["operation"] == "schema":
                return {"sql_identifier": '"hash:superstore:order:*"'}
            if body["operation"] == "schema-columns":
                return {"tables": [{"table": '"hash:superstore:order:*"',
                                    "columns": [{"name": "ship_mode", "type": "VARCHAR"}]}]}
        if args[:2] == ("glossary", "resolve"):
            return {"matches": []}
        if args[:2] == ("semantic", "vector-recall"):
            return {"tables": []}
        if args[:2] == ("semantic", "value-matches"):
            return {"values": [], "ambiguous": []}
        if args[:2] == ("semantic", "field-context"):
            body = json.loads(Path(args[3]).read_text(encoding="utf-8"))
            profile_requests.append(body)
            return {"packs": {"schema_tables": []}, "warnings": ["field_profiles_missing_snapshot"]}
        pytest.fail(f"unexpected SQL metadata lookup: {args[:2]}")

    monkeypatch.setattr(client.db_connector, "_dwcli", transport)
    assert client.source_type() == "duckdb"
    assert client.database_name() == "0"
    assert client.quote_table("hash:superstore:order:*") == '"hash:superstore:order:*"'
    assert client.quote_ident('odd"name') == '"odd""name"'
    result = tools["recall_tables"].recall_tables("ship_mode", 10)
    assert result["items"][0]["name"] == '"hash:superstore:order:*"'
    assert result["source_type"] == "duckdb"
    assert profile_requests == [{"source_id": "redis-src", "tables": [
        {"table": '"hash:superstore:order:*"', "columns": ["ship_mode"]}]}]
    assert result["field_context"]["warnings"] == ["field_profiles_missing_snapshot"]
    assert "field_profiles_missing_snapshot" in result["warnings"]


def test_registered_file_semantics_find_english_table_from_chinese_query(tools, monkeypatch):
    recall = tools["recall_tables"]
    monkeypatch.setattr(recall, "glossary_resolve", lambda *_a, **_k: {"matches": [{
        "score": 1, "match_type": "alias", "term": {"term_id": "term1", "name": "营业额",
        "definition": "仅统计已完成订单金额", "synonyms_list": ["流水"]}}]})
    monkeypatch.setattr(recall, "semantic_vector_recall", lambda *_a, **_k: {
        "tables": [{"table_name": "orders", "score": .85}]})
    monkeypatch.setattr(recall, "value_matches", lambda *_a, **_k: {})
    found = recall.recall_tables("流水", 1)
    assert found["items"][0]["name"] == '"main"."orders"'
    assert found["items"][0]["matched_on"] == ["emb"]
    assert found["glossary_terms"][0]["definition"] == "仅统计已完成订单金额"
    assert sum(call[:2] == ("semantic", "field-context") for call in tools["calls"]) == 1
    assert found["field_context"]["packs"]["schema_tables"] == []
    assert "field_profiles_missing_snapshot" in found["warnings"]


def test_sqlite_catalog_recall_does_not_query_information_schema(tools, monkeypatch):
    recall = tools["recall_tables"]
    monkeypatch.setattr(recall, "source_type", lambda: "sqlite")
    monkeypatch.setattr(recall, "glossary_resolve", lambda *_a, **_k: {"matches": []})
    monkeypatch.setattr(recall, "semantic_vector_recall", lambda *_a, **_k: {"tables": []})
    monkeypatch.setattr(recall, "value_matches", lambda *_a, **_k: {})
    found = recall.recall_tables("订单", 1)
    assert found["items"][0]["name"] == TABLE and found["source_type"] == "sqlite"
    assert all(call[:2] != ("sql", "run") for call in tools["calls"])
    assert sum(call[:2] == ("semantic", "field-context") for call in tools["calls"]) == 1
    assert "field_profiles_missing_snapshot" in found["warnings"]


def test_real_sqlite_schema_and_dimension_values(tools, monkeypatch, tmp_path):
    import sqlite3

    path = tmp_path / "sqlite.db"
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE "订单" ("地区" TEXT, amount REAL)')
        connection.executemany('INSERT INTO "订单" VALUES (?,?)', [("华东", 10), ("华南", 20)])
    monkeypatch.setattr(tools["client"], "source_id", lambda: "sqlite-src")
    from dataswarm.knowledge.engine.datasource import store
    monkeypatch.setattr(store, "list_sources_readonly", lambda workspace_id=None: [
        {"source_id": "sqlite-src", "workspace_id": "test", "source_type": "sqlite",
         "enabled": True, "db_ref": f"sqlite://{path}", "config": {"path": str(path)}}])
    metadata = tools["get_schema"].get_schema("订单")
    assert metadata["table"] == '"main"."订单"'
    assert {c["name"] for c in metadata["columns"]} == {"地区", "amount"}
    values = tools["sample_dim_values"].sample_dim_values("订单", ["地区"])
    assert set(values["dim_columns"][0]["values"]) == {"华东", "华南"}


def test_batch_schema_preserves_native_comments_without_counting(tools, monkeypatch):
    from dataswarm.knowledge.engine.access.connectors import duckdb_native

    original = duckdb_native.batch_stats
    observed = []

    def read(connection, source_id, *, include_counts=True):
        observed.append(include_counts)
        return original(connection, source_id, include_counts=include_counts)

    monkeypatch.setattr(duckdb_native, "batch_stats", read)
    result = tools["client"].schema_columns()
    assert observed == [False]
    table = next(t for t in result["tables"] if t["table"] == TABLE)
    assert next(c for c in table["columns"] if c["name"] == "region")["comment"] == "地区"


def test_file_schema_batch_prepares_once_and_never_counts_rows(tmp_path, monkeypatch):
    from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector

    for name in ("a", "b", "c"):
        (tmp_path / f"{name}.csv").write_text("region,amount\neast,10\n", encoding="utf-8")
    connector = DuckDBConnector(SourceDefinition("files", "csv", "Files", "duckdb",
        {"location": str(tmp_path), "sandbox": False}))
    original = connector._prepare
    calls, sql = [], []

    class Observed:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, statement, *args):
            sql.append(statement)
            return self.connection.execute(statement, *args)

    def prepare(connection, **kwargs):
        calls.append("prepare")
        return original(connection, **kwargs)

    monkeypatch.setattr(connector, "_prepare", prepare)
    original_read = connector._batch_stats_on
    monkeypatch.setattr(connector, "_batch_stats_on", lambda conn, **kwargs:
                        original_read(Observed(conn), **kwargs))
    data = connector.batch_stats(include_counts=False)
    assert calls == ["prepare"] and set(data) == {"a", "b", "c"}
    assert all(item["row_count"] is None for item in data.values())
    assert all("COUNT(" not in statement.upper() for statement in sql)


@pytest.mark.parametrize("warehouse", [False, True])
def test_file_schema_batch_isolates_unreadable_workbook(tmp_path, monkeypatch, warehouse):
    from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
    from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError

    for name in ("bad.xlsx", "sales.xlsx"):
        (tmp_path / name).write_bytes(b"fixture")
    connector = DuckDBConnector(SourceDefinition("files", "excel", "Files", "duckdb",
        {"location": str(tmp_path), "sandbox": False}))
    monkeypatch.setattr(connector, "_is_warehouse_source", lambda: warehouse)
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path / "runtime"))

    def excel(connection, table, location):
        if table == "bad":
            raise ConnectorError("unreadable workbook")
        connection.execute(f'CREATE TEMP VIEW "{table}" AS SELECT 10 AS amount')

    monkeypatch.setattr(connector, "_excel_view", excel)
    data = connector.batch_stats(include_counts=False)
    assert "unreadable workbook" in data["bad"]["error"]
    assert data["sales"]["columns"][0]["name"] == "amount"
    # Existing strict reads keep failing rather than silently hiding the bad file.
    with pytest.raises(ConnectorError, match="unreadable"):
        connector.batch_stats()


def test_native_schema_batch_isolates_reflection_error(tools, monkeypatch):
    from dataswarm.knowledge.engine.access.connectors import duckdb_native
    from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError

    original = duckdb_native.schema

    def reflect(connection, source_id, table, schema_name=None):
        if table == "orders":
            raise ConnectorError("object unreadable")
        return original(connection, source_id, table, schema_name)

    monkeypatch.setattr(duckdb_native, "schema", reflect)
    result = tools["client"].schema_columns()
    assert result["ok"]
    assert any("object unreadable" in entry.get("error", "") for entry in result["tables"])
    assert any(entry.get("columns") for entry in result["tables"])
