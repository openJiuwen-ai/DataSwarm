# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dw_client 共享委托层单测（方案批次 2：skill 侧 db_connector → dwcli 委托）。

dw_client 保留 db_connector 的函数签名（首参 db_ref），内部经 subprocess 调 dwcli 的 /v1 命令，
skill 侧换 import 行即完成迁移。
覆盖：query/query_dict/tables/schema/list_indexes/show_create_table/business_read 的命令映射/
metadata_database_name/default_db_ref/parse_db_ref/quote_ident + 错误传播与重试。
产品对用户的数据库只读，dw_client 不提供写操作。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SKILLS = Path("dataswarm/skills")
sys.path.insert(0, str(_SKILLS / "_dw_common" / "scripts"))
import dw_client as dc  # noqa: E402


class _FakeRun:
    """记录 subprocess.run 调用，返回可控 stdout。"""

    def __init__(self, payloads):
        self.payloads = list(payloads)  # 每次调用弹一个 dict
        self.calls: list[list[str]] = []
        self.bodies: list[dict] = []  # --json-file 文件里的请求体
        self.inputs: list[str | None] = []  # 写给 dwcli 标准输入的原文
        self.envs: list[dict] = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        self.inputs.append(None if kw.get("input") is None else kw["input"].decode("utf-8"))
        self.envs.append(kw.get("env") or {})
        if "--json-file" in cmd:
            self.bodies.append(json.loads(Path(cmd[cmd.index("--json-file") + 1]).read_text(encoding="utf-8")))
        payload = self.payloads.pop(0) if self.payloads else {}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode("utf-8"))


_ROWS = {"rows": [[1, "x"]], "columns": ["a", "b"], "row_count": 1, "truncated": False, "elapsed_ms": 5}


@pytest.fixture
def fake_run(monkeypatch):
    fr = _FakeRun([])
    monkeypatch.setattr(subprocess, "run", fr)
    monkeypatch.setattr(dc.dw_cli, "command", lambda *args: ["dwcli", *args])
    monkeypatch.setenv("JIUWENSWARM_SOURCE_ID", "orders")
    return fr


# --------------------------------------------------------------------------
# query / query_dict
# --------------------------------------------------------------------------
def test_query_runs_sql_on_the_selected_source(fake_run):
    """SQL 经标准输入交给 `sql run`；数据源由 source_id 指定，db_ref 不再发给服务端。"""
    fake_run.payloads = [dict(_ROWS)]
    out = dc.query("doris://h/d", "SELECT 1", limit=50)
    assert fake_run.calls == [["dwcli", "sql", "run", "--limit", "50", "--sql-file", "-", "--source-id", "orders"]]
    assert fake_run.inputs == ["SELECT 1"]
    # 输出就是 /v1 成功信封里的 data：db_connector 兼容 shape
    assert (out["row_count"], out["columns"], out["rows"]) == (1, ["a", "b"], [[1, "x"]])
    assert out["truncated"] is False and out["elapsed_ms"] == 5
    assert out["db"] == {"ref": "doris://h/d"}


def test_query_error_raises_with_code_and_detail(fake_run):
    fake_run.payloads = [{"status": "error", "http_code": 422, "error": "QUERY_VALIDATION_FAILED",
                          "detail": "(1142, perm denied)"}]
    with pytest.raises(RuntimeError, match=r"QUERY_VALIDATION_FAILED: .*perm denied"):
        dc.query("doris://h/d", "SELECT 1")


@pytest.mark.parametrize("operation, arguments, command", [
    ("context", {}, ["datasource", "context"]),
    ("catalog", {}, ["datasource", "catalog"]),
    ("schema-columns", {}, ["datasource", "schema-columns"]),
    ("schema", {"dataset": "t1"}, ["datasource", "schema", "--table", "t1"]),
    ("preview", {"dataset": "t1", "limit": 20}, ["datasource", "preview", "--table", "t1", "--limit", "20"]),
    ("values", {"dataset": "t1", "columns": ["a", "b"], "limit": 5},
     ["datasource", "values", "--table", "t1", "--columns", "a,b", "--limit", "5"]),
    ("count", {"dataset": "t1"}, ["datasource", "count", "--table", "t1"]),
    ("query", {"sql": "SELECT 1", "limit": 10}, ["sql", "run", "--limit", "10", "--sql-file", "-"]),
    ("preflight", {"sql": "SELECT 1"}, ["sql", "explain", "--sql-file", "-"]),
    ("validate", {"sql": "SELECT 1"}, ["sql", "explain", "--mode", "static", "--sql-file", "-"]),
])
def test_every_business_read_operation_has_its_own_command(fake_run, operation, arguments, command):
    fake_run.payloads = [{"answer": 1}]
    assert dc.business_read(operation, "doris://h/d", **arguments) == {"answer": 1}
    assert fake_run.calls == [["dwcli", *command, "--source-id", "orders"]]
    assert fake_run.inputs == [arguments.get("sql")]


def test_unknown_business_read_operation_is_rejected_before_transport(fake_run):
    with pytest.raises(ValueError, match="unsupported business read operation"):
        dc.business_read("drop", "doris://h/d", sql="SELECT 1")
    assert fake_run.calls == []


def test_other_roles_are_rejected_before_transport(fake_run):
    """v1 只按 source_id 认数据源：既不是 business 也不是 metadata 的角色没有对应的接口。"""
    for call in (lambda: dc.query("doris://h/d", "SELECT 1", role="system"),
                 lambda: dc.tables("doris://h/d", role="system"),
                 lambda: dc.schema("doris://h/d", "t", role="metadata")):
        with pytest.raises(ValueError, match="role must be business or metadata"):
            call()
    assert fake_run.calls == []


def test_transient_failures_retry_with_the_same_idempotency_key(fake_run, monkeypatch):
    """连接类瞬时错误重试；几次重试共用一把幂等键，上一次其实执行完时不会把写操作再做一遍。"""
    monkeypatch.setattr(dc.time, "sleep", lambda seconds: None)
    refused = {"status": "error", "error": "connection failed: refused"}
    busy = {"status": "error", "http_code": 409, "error": "IDEMPOTENCY_IN_PROGRESS", "detail": "in progress"}
    fake_run.payloads = [refused, busy, dict(_ROWS)]
    assert dc.query("doris://h/d", "SELECT 1")["row_count"] == 1
    assert len(fake_run.calls) == 3
    keys = {env["DWCLI_IDEMPOTENCY_KEY"] for env in fake_run.envs}
    assert len(keys) == 1 and len(next(iter(keys))) == 32


def test_business_failures_are_not_retried(fake_run):
    fake_run.payloads = [{"status": "error", "http_code": 422, "error": "QUERY_VALIDATION_FAILED", "detail": "bad"}]
    with pytest.raises(RuntimeError):
        dc.query("doris://h/d", "SELECT 1")
    assert len(fake_run.calls) == 1


def test_business_read_requires_source_id_before_transport(fake_run, monkeypatch):
    monkeypatch.delenv("JIUWENSWARM_SOURCE_ID")
    with pytest.raises(ValueError, match="source_id is required"):
        dc.business_read("query", "doris://h/d", sql="SELECT 1")
    assert fake_run.calls == []


def test_query_dict_zips_columns(fake_run):
    fake_run.payloads = [dict(_ROWS)]
    out = dc.query_dict("doris://h/d", "SELECT 1")
    assert out == [{"a": 1, "b": "x"}]


# --------------------------------------------------------------------------
# tables / schema / indexes / show_create
# --------------------------------------------------------------------------
def test_tables(fake_run):
    fake_run.payloads = [{"datasets": [{"sql_identifier": "t1"}]}]
    out = dc.tables("doris://h/d")
    assert out["tables"] == ["t1"] and out["table_count"] == 1
    assert fake_run.calls == [["dwcli", "datasource", "catalog", "--source-id", "orders"]]


def test_tables_metadata_role_sqlite_uses_sqlite_master(fake_run):
    """元库 SQLite 时走 sqlite_master——SHOW TABLES 是 MySQL/Doris 方言。"""
    fake_run.payloads = [{"rows": [["dw_tasks"]], "columns": ["name"], "row_count": 1, "truncated": False}]
    out = dc.tables("sqlite:///C:/meta.db", role="metadata")
    cmd = fake_run.calls[0]
    assert cmd == ["dwcli", "sql", "run", "--role", "metadata", "--limit", "10000", "--sql-file", "-"]
    sql_arg = fake_run.inputs[0]
    assert "sqlite_master" in sql_arg
    assert "SHOW TABLES" not in sql_arg
    assert out["tables"] == ["dw_tasks"]


def test_tables_metadata_role_doris_keeps_show_tables(fake_run):
    fake_run.payloads = [{"rows": [["dw_tasks"]], "columns": ["Tables_in_bigdata"], "row_count": 1, "truncated": False}]
    out = dc.tables("doris://h/bigdata", role="metadata")
    sql_arg = fake_run.inputs[0]
    assert sql_arg == "SHOW TABLES"
    assert out["tables"] == ["dw_tasks"]


def test_schema(fake_run):
    fake_run.payloads = [{"columns": [{"name": "id", "type": "int"}], "table": "t1"}]
    out = dc.schema("doris://h/d", "t1")
    assert out["columns"][0]["name"] == "id"
    assert fake_run.calls == [["dwcli", "datasource", "schema", "--table", "t1", "--source-id", "orders"]]


def test_schema_surfaces_resolved_table(fake_run):
    """服务端目录回填的规范表名（裸表名 → "schema"."table"）要透传给调用方。"""
    fake_run.payloads = [{"resolved_table": '"indextrade_database"."index_info"', "table": "index_info",
                          "columns": [{"name": "ts_code", "type": "VARCHAR"}]}]
    out = dc.schema("duckdb://D:/stockindex.duckdb?source_type=duckdb", "index_info")
    assert out["resolved_table"] == '"indextrade_database"."index_info"'
    assert out["table"] == "index_info"


def test_business_error_preserves_detail(fake_run):
    """业务错误必须带出 detail——否则技能侧只看到 "not_found" 这类光秃错误名。"""
    fake_run.payloads = [{"status": "error", "http_code": 404, "error": "NOT_FOUND",
                          "detail": "table 'missing_tbl' not found in this datasource"}]
    with pytest.raises(RuntimeError) as exc:
        dc.schema("duckdb://D:/stockindex.duckdb?source_type=duckdb", "missing_tbl")
    assert not isinstance(exc.value, dc.WorkspaceContextError)
    assert "NOT_FOUND" in str(exc.value)
    assert "missing_tbl" in str(exc.value)


def test_validation_error_carries_field_details(fake_run):
    """422 的字段级明细必须进消息——重发同一请求必然复现，字段名是修请求的唯一线索。"""
    fake_run.payloads = [{"status": "error", "http_code": 422, "error": "VALIDATION_FAILED",
                          "error_code": "VALIDATION_FAILED", "detail": "请求体校验失败", "retryable": False,
                          "details": {"fields": [{"name": "body.limit", "reason": "range",
                                                  "message": "必须在 -∞ 到 10000 之间"}]}}]
    with pytest.raises(RuntimeError, match=r"body\.limit: range: 必须在 -∞ 到 10000 之间"):
        dc.query("doris://h/d", "SELECT 1")


@pytest.mark.parametrize("code", list(dc._WORKSPACE_ERROR_CODES))
def test_workspace_error_keeps_code(fake_run, code):
    fake_run.payloads = [{"status": "error", "http_code": 400, "error": code,
                          "detail": "workspace_id is required"}]
    with pytest.raises(dc.WorkspaceContextError) as exc:
        dc.tables("duckdb://D:/a.duckdb?source_type=duckdb")
    assert exc.value.code == code
    assert "workspace_id is required" in str(exc.value)


def test_list_indexes_duckdb_returns_empty_without_query(fake_run):
    """duckdb 文件源是运行时 VIEW，无索引语义——本地短路返回空，不发 SHOW INDEX。

    回归：此前 duckdb 落 SHOW INDEX FROM 分支，DuckDB 无此语法直接报错，
    巡检 schema 阶段必坏（服务端 db_connector 早有 duckdb 分支，skill 副本漂移）。
    """
    out = dc.list_indexes("duckdb://D:/data/orders.csv?source_type=csv", "orders")
    assert out == {"table": "orders", "indexes": [],
                   "db": {"type": "duckdb", "ref": "duckdb://D:/data/orders.csv?source_type=csv"}}
    assert fake_run.calls == []  # 未发任何 dwcli 调用（本地短路）


def test_show_create_table_duckdb_returns_empty_without_query(fake_run):
    """duckdb 文件源 VIEW 由运行时注册，无持久 DDL——本地短路返回空串。"""
    out = dc.show_create_table("duckdb://D:/data/orders.csv?source_type=csv", "orders")
    assert out == {"table": "orders", "create_sql": "",
                   "db": {"type": "duckdb", "ref": "duckdb://D:/data/orders.csv?source_type=csv"}}
    assert fake_run.calls == []


def test_list_indexes_doris_still_shows(fake_run):
    """doris/mysql 仍走 SHOW INDEX（duckdb 短路不影响既有分支）。"""
    fake_run.payloads = [{"rows": [["t", 0, "PRIMARY", 1, "id"]],
                          "columns": ["Table", "Non_unique", "Key_name", "Seq", "Column"],
                          "row_count": 1, "truncated": False}]
    out = dc.list_indexes("doris://h/d", "t")
    assert out["indexes"]
    assert "SHOW INDEX FROM" in fake_run.inputs[0]


# --------------------------------------------------------------------------
# 本地解析（不 subprocess）：metadata_db_ref / default_db_ref / parse_db_ref / quote_ident
# --------------------------------------------------------------------------
def test_parse_db_ref_pure_local():
    """parse_db_ref 走 dw_sql_utils 纯函数（不读凭据、不 subprocess）。"""
    spec = dc.parse_db_ref("doris://host:9030/olist")
    assert spec["type"] == "doris" and spec["database"] == "olist"


def test_parse_db_ref_duckdb():
    """duckdb:// 文件源 ref：location/query 解析 + database 取文件/目录名。"""
    spec = dc.parse_db_ref(
        "duckdb://D:/data/%E5%AE%A2%E6%88%B7%E7%9B%AE%E5%BD%95"
        "?source_type=csv&table_name=customers"
    )
    assert spec["type"] == "duckdb"
    assert spec["location"] == "D:/data/客户目录"
    assert spec["source_type"] == "csv"
    assert spec["table_name"] == "customers"
    assert spec["database"] == "客户目录"
    # 默认 table_name：单文件取 stem，目录/S3/非法标识符回退 data
    assert dc.parse_db_ref("duckdb://D:/data/orders.csv?source_type=csv")["table_name"] == "orders"
    assert dc.parse_db_ref("duckdb://D:/data?source_type=csv")["table_name"] == "data"
    assert dc.parse_db_ref("duckdb://s3://bucket/prefix?source_type=csv")["table_name"] == "data"


def test_quote_ident_duckdb():
    """duckdb 标识符用双引号（同 sqlite），信息架构 SQL 不可用须走 DESCRIBE。"""
    assert dc.quote_ident("duckdb://D:/data/orders.csv?source_type=csv", "t") == '"t"'


def test_quote_ident_by_type():
    assert dc.quote_ident("doris://h/d", "t") == "`t`"
    assert dc.quote_ident("sqlite:///x.db", "t") == '"t"'


def test_metadata_database_name_uses_server_context(monkeypatch, fake_run):
    fake_run.payloads = [{"workspace_id": "selected", "metadata": {"type": "mysql", "database": "governance"}}]
    monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "selected")
    assert dc.metadata_database_name() == "governance"
    assert fake_run.calls == [["dwcli", "datasource", "meta", "--workspace-id", "selected"]]
    with pytest.raises(ValueError, match="source_id is required"):
        dc.default_db_ref()
