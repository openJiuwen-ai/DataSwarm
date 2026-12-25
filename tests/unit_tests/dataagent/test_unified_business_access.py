"""Real connector reads through both business entry paths; no external services."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest
import sqlglot

from dataswarm.knowledge.engine.access import db_connector
from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector
from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, SourceNotFoundError
from dataswarm.knowledge.engine.access.sql_accounting import admission_scope
from dataswarm.knowledge.engine.access.sql_dialect_ops import bounded_sql, time_bucket
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.datasource import access, store
from dataswarm.knowledge.engine.sql import service as sql_service
from dataswarm.knowledge.service.v1.domains import data_sources  # noqa: F401 —— 导入即登记接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / "orders.db"
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE "order.detail" (id INTEGER PRIMARY KEY, region TEXT, amount INTEGER)')
        conn.executemany('INSERT INTO "order.detail" VALUES (?, ?, ?)', [(1, "east", 12), (2, "west", 7), (3, "east", 3)])
        conn.execute('CREATE VIEW orders_view AS SELECT * FROM "order.detail"')
    row = {"source_id": "orders", "workspace_id": "test", "source_type": "sqlite", "db_ref": f"sqlite://{path}",
           "enabled": True, "config_version": 1, "config": {"path": str(path)}}
    context = workspace_context.WorkspaceContext("test", "test", row["db_ref"], f"sqlite://{tmp_path / 'meta.db'}")
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "resolve", lambda wid=None: context)
    monkeypatch.setattr(workspace_context, "list_workspaces", lambda: [context])
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: "test")
    monkeypatch.setattr(store, "list_sources_readonly", lambda workspace_id=None: [row])
    monkeypatch.setattr(store, "find_source", lambda *args, **kwargs: None)
    monkeypatch.setattr(db_connector, "_acquire", lambda *args, **kwargs: pytest.fail("old business pool used"))
    yield row
    sqlalchemy_connector.clear_engine_cache("orders")


def test_source_id_uses_one_pool_and_result(source):
    sql = 'SELECT SUM(amount) AS total FROM "order.detail"'
    creates = []
    original = sqlalchemy_connector.create_engine
    from unittest.mock import patch

    def create(*args, **kwargs):
        engine = original(*args, **kwargs)
        creates.append(engine)
        return engine

    with patch.object(sqlalchemy_connector, "create_engine", create):
        events = []
        with admission_scope(lambda: events.append("physical")):
            analysis = sql_service.run_sql(None, sql, source_id="orders")
            lightweight = sql_service.run_sql(source["db_ref"], sql, source_id="orders")
    assert analysis["ok"] and lightweight["ok"]
    assert analysis["rows"] == lightweight["rows"] == [[22]]
    assert analysis["source_id"] == lightweight["source_id"] == "orders"
    assert analysis["data_scope"] == lightweight["data_scope"]
    assert len(creates) == 1
    assert events == ["physical", "physical"]


def test_budget_rejection_propagates_without_executing_or_reclassifying_sql(source, monkeypatch):
    from dataswarm.knowledge.engine.analysis.budget_service import BudgetExceeded

    monkeypatch.setattr(sqlalchemy_connector.SQLAlchemyConnector, "query",
                        lambda *args, **kwargs: pytest.fail("query executed after budget rejection"))

    def denied():
        raise BudgetExceeded("sql_exhausted")

    with admission_scope(denied), pytest.raises(BudgetExceeded, match="sql_exhausted"):
        sql_service.run_sql(source["db_ref"], "SELECT 1", source_id="orders")


def test_catalog_schema_params_preflight_and_no_file_changes(source):
    path = Path(source["config"]["path"])
    before = path.read_bytes()
    catalog = access.read({"source_id": "orders", "operation": "catalog"})
    assert {item["dataset"] for item in catalog["datasets"]} == {"order.detail", "orders_view"}
    detail = access.read({"source_id": "orders", "operation": "schema", "dataset": '"main"."order.detail"'})
    assert detail["dataset"] == "order.detail" and detail["columns"][0]["pk"]
    result = access.read({"source_id": "orders", "sql": 'SELECT amount, \'?\' AS literal FROM "order.detail" WHERE region = ?',
                          "params": ["east"]})
    assert result["rows"] == [[12, "?"], [3, "?"]]
    plan = access.read({"source_id": "orders", "operation": "preflight", "sql": 'SELECT * FROM "order.detail"'})
    assert plan["status"] == "CHECKED" and plan["explain"]
    assert path.read_bytes() == before


def test_authorization_selector_and_disable_are_checked_before_io(source, monkeypatch):
    with pytest.raises(QueryValidationError):
        access.resolve_source("orders", "sqlite://unrelated.db")
    with pytest.raises(SourceNotFoundError):
        access.resolve_source("unknown")
    with pytest.raises(workspace_context.WorkspaceContextError):
        access.resolve_source("orders", workspace_id="other")
    source["enabled"] = False
    from dataswarm.knowledge.engine.access.connectors.errors import SourceDisabledError

    with pytest.raises(SourceDisabledError):
        access.read({"source_id": "orders", "operation": "query", "sql": "SELECT 1"})


def test_sql_entrypoints_reject_missing_or_unavailable_source_before_connection(source, monkeypatch):
    monkeypatch.setattr(sql_service.db_connector, "execute",
                        lambda *args, **kwargs: pytest.fail("DDL connected before authorization"))
    assert sql_service.run_sql(source["db_ref"], "SELECT 1")["ok"] is False
    assert sql_service.explain_sql(source["db_ref"], "SELECT 1")["ok"] is False

    source["enabled"] = False
    assert sql_service.run_sql(None, "SELECT 1", source_id="orders")["ok"] is False
    assert sql_service.explain_sql(None, "SELECT 1", source_id="orders")["ok"] is False


def test_datasource_database_listing_requires_active_source_before_connection(source):
    from dataswarm.knowledge.engine.datasource import service
    from dataswarm.knowledge.engine.access.connectors.errors import SourceDisabledError

    with pytest.raises(QueryValidationError, match="source_id is required"):
        service.list_databases("")
    with pytest.raises(SourceNotFoundError):
        service.list_databases("other-workspace-source")
    source["enabled"] = False
    with pytest.raises(SourceDisabledError):
        service.list_databases("orders")


def test_deleted_source_is_rejected_before_business_connection(source, monkeypatch):
    from dataswarm.knowledge.engine.datasource import service

    monkeypatch.setattr(store, "list_sources_readonly", lambda workspace_id=None: [])
    with pytest.raises(SourceNotFoundError):
        service.list_databases("orders")
    assert sql_service.run_sql(None, "SELECT 1", source_id="orders")["ok"] is False
    assert sql_service.explain_sql(None, "SELECT 1", source_id="orders")["ok"] is False


def test_inspection_source_resolution_requires_registered_identity(source, monkeypatch):
    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, SourceNotFoundError
    from dataswarm.knowledge.engine.governance import inspection_api

    monkeypatch.setattr(inspection_api, "db_allowed", lambda _path: True)
    with pytest.raises(QueryValidationError):
        inspection_api.resolve_db("", "test", "")
    with pytest.raises(SourceNotFoundError):
        inspection_api.resolve_db("", "test", "other")
    assert inspection_api.resolve_db("", "test", "orders") == source["config"]["path"]


def test_dashboard_sql_requires_active_source_before_connection(source, monkeypatch):
    from dataswarm.knowledge.engine.dashboard import db as dashboard_db
    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, SourceDisabledError

    monkeypatch.setattr(dashboard_db.db_connector, "_acquire",
                        lambda *args, **kwargs: pytest.fail("dashboard connected before authorization"))
    with pytest.raises(QueryValidationError, match="source_id is required"):
        dashboard_db.create_card("dashboard", {"sql_query": "SELECT 1"})
    assert dashboard_db._authorized_business_ref("orders") == source["db_ref"]
    source["enabled"] = False
    with pytest.raises(SourceDisabledError):
        dashboard_db.create_card("dashboard", {"source_id": "orders", "sql_query": "SELECT 1"})


def test_nl2sql_client_reaches_same_service_without_local_ref_parser(source, monkeypatch):
    scripts = Path(__file__).resolve().parents[3] / "dataswarm/skills/nl2sql/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("_db_client", scripts / "_db_client.py")
    client = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "_db_client", client)
    spec.loader.exec_module(client)
    monkeypatch.setenv("JIUWENSWARM_SOURCE_ID", "orders")
    monkeypatch.setattr(client.db_connector, "parse_db_ref", lambda *a: pytest.fail("local ref parser used"))
    calls = []

    def option(command, name):
        return command[command.index(name) + 1] if name in command else None

    def transport(*args, stdin=None):
        """替身 dwcli：每种读取是一个命令，命令行上只有数据源编号、没有连接串；数据来自授权取数层。"""
        command, source_id = list(args[:-2]), args[-1]
        assert args[-2] == "--source-id" and source_id == "orders" and "--db-ref" not in command
        calls.append(tuple(command[:2]))
        limit = option(command, "--limit")
        body = {"source_id": source_id, "limit": int(limit) if limit is not None else None}
        if command[0] == "datasource":
            body["operation"] = command[1]
            if "--table" in command:
                body["dataset"] = option(command, "--table")
        else:
            body["operation"] = "query" if command[1] == "run" else "preflight"
            body["sql"] = stdin
        return access.read(body)

    monkeypatch.setattr(client.db_connector, "_dwcli", transport)
    assert client.source_type() == "sqlite"
    assert client.quote_table('"main"."order.detail"') == '"main"."order.detail"'
    assert client.query('SELECT COUNT(*) FROM "order.detail"')["rows"] == [[3]]
    schema = client.schema_columns()
    assert len(schema["tables"]) == 2
    assert calls == [("datasource", "context"), ("datasource", "schema"), ("sql", "run"),
                     ("datasource", "schema-columns")]


def test_nl2sql_semantic_reads_require_explicit_source_before_transport(monkeypatch):
    scripts = Path(__file__).resolve().parents[3] / "dataswarm/skills/nl2sql/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("_db_client_semantic", scripts / "_db_client.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    calls = []
    bodies = []

    def transport(*args):
        calls.append(args)
        if "--json-file" in args:
            bodies.append(json.loads(Path(args[args.index("--json-file") + 1]).read_text(encoding="utf-8")))
        return {}

    monkeypatch.setattr(client.db_connector, "_dwcli", transport)

    monkeypatch.delenv("JIUWENSWARM_SOURCE_ID", raising=False)
    for invoke in (lambda: client.field_context([]),
                   lambda: client.semantic_vector_recall("orders"),
                   lambda: client.value_matches("orders")):
        with pytest.raises(ValueError, match="source_id is required"):
            invoke()
    assert not calls

    monkeypatch.setenv("JIUWENSWARM_SOURCE_ID", "orders")
    client.metric_recall("orders")
    client.field_context([])
    client.semantic_vector_recall("orders")
    client.value_matches("orders")
    assert len(calls) == 4
    assert bodies == [{"source_id": "orders", "tables": []}]
    assert all("--source-id" in args for args in (calls[0], calls[2], calls[3]))
    assert all("--db-ref" not in args for args in calls)


def test_metric_recall_without_a_source_searches_the_whole_workspace(monkeypatch):
    """召回指标只读指标定义，不读业务库，所以不要求先选定数据源。"""
    scripts = Path(__file__).resolve().parents[3] / "dataswarm/skills/nl2sql/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("_db_client_metric_recall", scripts / "_db_client.py")
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    calls = []

    def transport(*args):
        calls.append(args)
        return {"candidates": [], "channel_status": "no_hit"}

    monkeypatch.setattr(client.db_connector, "_dwcli", transport)
    monkeypatch.delenv("JIUWENSWARM_SOURCE_ID", raising=False)
    assert client.metric_recall("orders")["channel_status"] == "no_hit"
    assert calls == [("metric-v2", "recall", "--q", "orders", "--limit", "5")]


def test_http_source_read_preserves_query_contract(source, monkeypatch):
    """经 ``/v1`` 路由取数（旧 ``/datasource/read`` 的 ``operation=query``）：data 就是授权取数层的载荷。"""
    from dataswarm.knowledge.engine.metrics import store as metrics_store

    monkeypatch.setattr(metrics_store, "log_query", lambda entry: None)  # 旁路记账不写元库
    status, payload = call("POST", "/v1/workspaces/test/data-sources/orders/sql:execute",
                           {"sql": 'SELECT amount FROM "order.detail" ORDER BY id', "limit": 2})
    assert status == 200
    result = data_of(payload)
    assert result["ok"] is True and result["rows"] == [[12], [7]]
    assert result["truncated"] is True
    assert result["data_scope"]["complete"] is True


def test_sampled_preflight_skips_without_scanning_and_aggregate_keeps_partial_scope(source, monkeypatch):
    from dataswarm.knowledge.engine.access.connectors.sampled_connector import SampledStoreConnector

    source.update(source_type="redis", config={"materialize_limit": 2}, db_ref="redis://example.invalid:6379/0")
    scans = []

    class Store:
        def list_datasets(self):
            return ["orders"]

        def scan(self, dataset, filters, projection, limit):
            scans.append(dataset)
            return [{"id": n} for n in range(1, 4)][:limit]

        def close(self):
            pass

    monkeypatch.setattr(SampledStoreConnector, "_store_for", lambda self: Store())
    monkeypatch.setattr(SampledStoreConnector, "infer_schema", lambda *args, **kwargs: {
        "columns": [{"name": "id", "type": "INTEGER", "nullable": False}]})
    plan = access.read({"source_id": "orders", "operation": "preflight", "sql": 'SELECT COUNT(*) FROM "orders"'})
    assert plan["status"] == "SKIPPED" and not scans
    result = access.read({"source_id": "orders", "sql": 'SELECT COUNT(*) FROM "orders"'})
    assert result["rows"] == [[2]] and result["truncated"] is False
    assert result["materialize_truncated"] == ["orders"]
    assert result["data_scope"]["complete"] is False
    assert result["data_scope"]["limits"]["materialize_limit"] == 2


def test_ddl_exposes_structure_and_generation_dialect_but_never_queries(source):
    from dataswarm.knowledge.engine.access.connectors.errors import CapabilityUnsupportedError

    source.update(source_type="ddl", config={"dialect": "postgres", "ddl_text":
        'CREATE TABLE "sales"."Order.Detail" (id BIGINT PRIMARY KEY)'}, db_ref="ddl://0123456789abcdef")
    context = access.read({"source_id": "orders", "operation": "context"})
    assert context["sql_dialect"] is None and context["target_sql_dialect"] == "postgres"
    assert context["capabilities"] == {"catalog": True, "schema": True, "query": False, "sql_generation": True}
    schema = access.read({"source_id": "orders", "operation": "schema", "dataset": '"sales"."Order.Detail"'})
    assert schema["columns"][0]["pk"] and schema["dataset"] == "Order.Detail"
    for operation in ("query", "preflight"):
        with pytest.raises(CapabilityUnsupportedError):
            access.read({"source_id": "orders", "operation": operation, "sql": "SELECT 1"})
    validated = access.read({"source_id": "orders", "operation": "validate", "sql": 'SELECT id FROM "sales"."Order.Detail"'})
    assert validated["status"] == "STATIC_ONLY" and validated["executed"] is False


def test_source_config_generation_selects_new_pool(source, tmp_path):
    first = access.read({"source_id": "orders", "sql": 'SELECT COUNT(*) FROM "order.detail"'})
    original = list(sqlalchemy_connector._ENGINE_CACHE.values())
    path = tmp_path / "replacement.db"
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE "order.detail" (id INTEGER)')
    source.update(config={"path": str(path)}, config_version=2, db_ref=f"sqlite://{path}")
    second = access.read({"source_id": "orders", "sql": 'SELECT COUNT(*) FROM "order.detail"'})
    assert first["rows"] == [[3]] and second["rows"] == [[0]]
    assert second["config_version"] == 2
    assert any(engine not in original for engine in sqlalchemy_connector._ENGINE_CACHE.values())


def test_current_binding_without_registration_is_rejected(source, monkeypatch):
    monkeypatch.setattr(store, "list_sources_readonly", lambda **kwargs: [])
    monkeypatch.setattr(store, "find_config_by_ref", lambda *args, **kwargs: None)
    with pytest.raises(QueryValidationError, match="source_id is required"):
        access.read({"db_ref": source["db_ref"], "sql": 'SELECT COUNT(*) FROM "order.detail"'})
    with pytest.raises(SourceNotFoundError):
        access.read({"source_id": "orders", "sql": 'SELECT COUNT(*) FROM "order.detail"'})


def test_sqlite_backend_is_readonly_even_for_hidden_write_attempt(source):
    connector = access.resolve_source("orders").manager().get("orders")
    from sqlalchemy.exc import OperationalError

    with connector._engine().connect() as connection, pytest.raises(OperationalError, match="readonly"):
        connection.exec_driver_sql('DELETE FROM "order.detail"')


def test_schema_selector_cannot_override_qualified_identifier(source):
    with pytest.raises(QueryValidationError):
        access.read({"source_id": "orders", "operation": "schema", "dataset": '"main"."order.detail"',
                     "schema": "other"})


def test_remote_source_cannot_use_business_binding(source, monkeypatch):
    context = workspace_context.current_workspace()
    remote = workspace_context.WorkspaceContext("owner", "owner", source["db_ref"], "sqlite://owner-meta.db")
    monkeypatch.delenv("JIUWENSWARM_DATASOURCE_DB", raising=False)
    monkeypatch.setattr(workspace_context, "list_workspaces", lambda: [context, remote])
    monkeypatch.setattr(store, "list_sources_readonly", lambda workspace_id=None: [source] if workspace_id == "owner" else [])
    with pytest.raises(SourceNotFoundError):
        access.resolve_source("orders")


def test_worksheet_is_part_of_source_selector_identity(source):
    from dataswarm.knowledge.engine.access.db_connector import build_file_source_ref

    first = build_file_source_ref("excel", "D:/fixture.xlsx", sheet="sheet1")
    second = build_file_source_ref("excel", "D:/fixture.xlsx", sheet="sheet2")
    source.update(source_type="excel", db_ref=first, config={"location": "D:/fixture.xlsx", "sheet": "sheet1"})
    with pytest.raises(QueryValidationError):
        access.resolve_source("orders", second)


def test_derived_evidence_retains_unknown_input_scope(source, tmp_path, monkeypatch):
    from dataswarm.knowledge.engine.analysis import fetch_service

    monkeypatch.setattr(fetch_service, "_artifact_dir", lambda *_args: tmp_path)
    for complete, marker in [(False, "input_scope_incomplete"), (None, "input_scope_unknown")]:
        record = fetch_service.result_record({"analysis_id": "test", "attempt_id": str(complete)}, "task", "SELECT 1", {
            "rows": [[2]], "columns": ["total"], "row_count": 1,
            "data_scope": {"complete": complete, "population": "bounded_materialization"}}, "usable")
        assert record["quality"] == "qualified" and marker in record["limitations"]
        assert record["data_scope"]["complete"] is complete


@pytest.mark.parametrize("dialect", ["mysql", "doris", "postgres", "tsql", "sqlite", "duckdb"])
def test_generated_limit_parses_in_target_dialect(dialect):
    sql = bounded_sql("SELECT id FROM orders ORDER BY id", 5, dialect)
    assert sqlglot.parse_one(sql, read=dialect)
    if dialect == "tsql":
        assert "TOP 5" in sql and "LIMIT" not in sql


@pytest.mark.parametrize("family,dialect", [("to_char", "postgres"), ("FORMAT", "tsql"),
                                            ("strftime", "duckdb"), ("DATE_FORMAT", "mysql")])
@pytest.mark.parametrize("grain", ["day", "week", "month", "year"])
def test_published_metric_time_bucket_covers_execution_families(family, dialect, grain):
    from dataswarm.knowledge.engine.metrics.compiler import _grain_expr

    expression = _grain_expr(grain, "created_at", family)
    assert expression == time_bucket(grain, "created_at", family)
    assert sqlglot.parse_one("SELECT " + expression, read=dialect)
