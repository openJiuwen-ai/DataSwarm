# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的数据源、SQL 和库表浏览接口。

读路径不替身授权取数层：登记一个真实的 SQLite 文件源，走完整条链路（路由 → 登记检查 → 取数层 → 连接器）。
管理类接口（类型目录、登记、编辑、删除、连通性测试、结构推断）替身业务层，只核对接口层把参数、结果和错误
翻译对了没有。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from functools import partial
from typing import Any

import pytest
from sqlalchemy import exc as sa_exc

from dataswarm.knowledge.engine.access.business_data.base import TableNotFoundError
from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector
from dataswarm.knowledge.engine.access.db_connector import MAX_QUERY_ROWS
from dataswarm.knowledge.engine.access.sql_accounting import SQLAdmissionError, admission_scope
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.datasource import access, registry, store
from dataswarm.knowledge.service.v1 import openapi, router
from dataswarm.knowledge.service.v1.domains import data_sources
from dataswarm.knowledge.service.v1.request import Principal
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call_on, data_of

WS = "/v1/workspaces/test"
SOURCES = f"{WS}/data-sources"
SRC = f"{SOURCES}/orders"
TABLES = f"{SRC}/catalog/tables"
#: 地址模板，用来核对旧地址映射
TEMPLATE = "/v1/workspaces/{workspace_id}/data-sources"
TEMPLATE_ONE = f"{TEMPLATE}/{{source_id}}"
TEMPLATE_TABLES = f"{TEMPLATE_ONE}/catalog/tables"
# 只测本域：不经 registry.load()，其他业务域的导入进度不影响这里
call = partial(call_on, router.ROUTER)
#: 授权取数层每个结果都带的字段（连接能力与方言）
ENVIRONMENT = {
    "ok", "source_id", "source_type", "engine", "sql_dialect", "target_sql_dialect", "config_version",
    "credential_ref", "credential_version", "database",
    "capabilities", "identifier_quote", "identifier_quote_close",
}


# ---------------------------------------------------------------------------
# 夹具与助手
# ---------------------------------------------------------------------------


@pytest.fixture
def workspace(monkeypatch, tmp_path) -> list[workspace_context.WorkspaceContext]:
    """把工作空间上下文固定为 ``test``，元数据库放在测试进程自己的临时目录里。

    返回只有一个元素的列表：用例可以换掉其中的上下文（``workspace[0] = …``），各处读取的都是列表的当前值。
    """
    holder = [workspace_context.WorkspaceContext("test", "test", "", f"sqlite://{tmp_path / 'meta.db'}")]
    # 元数据库在真实部署里总是先建好的；sqlite 的只读连接打不开一个不存在的文件
    sqlite3.connect(tmp_path / "meta.db").close()
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: holder[0])
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: holder[0])
    monkeypatch.setattr(workspace_context, "list_workspaces", lambda: list(holder))
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: "test")
    return holder


@pytest.fixture
def rows(monkeypatch, workspace, tmp_path) -> Iterator[list[dict]]:
    """登记数据源 ``orders``：一个真实的 sqlite 文件，表 ``t``、``ods_lines``、``订单:2026``。

    返回登记行的列表，用例可以增删改它；每次读取登记都按列表的当前内容回答。
    """
    path = tmp_path / "orders.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a INTEGER, b TEXT)")
        conn.executemany("INSERT INTO t VALUES (?, ?)", [(1, "x"), (2, "y")])
        conn.execute("CREATE TABLE ods_lines (id INTEGER, amount INTEGER)")
        conn.executemany("INSERT INTO ods_lines VALUES (?, ?)", [(1, 12), (2, 7)])
        conn.execute('CREATE TABLE "订单:2026" (a INTEGER)')
        conn.execute('INSERT INTO "订单:2026" VALUES (9)')
    registered = [{
        "source_id": "orders", "workspace_id": "test", "source_type": "sqlite", "db_ref": f"sqlite://{path}",
        "enabled": True, "config_version": 1, "config": {"path": str(path)},
    }]
    old = workspace[0]
    workspace[0] = workspace_context.WorkspaceContext(old.workspace_id, old.name, registered[0]["db_ref"],
                                                      old.metadata_db_ref)
    monkeypatch.setattr(store, "list_sources_readonly", lambda workspace_id=None: [dict(row) for row in registered])
    monkeypatch.setattr(store, "find_local_source", lambda source_id, workspace_id=None: next(
        (dict(row) for row in registered
         if row["source_id"] == source_id and row["workspace_id"] == (workspace_id or "test")), None))
    yield registered
    sqlalchemy_connector.clear_engine_cache("orders")


@pytest.fixture
def query_log(monkeypatch) -> list[dict]:
    """收下旁路取数的记账，不写元库。"""
    from dataswarm.knowledge.engine.metrics import store as metrics_store

    logged: list[dict] = []
    monkeypatch.setattr(metrics_store, "log_query", logged.append)
    return logged


class _Spy:
    """替身业务层：记录每次调用，返回预设的结果；预设的是异常时抛出它。"""

    def __init__(self, **results: Any) -> None:
        self.results, self.calls = results, []

    def __getattr__(self, name: str) -> Any:
        def run(*args: Any, **kwargs: Any) -> dict:
            self.calls.append((name, args, kwargs))
            result = self.results[name]
            if isinstance(result, Exception):
                raise result
            return dict(result)

        return run


def _spy(monkeypatch, name: str = "svc", **results: Any) -> _Spy:
    """Replace business module ``name`` of the domain with a spy that answers from ``results``."""
    spy = _Spy(**results)
    monkeypatch.setattr(data_sources, name, spy)
    return spy


def _without_timing(payload: dict) -> dict:
    """去掉两次调用之间必然不同的字段。"""
    return {key: item for key, item in payload.items() if key != "elapsed_ms"}


def _db_error(text: str) -> sa_exc.OperationalError:
    """数据库驱动报错经 SQLAlchemy 包装后的形态。"""
    return sa_exc.OperationalError("SELECT 1", {}, Exception(text))


def _queries_fail_with(monkeypatch, error: Exception) -> None:
    def query(_connector, sql: str, params=None, limit: int = 100) -> dict:
        raise error

    monkeypatch.setattr(sqlalchemy_connector.SQLAlchemyConnector, "query", query)


def _operation(operation_id: str):
    return next(op for op in router.ROUTER.operations() if op.operation_id == operation_id)


def _request_schema(document: dict, operation_id: str) -> dict:
    operation = _operation(operation_id)
    reference = document["paths"][operation.path][operation.method.lower()]
    name = reference["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
    return document["components"]["schemas"][name]


# ---------------------------------------------------------------------------
# 登记：旧地址、请求体、能力
# ---------------------------------------------------------------------------

_MAPPED = [
    ("GET", "/api/dataagent/datasource/types", "GET", "/v1/data-source-types"),
    ("GET", "/api/dataagent/datasource/list", "GET", TEMPLATE),
    ("POST", "/api/dataagent/datasource/create", "POST", TEMPLATE),
    ("POST", "/api/dataagent/datasource/update", "PATCH", TEMPLATE_ONE),
    ("POST", "/api/dataagent/datasource/delete", "DELETE", TEMPLATE_ONE),
    ("POST", "/api/dataagent/datasource/test", "POST", f"{TEMPLATE}:test-connection"),
    ("POST", "/api/dataagent/datasource/infer", "POST", f"{TEMPLATE}:infer-schema"),
    ("GET", "/api/dataagent/datasource/probe", "GET", f"{TEMPLATE_ONE}:probe"),
    ("POST", "/api/dataagent/datasource/read", "GET", TEMPLATE_ONE),
    ("GET", "/api/dataagent/datasource/catalog", "GET", f"{TEMPLATE_ONE}/catalog"),
    ("GET", "/api/dataagent/databases", "GET", f"{TEMPLATE_ONE}/catalog/schemas"),
    ("GET", "/api/dataagent/databases/{db}/tables", "GET", TEMPLATE_TABLES),
    ("GET", "/api/dataagent/databases/{db}/tables/{table}", "GET", f"{TEMPLATE_TABLES}/{{table}}"),
    ("GET", "/api/dataagent/datasource/schema", "GET", f"{TEMPLATE_TABLES}/{{table}}/columns"),
    ("GET", "/api/dataagent/datasource/preview", "GET", f"{TEMPLATE_TABLES}/{{table}}/preview"),
    ("GET", "/api/dataagent/databases/{db}/tables/{table}/preview", "GET",
     f"{TEMPLATE_TABLES}/{{table}}/page"),
    ("POST", "/api/dataagent/databases/schema-snapshot", "POST", f"{TEMPLATE_TABLES}:schema-snapshot"),
    ("GET", "/api/dataagent/databases/search", "GET", f"{TEMPLATE_TABLES}:search"),
    ("GET", "/api/dataagent/databases/schema-gap", "GET", f"{TEMPLATE_ONE}/catalog:schema-gap"),
    ("POST", "/api/dataagent/sql/run", "POST", f"{TEMPLATE_ONE}/sql:execute"),
    ("POST", "/api/dataagent/datasource/query", "POST", f"{TEMPLATE_ONE}/sql:execute"),
    ("POST", "/api/dataagent/sql/explain", "POST", f"{TEMPLATE_ONE}/sql:preview"),
]


@pytest.mark.parametrize(("legacy_method", "legacy_path", "method", "path"), _MAPPED)
def test_every_mapped_legacy_route_leads_to_its_v1_operation(legacy_method, legacy_path, method, path):
    targets = [(row["method"], row["path"]) for row in openapi.legacy_mapping(router.ROUTER)
               if (row["legacy_method"], row["legacy_path"]) == (legacy_method, legacy_path)]
    assert targets and (method, path) in targets


def test_retired_routes_are_not_carried_over():
    mapped = {row["legacy_path"] for row in openapi.legacy_mapping(router.ROUTER)}
    assert not mapped & {"/api/dataagent/datasource/bind", "/api/dataagent/datasource/databases",
                         "/api/dataagent/workspaces/sources"}


def test_every_operation_says_which_old_routes_it_replaces():
    """``legacy`` 写成字符串时路由不报错，但映射表会把它拆成单个字符；所以每个接口都必须写元组。"""
    operations = [op for op in router.ROUTER.operations() if op.handler.__module__ == data_sources.__name__]
    declared = set()
    for operation in operations:
        assert isinstance(operation.legacy, tuple) and operation.legacy, operation.operation_id
        for legacy in operation.legacy:
            assert legacy.partition(" ")[0] in {"GET", "POST", "PATCH", "PUT", "DELETE"}, operation.operation_id
        declared.update(operation.legacy)
    # 本域声明的旧地址恰好是映射表里「数据源 / SQL / 库表浏览」一节，不多不少
    assert declared == {f"{method} {path}" for method, path, _new_method, _new_path in _MAPPED}


def test_write_bodies_take_the_fields_of_the_registered_types_and_nothing_else():
    document = openapi.build_document(router.ROUTER)
    declared = {field["key"] for kind in registry.list_source_types() for field in kind["fields"]}
    for operation_id in ("createDataSource", "updateDataSource", "testDataSourceConnection"):
        schema = _request_schema(document, operation_id)
        assert schema["additionalProperties"] is False and declared <= set(schema["properties"])
        assert not set(schema["properties"]) & {"db_ref", "workspace_id", "operation_id", "force"}
    create = _request_schema(document, "createDataSource")
    assert create["required"] == ["source_id", "type"]
    assert {"description", "auto_enrich", "auto_publish", "derive_entities"} <= set(create["properties"])
    assert "source_id" not in _request_schema(document, "updateDataSource")["properties"]


def test_capabilities_separate_reading_configuring_and_metadata_queries(rows):
    reader = Principal("reader", capabilities=frozenset({"source:read"}))
    status, _payload = call("GET", f"{SRC}/catalog", principal=reader)
    assert status == 200
    for method, path, body in [("POST", SOURCES, {"source_id": "s", "type": "csv", "path": "/x.csv"}),
                               ("POST", f"{WS}/metadata-sql:execute", {"sql": "SELECT 1"})]:
        status, payload = call(method, path, body, {"Idempotency-Key": "cap-1"}, principal=reader)
        assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    configurator = Principal("configurator", capabilities=frozenset({"source:configure"}))
    status, payload = call("GET", f"{SRC}/catalog", principal=configurator)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"


# ---------------------------------------------------------------------------
# 读路径：data 就是授权取数层的返回值
# ---------------------------------------------------------------------------

_SELECT = "SELECT a FROM t"

_READS = [
    ("context", "GET", SRC, None, {}),
    ("catalog", "GET", f"{SRC}/catalog", None, {}),
    ("schema", "GET", f"{TABLES}/t/columns", None, {"dataset": "t", "schema": None}),
    ("schema-columns", "GET", f"{SRC}/catalog/columns", None, {}),
    ("values", "GET", f"{TABLES}/t/values?columns=b", None, {"dataset": "t", "columns": ["b"], "limit": 1000}),
    ("count", "GET", f"{TABLES}/t/count", None, {"dataset": "t"}),
    ("preview", "GET", f"{TABLES}/t/preview?limit=1", None, {"dataset": "t", "limit": 1}),
    ("validate", "POST", f"{SRC}/sql:preview", {"sql": _SELECT, "mode": "static"}, {"sql": _SELECT}),
    ("preflight", "POST", f"{SRC}/sql:preview", {"sql": _SELECT}, {"sql": _SELECT}),
]


@pytest.mark.parametrize(("operation", "method", "path", "body", "read"), _READS, ids=[case[0] for case in _READS])
def test_read_data_is_the_authorized_read_result_unchanged(rows, operation, method, path, body, read):
    """技能脚本按字段消费取数层的载荷：不改名、不删除，ok 也留着。"""
    status, payload = call(method, path, body)
    assert status == 200
    expected = access.read({"source_id": "orders", "workspace_id": "test", "operation": operation, **read})
    assert expected["ok"] is True
    assert _without_timing(data_of(payload)) == _without_timing({**expected, "workspace_id": "test"})


@pytest.mark.parametrize(("body", "expected_rows", "truncated"), [
    ({"sql": _SELECT}, [[1], [2]], False),
    ({"sql": _SELECT, "limit": 1}, [[1]], True),
    ({"sql": "SELECT a FROM t WHERE b = :b", "params": {"b": "y"}}, [[2]], False),
], ids=["default-limit", "limit", "params"])
def test_sql_execute_data_keeps_every_field_of_the_authorized_read_result(rows, body, expected_rows, truncated):
    status, payload = call("POST", f"{SRC}/sql:execute", body)
    assert status == 200
    result = data_of(payload)
    assert result["rows"] == expected_rows and result["row_count"] == len(expected_rows)
    assert result["truncated"] is truncated and result["columns"] == ["a"]
    assert ENVIRONMENT | {"columns", "rows", "row_count", "truncated", "elapsed_ms", "data_scope"} <= set(result)
    assert result["data_scope"] == {"population": "source", "complete": True, "reasons": [], "limits": {}}
    assert result["ok"] is True and result["workspace_id"] == "test" and result["source_id"] == "orders"


def test_context_and_catalog_do_not_expose_the_connection_configuration(rows):
    path = rows[0]["config"]["path"]
    status, payload = call("GET", SRC)
    assert status == 200 and set(data_of(payload)) == ENVIRONMENT | {"workspace_id"}
    _status, payload = call("GET", f"{SRC}/catalog")
    assert path not in json.dumps(payload, ensure_ascii=False) and "config" not in data_of(payload)


def test_every_field_the_skill_scripts_read_by_name_is_still_there(rows, query_log):
    """技能脚本按名字读取的字段，在对应的接口里都还在。"""
    def keys(path):
        return set(data_of(call("GET", path)[1]))

    catalog = data_of(call("GET", f"{SRC}/catalog")[1])
    nested = set(catalog["datasets"][0]) | set(catalog["schemas"][0])
    everywhere = keys(SRC) | keys(f"{SRC}/catalog") | keys(f"{TABLES}/t/columns") | keys(f"{SRC}/catalog/columns")
    assert {"ok", "source_id", "source_type", "engine", "sql_dialect", "target_sql_dialect", "database",
            "identifier_quote", "identifier_quote_close", "datasets", "schemas", "tables", "sql_identifier",
            "columns"} <= everywhere | nested
    query = set(data_of(call("POST", f"{SRC}/sql:execute", {"sql": _SELECT})[1]))
    assert {"ok", "data_scope", "columns", "rows", "row_count", "truncated", "elapsed_ms"} <= query
    assert "status" in data_of(call("POST", f"{SRC}/sql:preview", {"sql": _SELECT})[1])


# ---------------------------------------------------------------------------
# SQL：记账、错误、请求体
# ---------------------------------------------------------------------------


def test_sql_execute_accounts_the_query_once_per_call(rows, query_log):
    _status, payload = call("POST", f"{SRC}/sql:execute", {"sql": _SELECT})
    assert data_of(payload)["rows"] == [[1], [2]] and len(query_log) == 1
    entry = query_log[0]
    assert entry["path"] == "sql_run" and entry["workspace_id"] == "test" and entry["authoritative"] is False
    assert entry["generated_sql"] == _SELECT and entry["executed"] == 1 and entry["row_count"] == 2


def test_a_failing_accounting_does_not_fail_the_query(rows, monkeypatch):
    from dataswarm.knowledge.engine.metrics import store as metrics_store

    def broken(entry: dict) -> None:
        raise RuntimeError("no such table: dw_metric_query_log")

    monkeypatch.setattr(metrics_store, "log_query", broken)
    status, payload = call("POST", f"{SRC}/sql:execute", {"sql": _SELECT})
    assert status == 200 and data_of(payload)["rows"] == [[1], [2]]


def test_write_sql_is_rejected_before_it_runs_and_still_accounted(rows, query_log):
    status, payload = call("POST", f"{SRC}/sql:execute", {"sql": "DELETE FROM t"})
    assert status == 422 and payload["error"]["code"] == "QUERY_VALIDATION_FAILED"
    assert query_log[0]["executed"] == 0 and "only read-only SQL" in query_log[0]["degraded_reason"]
    _status, payload = call("POST", f"{SRC}/sql:execute", {"sql": "SELECT COUNT(*) AS n FROM t"})
    assert data_of(payload)["rows"] == [[2]]


def test_a_mistake_in_the_sql_is_not_blamed_on_the_source(rows):
    """SQL 被数据库拒绝是 422，原文留给调用方改 SQL。

    取数层脱敏时把报错里的网址换成「[connection]」，每条 SQLAlchemy 报错都带这个占位符，不能据此判成 503。
    """
    status, payload = call("POST", f"{SRC}/sql:execute", {"sql": "SELECT nope FROM t"})
    assert status == 422 and payload["error"]["code"] == "QUERY_FAILED" and payload["error"]["retryable"] is False
    assert "no such column: nope" in payload["error"]["message"]
    assert "[SQL: SELECT nope FROM t]" in payload["error"]["message"]


@pytest.mark.parametrize("text", [
    "(2003, \"Can't connect to MySQL server on '10.0.0.1:9030' (timed out)\")",
    "(2003, \"Can't connect to MySQL server on '10.0.0.1:9030' ([Errno 111] Connection refused)\")",
    "(2013, 'Lost connection to MySQL server during query')",
    '(1040, "Too many connections")',
    'connection to server at "10.0.0.2" (10.0.0.2), port 5432 failed: timeout expired',
    "server closed the connection unexpectedly",
    "FATAL:  the database system is starting up",
    "('08001', '[08001] [Microsoft][ODBC Driver 18 for SQL Server]Login timeout expired')",
    "('08S01', '[08S01] [Microsoft][ODBC Driver 18 for SQL Server]Communication link failure')",
], ids=["mysql-timeout", "mysql-refused", "mysql-lost", "mysql-too-many", "pg-timeout", "pg-closed", "pg-starting",
        "mssql-login-timeout", "mssql-link"])
def test_an_unreachable_source_is_retryable(rows, monkeypatch, text):
    _queries_fail_with(monkeypatch, _db_error(text))
    status, payload = call("POST", f"{SRC}/sql:execute", {"sql": _SELECT})
    assert status == 503 and payload["error"]["code"] == "SOURCE_UNAVAILABLE" and payload["error"]["retryable"] is True
    assert text in payload["error"]["message"] and "https://" not in payload["error"]["message"]


@pytest.mark.parametrize("text", [
    "(1045, \"Access denied for user 'analyst'@'10.0.0.1' (using password: YES)\")",
    "(1049, \"Unknown database 'sales'\")",
    "(1146, \"Table 'sales.orders' doesn't exist\")",
    '(1064, "You have an error in your SQL syntax; check the manual")',
], ids=["credentials", "database", "table", "syntax"])
def test_rejected_sql_and_bad_credentials_are_query_failures(rows, monkeypatch, text):
    _queries_fail_with(monkeypatch, _db_error(text))
    status, payload = call("POST", f"{SRC}/sql:execute", {"sql": _SELECT})
    assert status == 422 and payload["error"]["code"] == "QUERY_FAILED" and payload["error"]["retryable"] is False
    # 「password: …」这样的片段在出口处会被框架再脱敏一次，所以只核对稳定的前半句
    assert text.split("(using")[0] in payload["error"]["message"]


@pytest.mark.parametrize("limit", [0, -5])
def test_a_limit_that_is_not_positive_means_the_server_maximum(rows, limit):
    status, payload = call("POST", f"{SRC}/sql:execute", {"sql": _SELECT, "limit": limit})
    assert status == 200 and data_of(payload)["rows"] == [[1], [2]]


@pytest.mark.parametrize(("body", "name", "reason"), [
    ({"sql": "SELECT 1", "db_ref": "sqlite:///x.db"}, "body.db_ref", "unknown_field"),
    ({"sql": "SELECT 1", "workspace_id": "other"}, "body.workspace_id", "unknown_field"),
    ({"sql": "SELECT 1", "limit": "10"}, "body.limit", "type"),
    ({"sql": "SELECT 1", "limit": MAX_QUERY_ROWS + 1}, "body.limit", "range"),
    ({"limit": 10}, "body.sql", "missing"),
    ({}, "body.sql", "missing"),
], ids=["db_ref", "workspace_id", "limit-type", "limit-range", "no-sql", "empty"])
def test_sql_body_rejects_what_it_does_not_declare(rows, body, name, reason):
    status, payload = call("POST", f"{SRC}/sql:execute", body)
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert (payload["error"]["details"]["fields"][0]["name"], payload["error"]["details"]["fields"][0]["reason"]) == (
        name, reason)


def test_sql_preview_explains_or_checks_statically(rows, query_log):
    status, payload = call("POST", f"{SRC}/sql:preview", {"sql": _SELECT})
    assert status == 200 and data_of(payload)["status"] == "CHECKED" and data_of(payload)["explain"]
    status, payload = call("POST", f"{SRC}/sql:preview", {"sql": _SELECT, "mode": "static"})
    static = data_of(payload)
    assert static["status"] == "STATIC_ONLY" and static["executed"] is False
    assert query_log == []  # 预检不是取数，不记旁路账
    status, payload = call("POST", f"{SRC}/sql:preview", {"sql": "DELETE FROM t", "mode": "static"})
    assert status == 422 and payload["error"]["code"] == "QUERY_VALIDATION_FAILED"
    status, payload = call("POST", f"{SRC}/sql:preview", {"sql": "SELECT 1", "mode": "run"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"


def test_a_refused_sql_budget_is_rate_limited_on_every_endpoint_that_runs_sql(rows):
    """请求级的取数额度拒绝执行：每个执行 SQL 的接口回答同一个可重试的错误，而不是 500。"""
    def refuse():
        raise SQLAdmissionError("query budget exhausted")

    with admission_scope(refuse):
        for method, path, body in [("POST", f"{SRC}/sql:execute", {"sql": _SELECT}),
                                   ("GET", f"{TABLES}/t/preview", None),
                                   ("GET", f"{TABLES}/t/values?columns=b", None),
                                   ("GET", f"{TABLES}/t/count", None)]:
            status, payload = call(method, path, body)
            assert status == 429 and payload["error"] == {
                "code": "RATE_LIMITED", "message": "取数被额度策略拒绝：query budget exhausted", "retryable": True,
            }, path


@pytest.mark.parametrize(("upstream", "status", "code"), [
    ("source_not_found", 404, "SOURCE_NOT_FOUND"),
    ("source_disabled", 403, "SOURCE_DISABLED"),
    ("query_validation_failed", 422, "QUERY_VALIDATION_FAILED"),
    ("capability_unsupported", 422, "CAPABILITY_UNSUPPORTED"),
    ("file_access_denied", 400, "FILE_ACCESS_DENIED"),
    ("connector_dependency_missing", 500, "CONNECTOR_DEPENDENCY_MISSING"),
    ("query_failed", 422, "QUERY_FAILED"),
])
def test_sql_failure_codes_are_translated(rows, monkeypatch, upstream, status, code):
    _spy(monkeypatch, "sql_svc", run_sql={"ok": False, "error": "boom", "error_code": upstream})
    got_status, payload = call("POST", f"{SRC}/sql:execute", {"sql": "SELECT 1"})
    assert got_status == status and payload["error"]["code"] == code and payload["error"]["message"] == "boom"
    assert "details" not in payload["error"]


def test_sql_execute_passes_the_declared_arguments_to_the_business_layer(rows, monkeypatch):
    spy = _spy(monkeypatch, "sql_svc", run_sql={"ok": True, "rows": []})
    call("POST", f"{SRC}/sql:execute", {"sql": _SELECT, "limit": 5})
    assert spy.calls == [("run_sql", ("", _SELECT, 5), {"workspace_id": "test", "role": "business",
                                                        "source_id": "orders"})]
    spy = _spy(monkeypatch, query_source={"ok": True, "rows": []})
    call("POST", f"{SRC}/sql:execute", {"sql": _SELECT, "params": {"b": "y"}})
    assert spy.calls == [("query_source", ("orders", _SELECT, {"b": "y"}, 100), {})]


def test_metadata_sql_reads_the_workspace_metadata_database(rows, query_log):
    status, payload = call("POST", f"{WS}/metadata-sql:execute", {"sql": "SELECT 1 AS n"})
    assert status == 200
    result = data_of(payload)
    assert result["rows"] == [[1]] and result["columns"] == ["n"] and result["ok"] is True
    assert result["truncated"] is False and result["row_count"] == 1 and result["workspace_id"] == "test"
    assert query_log[0]["executed"] == 1 and query_log[0]["generated_sql"] == "SELECT 1 AS n"


def test_metadata_sql_failure_keeps_the_text_without_echoing_the_connection(workspace, monkeypatch):
    spy = _spy(monkeypatch, "sql_svc", run_sql={"ok": False, "error": "no such table: t", "db_ref": "sqlite:///m"})
    status, payload = call("POST", f"{WS}/metadata-sql:execute", {"sql": "SELECT * FROM t"})
    assert status == 422 and payload["error"]["code"] == "QUERY_FAILED" and payload["error"]["message"] == (
        "no such table: t")
    assert "db_ref" not in payload["error"].get("details", {})
    assert spy.calls == [("run_sql", ("", "SELECT * FROM t", 100), {"workspace_id": "test", "role": "metadata"})]


def test_metadata_sql_preview_checks_the_statement(workspace, monkeypatch):
    _spy(monkeypatch, "sql_svc", explain_sql={"ok": True, "explain": [], "status": "SKIPPED", "dialect": "sqlite",
                                              "db_ref": "sqlite:///m"})
    status, payload = call("POST", f"{WS}/metadata-sql:preview", {"sql": "SELECT 1"})
    assert status == 200 and data_of(payload)["status"] == "SKIPPED"


@pytest.mark.parametrize(("message", "status", "code"), [
    ("(2013, 'Lost connection to MySQL server during query')", 503, "METADATA_UNAVAILABLE"),
    ("no such table: dw_workspaces", 422, "QUERY_FAILED"),
], ids=["unreachable", "rejected"])
def test_metadata_sql_reports_the_metadata_database_not_the_source(workspace, monkeypatch, message, status, code):
    _spy(monkeypatch, "sql_svc", run_sql={"ok": False, "error": message, "db_ref": "sqlite:///m"})
    got_status, payload = call("POST", f"{WS}/metadata-sql:execute", {"sql": "SELECT 1"})
    assert got_status == status and payload["error"]["code"] == code and payload["error"]["retryable"] is (status == 503)


# ---------------------------------------------------------------------------
# 数据源：登记检查
# ---------------------------------------------------------------------------

_SOURCE_ROUTES = [
    ("GET", "", None), ("GET", ":probe", None), ("GET", "/catalog", None), ("GET", "/catalog/schemas", None),
    ("GET", "/catalog/tables", None), ("GET", "/catalog/tables/t", None), ("GET", "/catalog/tables/t/page", None),
    ("GET", "/catalog/tables/t/preview", None), ("GET", "/catalog/tables/t/columns", None),
    ("GET", "/catalog/columns", None), ("GET", "/catalog/tables/t/values?columns=b", None),
    ("GET", "/catalog/tables/t/count", None), ("POST", "/catalog/tables:schema-snapshot", {}),
    ("GET", "/catalog/tables:search?q=t", None), ("GET", "/catalog:schema-gap", None),
    ("POST", "/sql:execute", {"sql": "SELECT 1"}), ("POST", "/sql:preview", {"sql": "SELECT 1"}),
]


@pytest.mark.parametrize(("method", "suffix", "body"), _SOURCE_ROUTES,
                         ids=[f"{method} {suffix}" for method, suffix, _body in _SOURCE_ROUTES])
def test_an_unregistered_source_is_not_found_on_every_source_route(rows, method, suffix, body):
    status, payload = call(method, f"{SOURCES}/ghost{suffix}", body)
    assert status == 404 and payload["error"]["code"] == "SOURCE_NOT_FOUND"


def test_a_source_of_another_workspace_is_not_visible(rows):
    rows.append({**rows[0], "source_id": "theirs", "workspace_id": "other"})
    status, payload = call("GET", f"{SOURCES}/theirs")
    assert status == 404 and payload["error"]["code"] == "SOURCE_NOT_FOUND"
    assert "belongs to another workspace" in payload["error"]["message"]


def test_a_disabled_source_is_forbidden(rows):
    rows[0]["enabled"] = False
    status, payload = call("GET", f"{SRC}/catalog")
    assert status == 403 and payload["error"]["code"] == "SOURCE_DISABLED"


# ---------------------------------------------------------------------------
# 库表浏览
# ---------------------------------------------------------------------------


def test_catalog_lists_every_table_with_its_sql_identifier(rows):
    _status, payload = call("GET", f"{SRC}/catalog")
    catalog = data_of(payload)
    assert [item["sql_identifier"] for item in catalog["datasets"]] == [
        '"main"."ods_lines"', '"main"."t"', '"main"."订单:2026"',
    ]
    assert ENVIRONMENT | {"datasets", "schemas", "complete", "has_more"} <= set(catalog)


def test_schemas_and_tables_are_paged_with_a_cursor(rows):
    status, payload = call("GET", f"{SRC}/catalog/schemas")
    schemas = data_of(payload)
    assert status == 200 and schemas["total"] == 1 and schemas["next_page_token"] == ""
    assert schemas["items"][0]["name"] == "orders" and schemas["items"][0]["table_count"] == 3
    assert schemas["items"][0]["path"] == rows[0]["config"]["path"]

    status, payload = call("GET", f"{TABLES}?page_size=2")
    first = data_of(payload)
    assert [item["name"] for item in first["items"]] == ["ods_lines", "t"] and first["total"] == 3
    assert first["next_page_token"]
    status, payload = call("GET", f"{TABLES}?page_size=2&page_token={first['next_page_token']}")
    last = data_of(payload)
    assert [item["name"] for item in last["items"]] == ["订单:2026"] and last["next_page_token"] == ""


def test_table_detail_and_paged_data_keep_their_payloads_and_decode_table_names(rows):
    status, payload = call("GET", f"{TABLES}/t")
    assert status == 200 and data_of(payload) == {"table": {
        "name": "t", "ddl": "CREATE TABLE t (a INTEGER, b TEXT)", "columns": [
            {"name": "a", "type": "INTEGER", "nullable": True, "primary_key": False, "default_value": None},
            {"name": "b", "type": "TEXT", "nullable": True, "primary_key": False, "default_value": None},
        ], "indexes": [], "foreign_keys": [], "row_count": 2, "comment": "",
    }, "workspace_id": "test"}
    status, payload = call("GET", f"{TABLES}/t/page?limit=1&offset=1")
    assert data_of(payload) == {"columns": ["a", "b"], "rows": [[2, "y"]], "total": 2, "workspace_id": "test"}
    status, payload = call("GET", f"{TABLES}/%E8%AE%A2%E5%8D%95%3A2026/page")
    assert status == 200 and data_of(payload)["rows"] == [[9]]


def test_an_unknown_table_in_the_authorized_read_layer_is_rejected(rows):
    for path in (f"{TABLES}/nope/columns", f"{TABLES}/t/values?columns=b,nope"):
        status, payload = call("GET", path)
        assert status == 422 and payload["error"]["code"] == "QUERY_VALIDATION_FAILED"
    status, payload = call("GET", f"{TABLES}/t/values")
    assert status == 422 and payload["error"]["details"]["fields"][0]["reason"] == "missing"


def test_schema_snapshot_reads_the_requested_tables(rows):
    status, payload = call("POST", f"{TABLES}:schema-snapshot", {"tables": ["t"], "columns_only": True})
    snapshot = data_of(payload)
    assert status == 200 and snapshot["table_count"] == 1
    assert snapshot["tables"] == [{"table": "t", "columns": [
        {"name": "a", "type": "INTEGER", "null": False, "pk": False},
        {"name": "b", "type": "TEXT", "null": False, "pk": False},
    ]}]
    _status, payload = call("POST", f"{TABLES}:schema-snapshot", {})
    snapshot = data_of(payload)
    assert snapshot["table_count"] == 3 and all(table["create_sql"] for table in snapshot["tables"])


def test_schema_gap_reports_layers_without_tables(rows):
    status, payload = call("GET", f"{SRC}/catalog:schema-gap?layers=ODS,DWD&business=sales")
    gap = data_of(payload)
    assert status == 200 and gap["business"] == "sales" and gap["total_tables"] == 3
    assert gap["gap"] == {
        "ODS": {"count": 1, "tables": ["ods_lines"], "missing": False},
        "DWD": {"count": 0, "tables": [], "missing": True},
    }


def test_search_and_snapshot_failures_are_query_failures(rows, monkeypatch):
    _spy(monkeypatch, "db_svc", search_tables={"ok": False, "error": "near \"LIMIT\": syntax error", "query": "t",
                                               "db_ref": "sqlite:///x"},
         schema_snapshot={"ok": False, "error": "boom", "db_ref": "sqlite:///x", "elapsed_ms": 3})
    status, payload = call("GET", f"{TABLES}:search?q=t&top_k=5")
    assert status == 422 and payload["error"]["code"] == "QUERY_FAILED" and payload["error"]["details"] == {"query": "t"}
    status, payload = call("POST", f"{TABLES}:schema-snapshot", {})
    assert status == 422 and payload["error"]["code"] == "QUERY_FAILED" and payload["error"]["details"] == {
        "elapsed_ms": 3}


def test_browsing_failures_keep_their_meaning(rows, monkeypatch):
    def detail(error: Exception) -> None:
        _spy(monkeypatch, "db_svc", get_table_detail=error)
        return call("GET", f"{TABLES}/nope")

    status, payload = detail(TableNotFoundError("table not found: nope"))
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = detail(ValueError("source_id is required for business access"))
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"
    # 服务端缺陷不能被伪装成「找不到」
    status, payload = detail(KeyError("bug"))
    assert status == 500 and payload["error"]["code"] == "INTERNAL_ERROR" and "bug" not in json.dumps(payload)


def test_unknown_query_parameters_are_rejected(rows):
    status, payload = call("GET", f"{TABLES}?db_ref=sqlite:///x")
    assert status == 422 and payload["error"]["details"]["fields"][0]["reason"] == "unknown_parameter"
    status, payload = call("GET", f"{TABLES}/t/page?limit=0")
    assert status == 422 and payload["error"]["details"]["fields"][0]["reason"] == "range"


# ---------------------------------------------------------------------------
# 管理：类型目录、列表、登记、编辑、删除、连通性测试、结构推断
# ---------------------------------------------------------------------------


def test_type_catalog_lists_the_registered_types(monkeypatch):
    types = [{"type_id": "sqlite", "fields": [{"key": "path"}]}]
    spy = _spy(monkeypatch, list_source_types={"ok": True, "types": types})
    status, payload = call("GET", "/v1/data-source-types")
    assert status == 200 and data_of(payload) == {"types": types}
    assert spy.calls == [("list_source_types", (), {})]


def test_list_is_paged_and_says_whether_the_workspace_comes_from_config(workspace, monkeypatch):
    sources = [{"source_id": f"s{index}", "ref": f"sqlite:///s{index}.db"} for index in range(3)]
    spy = _spy(monkeypatch, list_datasources={"ok": True, "datasources": sources, "yaml_workspace": True})
    status, payload = call("GET", f"{SOURCES}?page_size=2")
    page = data_of(payload)
    assert status == 200 and page["total"] == 3 and page["yaml_workspace"] is True and page["next_page_token"]
    assert [item["source_id"] for item in page["items"]] == ["s0", "s1"]
    assert spy.calls == [("list_datasources", (), {"workspace_id": "test"})]
    _spy(monkeypatch, list_datasources={"ok": False, "error_code": "WORKSPACE_CONTEXT_REQUIRED", "datasources": []})
    status, payload = call("GET", SOURCES)
    assert status == 400 and payload["error"]["code"] == "WORKSPACE_CONTEXT_REQUIRED"


_CREATE = {"source_id": "s1", "type": "csv", "path": "/x.csv"}
_CREATED = {"ok": True, "source_id": "s1", "db_ref": "csv:///x.csv", "semantic_collection": {"status": "queued"}}


def test_create_needs_an_idempotency_key_and_replays_the_first_result(workspace, monkeypatch):
    spy = _spy(monkeypatch, create_source=_CREATED)
    status, payload = call("POST", SOURCES, _CREATE)
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED" and spy.calls == []

    first = call("POST", SOURCES, _CREATE, {"Idempotency-Key": "create-1"})
    assert first[0] == 201 and data_of(first[1]) == {
        "source_id": "s1", "db_ref": "csv:///x.csv", "semantic_collection": {"status": "queued"}, "workspace_id": "test",
    }
    # 工作空间来自路径；请求体里没传的可选项按缺省值补齐
    assert spy.calls == [("create_source", ({"source_id": "s1", "type": "csv", "path": "/x.csv", "description": "",
                                             "rebind": False, "workspace_id": "test"},), {})]
    again = call("POST", SOURCES, _CREATE, {"Idempotency-Key": "create-1"})
    assert again[0] == 201 and again[1]["data"] == first[1]["data"] and len(spy.calls) == 1
    other = call("POST", SOURCES, {"source_id": "s2", "type": "csv", "path": "/y.csv"},
                 {"Idempotency-Key": "create-1"})
    assert other[0] == 409 and other[1]["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_create_passes_the_consent_to_rebind_to_the_engine(workspace, monkeypatch):
    """数据接入技能在用户同意换绑后会在登记请求里带 rebind；工作空间已绑定别的业务源时它决定是否改绑。"""
    spy = _spy(monkeypatch, create_source=_CREATED)
    status, _payload = call("POST", SOURCES, {**_CREATE, "rebind": True}, {"Idempotency-Key": "create-rebind"})
    assert status == 201 and spy.calls == [(
        "create_source", ({"source_id": "s1", "type": "csv", "path": "/x.csv", "description": "", "rebind": True,
                           "workspace_id": "test"},), {},
    )]


@pytest.mark.parametrize("body", [
    {"type": "csv", "path": "/x.csv"}, {"source_id": "s1", "path": "/x.csv"},
    {"source_id": "s1", "type": "csv", "workspace_id": "test"},
    {"source_id": "s1", "type": "csv", "path": "/x.csv", "db_ref": "csv:///x.csv"},
    {"source_id": "s1", "type": "csv", "path": "/x.csv", "no_such_field": 1},
    {"source_id": "s1", "type": "csv", "path": "/x.csv", "description": "d" * 501},
], ids=["no-id", "no-type", "workspace_id", "db_ref", "unknown", "long-description"])
def test_create_rejects_bodies_outside_its_declaration(workspace, monkeypatch, body):
    spy = _spy(monkeypatch, create_source=_CREATED)
    status, payload = call("POST", SOURCES, body, {"Idempotency-Key": "create-bad"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED" and spy.calls == []


_CREATE_FAILURES = [
    # 带错误码的失败：错误码登记为稳定错误码，HTTP 状态沿用旧接口的，其余字段进 details
    ({"error_code": "WORKSPACE_ALREADY_BOUND", "error": "workspace 'test' already bound to another data source",
      "detail": {"workspace_id": "test"}}, 409, "WORKSPACE_ALREADY_BOUND",
     {"detail": {"workspace_id": "test"}, "error_code": "WORKSPACE_ALREADY_BOUND"}),
    ({"error_code": "SOURCE_ALREADY_BOUND", "error": "already registered"}, 409, "SOURCE_ALREADY_BOUND",
     {"error_code": "SOURCE_ALREADY_BOUND"}),
    ({"error_code": "YAML_WORKSPACE_READ_ONLY", "error": "YAML workspaces cannot own managed data sources"}, 409,
     "YAML_WORKSPACE_READ_ONLY", {"error_code": "YAML_WORKSPACE_READ_ONLY"}),
    ({"error_code": "SOURCE_TYPE_UNAVAILABLE", "error": "source type 'ftp' is not available yet",
      "unavailable_reason": "not_released"}, 400, "SOURCE_TYPE_UNAVAILABLE",
     {"unavailable_reason": "not_released", "error_code": "SOURCE_TYPE_UNAVAILABLE"}),
    ({"error_code": "DB_NOT_FOUND", "error": "(1049, \"Unknown database 'sales'\")"}, 400, "DB_NOT_FOUND",
     {"error_code": "DB_NOT_FOUND"}),
    ({"error_code": "TEST_FAILED", "error": "connection refused"}, 400, "TEST_FAILED", {"error_code": "TEST_FAILED"}),
    # 只给了文字说明的失败：登记表报的冲突按冲突回答，其余是校验失败
    ({"error": "source_id already exists: s1"}, 409, "RESOURCE_ID_CONFLICT", {"error_code": "RESOURCE_ID_CONFLICT"}),
    ({"error": "source_id was deleted and cannot be reused: s1"}, 409, "RESOURCE_ID_CONFLICT",
     {"error_code": "RESOURCE_ID_CONFLICT"}),
    ({"error": "physical database already registered in workspace: s0"}, 409, "SOURCE_ALREADY_BOUND",
     {"error_code": "SOURCE_ALREADY_BOUND"}),
    ({"error": "unknown source type: nope"}, 422, "VALIDATION_FAILED", {"error_code": "VALIDATION_FAILED"}),
    ({"error": "source_id must be 1-64 chars of letters/digits/_/-"}, 422, "VALIDATION_FAILED",
     {"error_code": "VALIDATION_FAILED"}),
    # 业务层给出了没登记过的错误码：按校验失败回答，原码留在 details 里备查
    ({"error_code": "CONNECTION_FAILED", "error": "Cannot create source"}, 422, "VALIDATION_FAILED",
     {"error_code": "VALIDATION_FAILED", "upstream_error_code": "CONNECTION_FAILED"}),
]


@pytest.mark.parametrize(("result", "status", "code", "details"), _CREATE_FAILURES,
                         ids=["workspace-bound", "source-bound", "yaml", "type-unavailable", "db-not-found",
                              "test-failed", "id-exists", "id-reused", "physical-bound", "unknown-type", "bad-id",
                              "unregistered-code"])
def test_create_failures_are_stable_errors_that_keep_their_triage_code(
    workspace, monkeypatch, result, status, code, details,
):
    spy = _spy(monkeypatch, create_source={"ok": False, **result})
    got_status, payload = call("POST", SOURCES, _CREATE, {"Idempotency-Key": "create-fail"})
    assert got_status == status and "data" not in payload
    assert payload["error"] == {"code": code, "message": result["error"], "retryable": False, "details": details}
    # 不可以重试的失败记成了这把幂等键的结果：重放得到同一个错误，不再执行一次
    replayed = call("POST", SOURCES, _CREATE, {"Idempotency-Key": "create-fail"})[1]
    assert replayed["error"] == payload["error"] and len(spy.calls) == 1


def test_an_unexpected_failure_is_an_opaque_500_and_releases_the_idempotency_key(workspace, monkeypatch):
    spy = _spy(monkeypatch, create_source=RuntimeError("metadata storage unavailable"))
    for _attempt in range(2):
        status, payload = call("POST", SOURCES, _CREATE, {"Idempotency-Key": "create-crash"})
        assert status == 500 and payload["error"] == {
            "code": "INTERNAL_ERROR", "message": "处理请求时出错，详情见引擎日志", "retryable": False,
        }
    # 服务端故障没有记成幂等结果：带同一把键再来会重新执行
    assert len(spy.calls) == 2


def test_update_takes_the_source_from_the_path_and_treats_null_as_not_sent(workspace, monkeypatch):
    updated = {"ok": True, "source_id": "orders", "db_ref": "sqlite:///y.db", "workspace_id": "test"}
    spy = _spy(monkeypatch, update_source=updated)
    status, payload = call("PATCH", SRC,{"path": "/y.db", "description": None, "auto_enrich": False})
    assert status == 200 and data_of(payload) == {"source_id": "orders", "db_ref": "sqlite:///y.db",
                                                  "workspace_id": "test"}
    assert spy.calls == [("update_source", ({"path": "/y.db", "auto_enrich": False, "source_id": "orders",
                                             "workspace_id": "test"},), {})]
    for field in ("source_id", "workspace_id", "operation_id", "force"):
        status, payload = call("PATCH", SRC,{"description": "d", field: "x"})
        assert status == 422 and payload["error"]["details"]["fields"][0]["name"] == f"body.{field}"


@pytest.mark.parametrize(("message", "status", "code"), [
    ("source not found: ghost", 404, "SOURCE_NOT_FOUND"),
    ("source is unavailable in the current workspace", 404, "SOURCE_NOT_FOUND"),
    ("type cannot be changed; delete and recreate", 422, "VALIDATION_FAILED"),
    ("physical database already registered in workspace: s0", 409, "SOURCE_ALREADY_BOUND"),
    ("physical address is unchanged", 422, "VALIDATION_FAILED"),
    ("YAML workspaces cannot own managed sources", 409, "YAML_WORKSPACE_READ_ONLY"),
], ids=["missing", "other-workspace", "type-change", "physical-bound", "unchanged", "yaml"])
def test_update_failures_are_stable_errors(workspace, monkeypatch, message, status, code):
    _spy(monkeypatch, update_source={"ok": False, "error": message})
    got_status, payload = call("PATCH", SRC,{"description": "d"})
    assert got_status == status and payload["error"]["code"] == code and payload["error"]["message"] == message


def test_update_keeps_the_triage_code_of_a_failed_connection_test(workspace, monkeypatch):
    result = {"ok": False, "error_code": "DB_NOT_FOUND", "error": "(1049, \"Unknown database 'sales'\")"}
    _spy(monkeypatch, update_source=result)
    status, payload = call("PATCH", SRC,{"path": "/y.db"})
    assert status == 400 and payload["error"]["code"] == "DB_NOT_FOUND" and payload["error"]["details"] == {
        "error_code": "DB_NOT_FOUND"}


@pytest.mark.parametrize(("message", "status", "code"), [
    ("source is unavailable in the current workspace", 404, "SOURCE_NOT_FOUND"),
    ("YAML workspaces cannot own managed sources", 409, "YAML_WORKSPACE_READ_ONLY"),
    ("operation_id belongs to another operation", 422, "VALIDATION_FAILED"),
], ids=["missing", "yaml", "other-operation"])
def test_delete_failures_are_stable_errors(workspace, monkeypatch, message, status, code):
    spy = _spy(monkeypatch, delete_source={"ok": False, "error": message})
    got_status, payload = call("DELETE", SRC)
    assert got_status == status and payload["error"]["code"] == code
    assert spy.calls == [("delete_source", ({"source_id": "orders", "workspace_id": "test"},), {})]


def test_delete_reports_the_impact_of_the_removal(workspace, monkeypatch):
    removed = {"ok": True, "source_id": "orders", "event_id": "evt", "side_effect_status": "pending"}
    _spy(monkeypatch, delete_source=removed)
    status, payload = call("DELETE", SRC)
    assert status == 200 and data_of(payload) == {"source_id": "orders", "event_id": "evt",
                                                  "side_effect_status": "pending", "workspace_id": "test"}


def test_test_connection_sends_the_form_with_the_workspace_and_needs_no_idempotency_key(workspace, monkeypatch):
    spy = _spy(monkeypatch, test_connection={"ok": True, "message": "SQLite database readable (3 tables)"})
    status, payload = call("POST", f"{SOURCES}:test-connection", {"type": "sqlite", "path": "/x.db", "port": None})
    assert status == 200 and data_of(payload) == {"message": "SQLite database readable (3 tables)",
                                                  "workspace_id": "test"}
    assert spy.calls == [("test_connection", ({"type": "sqlite", "path": "/x.db", "workspace_id": "test"},), {})]
    status, payload = call("POST", f"{SOURCES}:test-connection", {"path": "/x.db"})
    assert status == 422 and payload["error"]["details"]["fields"][0]["name"] == "body.type"


_TEST_FAILURES = [
    ({"error_code": "DB_NOT_FOUND", "error": "(1049, \"Unknown database 'sales'\")"}, 400, "DB_NOT_FOUND",
     {"error_code": "DB_NOT_FOUND"}),
    ({"error_code": "TEST_FAILED", "error": "(2003, \"Can't connect to MySQL server\")"}, 400, "TEST_FAILED",
     {"error_code": "TEST_FAILED"}),
    ({"error_code": "SOURCE_TYPE_UNAVAILABLE", "error": "not available yet", "unavailable_reason": "driver_missing:x"},
     400, "SOURCE_TYPE_UNAVAILABLE",
     {"unavailable_reason": "driver_missing:x", "error_code": "SOURCE_TYPE_UNAVAILABLE"}),
    ({"error": "path is required"}, 422, "VALIDATION_FAILED", {"error_code": "VALIDATION_FAILED"}),
]


@pytest.mark.parametrize(("result", "status", "code", "details"), _TEST_FAILURES,
                         ids=["db-not-found", "test-failed", "type-unavailable", "invalid-form"])
def test_test_connection_failures_carry_the_triage_code(workspace, monkeypatch, result, status, code, details):
    _spy(monkeypatch, test_connection={"ok": False, **result})
    got_status, payload = call("POST", f"{SOURCES}:test-connection", {"type": "sqlite", "path": ""})
    assert got_status == status and payload["error"]["code"] == code
    assert payload["error"]["message"] == result["error"] and payload["error"]["details"] == details


def test_probe_reaches_the_registered_source_through_the_real_registry(rows):
    status, payload = call("GET", f"{SRC}:probe")
    assert status == 200 and data_of(payload)["message"] == "SQLite database readable (3 tables)"


def test_probe_tests_the_registered_source_and_reports_its_failure(workspace, monkeypatch, rows):
    ok = {"ok": True, "message": "SQLite database readable (3 tables)", "db_ref": rows[0]["db_ref"]}
    spy = _spy(monkeypatch, probe_datasource=ok)
    status, payload = call("GET", f"{SRC}:probe")
    assert status == 200 and data_of(payload) == {"message": "SQLite database readable (3 tables)",
                                                  "db_ref": rows[0]["db_ref"], "workspace_id": "test"}
    assert spy.calls == [("probe_datasource", ("",), {"workspace_id": "test", "source_id": "orders"})]

    for result, code in [({"ok": False, "db_ref": "", "error": "(2003, \"Can't connect\")"}, "TEST_FAILED"),
                         ({"ok": False, "db_ref": "", "error_code": "DB_NOT_FOUND", "error": "1049"}, "DB_NOT_FOUND")]:
        _spy(monkeypatch, probe_datasource=result)
        status, payload = call("GET", f"{SRC}:probe")
        assert status == 400 and payload["error"] == {
            "code": code, "message": result["error"], "retryable": False, "details": {"error_code": code},
        }
    # probe 登记在「读取单个数据源」之前，同名的编号段不会被它抢走
    assert _operation("probeDataSource").handler is data_sources.probe_data_source


@pytest.mark.parametrize(("message", "status", "code"), [
    ("file not found: /data/x.csv", 404, "NOT_FOUND"),
    ("relative file path is outside allowed data roots", 400, "FILE_ACCESS_DENIED"),
    ("a local relative path is required", 400, "FILE_ACCESS_DENIED"),
    ("not a csv file", 422, "VALIDATION_FAILED"),
], ids=["missing", "outside-roots", "uri", "other"])
def test_infer_schema_failures_are_stable_errors(workspace, monkeypatch, message, status, code):
    spy = _spy(monkeypatch, infer_csv_schema={"ok": False, "error": message})
    got_status, payload = call("POST", f"{SOURCES}:infer-schema", {"path": "https://x/y.csv", "sample_rows": 50})
    assert got_status == status and payload["error"]["code"] == code
    assert spy.calls == [("infer_csv_schema", ("https://x/y.csv", 50), {})]


def test_infer_schema_defaults_the_sample_size(workspace, monkeypatch):
    inferred = {"ok": True, "file": "x.csv", "columns": [{"name": "a"}], "row_count": 3}
    _spy(monkeypatch, infer_csv_schema=inferred)
    status, payload = call("POST", f"{SOURCES}:infer-schema", {"path": "/data/x.csv"})
    assert status == 200 and data_of(payload) == {"file": "x.csv", "columns": [{"name": "a"}], "row_count": 3,
                                                  "workspace_id": "test"}
