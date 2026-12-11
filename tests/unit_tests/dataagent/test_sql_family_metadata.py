# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQL family regression tests; offline checks do not constitute gate C.

Real SQL Server metadata and analysis coverage lives in acceptance batch13.
"""
from __future__ import annotations

import json
import sys
import types
from unittest.mock import MagicMock

import pytest
import sqlglot
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.mssql.pyodbc import MSDialect_pyodbc
from sqlalchemy.engine import make_url

from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector as sa
from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError, QueryValidationError
from dataswarm.knowledge.engine.datasource import registry, store
from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.access.ref_codec import codec_for, quoted_table_identifier, table_identifier_parts


def source(kind, **config):
    return SourceDefinition("sql-family-test", kind, "test", "sqlalchemy", config)


@pytest.mark.parametrize("kind,probe", [("sqlserver", "SELECT 1")])
def test_connection_probe_uses_sqlserver_select(monkeypatch, kind, probe):
    connector = sa.SQLAlchemyConnector(source(kind))
    engine = MagicMock()
    monkeypatch.setattr(connector, "_engine", lambda: engine)
    assert connector.test_connection()["ok"] is True
    actual = engine.connect.return_value.__enter__.return_value.execute.call_args.args[0]
    assert str(actual) == probe


@pytest.mark.parametrize("trusted", [True, "true", "yes", "1"])
def test_sqlserver_named_instance_integrated_auth_on_both_connection_paths(trusted):
    config = dict(host=r"(localdb)\DataSwarmAcceptance", database="biz", port=1433,
                  driver="ODBC Driver 17 for SQL Server", trusted_connection=trusted,
                  user="ignored", password="ignored")
    urls = [sa._url_for(source("sqlserver", **config)),
            make_url(codec_for("sqlserver").engine_url(dict(type="sqlserver", **config), True))]
    for url in urls:
        assert url.port is None
        assert url.username is None and url.password is None
        args, _ = MSDialect_pyodbc().create_connect_args(url)
        assert r"Server=(localdb)\DataSwarmAcceptance;" in args[0]
        assert "Trusted_Connection=yes" in args[0]
        assert "UID=" not in args[0] and "PWD=" not in args[0]


@pytest.mark.parametrize("trusted", [False, "false", "no", "0", ""])
def test_sqlserver_false_flag_preserves_sql_auth(trusted):
    config = dict(host="h", database="biz", user="u", password="p", trusted_connection=trusted)
    url = sa._url_for(source("sqlserver", **config))
    assert (url.username, url.password, url.port) == ("u", "p", 1433)
    assert "Trusted_Connection" not in url.query
    assert url.query["driver"] == "ODBC Driver 18 for SQL Server"


@pytest.mark.parametrize("tls,expected", [
    ({}, {}),
    ({"trust_server_certificate": True}, {"TrustServerCertificate": "yes"}),
    ({"trust_server_certificate": "yes", "encrypt": "true"}, {"Encrypt": "yes", "TrustServerCertificate": "yes"}),
    ({"encrypt": "no"}, {"Encrypt": "no"}),
    ({"encrypt": "Strict"}, {"Encrypt": "strict"}),
    ({"encrypt": "", "trust_server_certificate": "false"}, {}),
])
def test_sqlserver_tls_options_reach_every_connection_path(monkeypatch, tls, expected):
    """ODBC 18 defaults to Encrypt=yes with certificate validation; the options must
    reach browsing, db-ref URLs and pyodbc direct connections alike, and stay absent
    when unset so the driver default applies."""
    config = dict(host="db.example", port=1433, database="biz", user="u", password="p", **tls)
    urls = [sa._url_for(source("sqlserver", **config)),
            make_url(codec_for("sqlserver").engine_url(dict(type="sqlserver", **config), False))]
    for url in urls:
        assert {k: v for k, v in url.query.items() if k in {"Encrypt", "TrustServerCertificate"}} == expected
        args, _ = MSDialect_pyodbc().create_connect_args(url)
        for key, value in expected.items():
            assert f"{key}={value}" in args[0]

    captured = {}

    def fake_connect(conn_str, timeout):
        captured["conn_str"] = conn_str
        return MagicMock()

    monkeypatch.setitem(sys.modules, "pyodbc", types.SimpleNamespace(connect=fake_connect))
    codec_for("sqlserver").connect_direct(dict(type="sqlserver", **config), False)
    for key, value in expected.items():
        assert f"{key}={value};" in captured["conn_str"]
    if not expected:
        assert "Encrypt=" not in captured["conn_str"]
        assert "TrustServerCertificate=" not in captured["conn_str"]


@pytest.mark.parametrize("bad", [
    {"encrypt": "maybe"},
    {"trust_server_certificate": "sometimes"},
    {"encrypt": "strict", "trust_server_certificate": True},
])
def test_sqlserver_invalid_tls_options_are_rejected(bad):
    with pytest.raises(ValueError):
        registry.get_source_type("sqlserver").validate(
            dict(host="h", port=1433, database="biz", user="u", **bad))
    with pytest.raises(ConnectorError):
        sa._url_for(source("sqlserver", host="h", database="biz", user="u", **bad))


@pytest.mark.parametrize("kind,extras", [
    ("sqlserver", {"driver": "ODBC Driver 17 for SQL Server", "trusted_connection": True}),
    ("sqlserver", {"driver": "", "trusted_connection": False}),
    ("sqlserver", {"driver": "ODBC Driver 18 for SQL Server", "trusted_connection": False,
                   "encrypt": "yes", "trust_server_certificate": True}),
    ("sqlserver", {"driver": "", "trusted_connection": False, "encrypt": "", "trust_server_certificate": False}),
])
def test_persisted_connection_options_survive_credentials_and_ref_decode(monkeypatch, kind, extras):
    config = dict(host="h", port=1433,
                  user="u", password="", database="biz", **extras)
    monkeypatch.setattr(store, "_ensure_table", lambda ref: None)
    monkeypatch.setattr(store, "_connect", lambda ref: MagicMock())
    monkeypatch.setattr(store, "_fetch_dicts", lambda *args: [{"config": json.dumps(config)}])
    credentials = store._find_credentials_in("unused", kind, "h", config["port"], "biz")
    for key, value in extras.items():
        assert credentials[key] == value
    monkeypatch.setattr(dbc, "_read_config_section", lambda section: {})
    monkeypatch.setenv("MSSQL_ODBC_DRIVER", "wrong_global_driver")
    monkeypatch.setenv("MSSQL_TRUSTED_CONNECTION", "true")
    monkeypatch.setenv("MSSQL_ENCRYPT", "strict")
    monkeypatch.setenv("MSSQL_TRUST_SERVER_CERTIFICATE", "true")
    monkeypatch.setattr(dbc, "_lookup_source_credentials", lambda *args: credentials)
    ref = registry.get_source_type(kind).build_ref(config)
    spec = dbc.parse_db_ref(ref)
    for key, value in extras.items():
        assert spec[key] == value
    # Saved sources carry explicit TLS options, so process-wide defaults must not leak in.
    assert str(spec["encrypt"]) != "strict"
    assert spec["trust_server_certificate"] in (False, True, "", "false", "true")
    assert dbc.sqlserver_tls_options(spec).get("Encrypt") != "strict"


def test_global_tls_environment_applies_when_no_saved_source(monkeypatch):
    monkeypatch.setenv("MSSQL_ENCRYPT", "yes")
    monkeypatch.setenv("MSSQL_TRUST_SERVER_CERTIFICATE", "true")
    monkeypatch.setattr(dbc, "_read_config_section", lambda section: {"host": "h", "user": "u", "database": "biz"})
    spec = dbc.parse_db_ref("sqlserver://")
    assert dbc.sqlserver_tls_options(spec) == {"Encrypt": "yes", "TrustServerCertificate": "yes"}


def test_explicit_global_connection_options_override_environment(monkeypatch):
    monkeypatch.setenv("MSSQL_TRUSTED_CONNECTION", "true")
    monkeypatch.setattr(dbc, "_read_config_section", lambda section: {
        "host": "h", "user": "u", "database": "biz",
        "trusted_connection": False,
    })
    assert dbc.parse_db_ref("sqlserver://")["trusted_connection"] is False


@pytest.mark.parametrize("flag", [True, "true", "yes", "1"])
def test_sqlserver_adapter_allows_integrated_auth_without_user(flag):
    registry.get_source_type("sqlserver").validate(dict(host="h", port=1433, database="biz", trusted_connection=flag))


@pytest.mark.parametrize("flag", [False, "false", "no", "0"])
def test_sqlserver_adapter_requires_user_for_sql_auth(flag):
    with pytest.raises(ValueError, match="user"):
        registry.get_source_type("sqlserver").validate(
            dict(host="h", port=1433, database="biz", trusted_connection=flag)
        )


@pytest.mark.parametrize("name,dialect,parts,quoted", [
    ("sales.orders", "tsql", ["sales", "orders"], "[sales].[orders]"),
    ("[sales].[订单.明细]]表]", "tsql", ["sales", "订单.明细]表"], "[sales].[订单.明细]]表]"),
    ("`biz`.`order``detail`", "mysql", ["biz", "order`detail"], "`biz`.`order``detail`"),
])
def test_metadata_identifier_qualification_preserves_escaping(name, dialect, parts, quoted):
    assert table_identifier_parts(name, dialect) == parts
    assert quoted_table_identifier(name, dialect) == quoted


@pytest.mark.parametrize(
    "name", ["", ".orders", "sales..orders", "sales.", "a.b.c", "orders; DROP TABLE t", "[unclosed", "[ok] trailing"]
)
def test_metadata_identifiers_reject_expressions_and_empty_parts(name):
    with pytest.raises(ValueError):
        codec_for("sqlserver").describe_sql(name)


@pytest.mark.parametrize("name,dialect,parts", [
    ("internal.sales.orders", "mysql", ["internal", "sales", "orders"]),
    ("sales.dbo.orders", "tsql", ["sales", "dbo", "orders"]),
    ("[sales].[dbo].[订单.明细]]表]", "tsql", ["sales", "dbo", "订单.明细]表"]),
])
def test_metadata_identifier_accepts_three_parts_only_when_requested(name, dialect, parts):
    assert table_identifier_parts(name, dialect, max_parts=3) == parts
    with pytest.raises(ValueError):
        table_identifier_parts(name, dialect)


def test_sqlserver_columns_keep_unicode_length_decimal_scale_and_bit_nullability():
    rows = [("id", "int", False, None, None, 1, 4, 10, 0),
            ("label", "nvarchar", True, None, "注释", 0, 84, 0, 0),
            ("amount", "decimal", True, "((0))", "", 0, 9, 18, 4),
            ("body", "nvarchar", True, None, "", 0, -1, 0, 0)]
    cols = codec_for("sqlserver").map_columns(rows)
    assert [c["type"] for c in cols] == ["int", "nvarchar(42)", "decimal(18,4)", "nvarchar(max)"]
    assert [c["null"] for c in cols] == [False, True, True, True]
    assert cols[0]["pk"] and cols[1]["comment"] == "注释"


@pytest.mark.parametrize("kind,table,rows", [
    ("sqlserver", "sales.orders", [("a", "int", False, None, "", 1), ("b", "int", False, None, "", 1)]),
])
def test_synthesized_ddl_has_one_composite_primary_key(kind, table, rows):
    cur = MagicMock()
    cur.fetchall.return_value = rows
    codec = codec_for(kind)
    ddl = codec.read_create_sql(cur, table)
    parsed = sqlglot.parse_one(ddl, read=codec.dialect)
    assert ddl.count("PRIMARY KEY") == 1
    assert len(list(parsed.find_all(sqlglot.exp.PrimaryKey))) == 1
    assert len(next(parsed.find_all(sqlglot.exp.PrimaryKey)).expressions) == 2


def test_sqlalchemy_schema_resolves_qualified_name_without_cross_schema_columns(monkeypatch):
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE orders (wrong_column INTEGER)"))
            conn.execute(text("ATTACH DATABASE ':memory:' AS sales"))
            conn.execute(text("CREATE TABLE sales.orders (order_id INTEGER PRIMARY KEY, amount NUMERIC(18,4))"))
        connector = sa.SQLAlchemyConnector(source("sqlite"))
        monkeypatch.setattr(connector, "_engine", lambda: engine)
        schema = connector.schema("sales.orders")
        assert [c["name"] for c in schema["columns"]] == ["order_id", "amount"]
        assert schema["primary_key"] == ["order_id"] and schema["schema"] == "sales"
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind,sql", [("sqlserver", "SELECT * FROM [dbo].[orders]")])
def test_query_fetches_only_limit_plus_sentinel_and_reports_truncation(monkeypatch, kind, sql):
    connector = sa.SQLAlchemyConnector(source(kind))
    result = MagicMock()
    result.fetchmany.return_value = [(1,), (2,), (3,)]
    result.keys.return_value = ["id"]
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.return_value = result
    monkeypatch.setattr(connector, "_engine", lambda: engine)
    response = connector.query(sql, limit=2)
    result.fetchmany.assert_called_once_with(3)
    assert response["rows"] == [[1], [2]] and response["row_count"] == 2
    assert response["truncated"] is True


@pytest.mark.parametrize("kind", ["sqlserver"])
@pytest.mark.parametrize("sql", ["UPDATE orders SET amount=0", "SELECT 1; SELECT 2"])
def test_sql_family_guard_refuses_writes_and_multiple_statements_before_connect(monkeypatch, kind, sql):
    connector = sa.SQLAlchemyConnector(source(kind))
    connect = MagicMock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(connector, "_engine", connect)
    with pytest.raises(QueryValidationError):
        connector.query(sql)
    connect.assert_not_called()


@pytest.mark.parametrize("kind,sql", [
    ("sqlserver", "SELECT 1 AS x INTO dbo.new_table"),
    ("sqlserver", "WITH c AS (SELECT 1 AS x) SELECT x INTO dbo.new_table FROM c"),
    ("postgresql", "SELECT 1 AS x INTO new_table"),
    ("mysql", "SELECT * FROM orders INTO OUTFILE '/tmp/export.csv'"),
    ("duckdb", "SELECT * INTO new_table FROM orders"),
])
def test_select_into_and_outfile_are_never_read_only(monkeypatch, kind, sql):
    connector = sa.SQLAlchemyConnector(source(kind))
    connect = MagicMock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(connector, "_engine", connect)
    with pytest.raises(QueryValidationError):
        connector.query(sql)
    connect.assert_not_called()


def test_sqlserver_credentials_invalidation_disposes_governance_pool(monkeypatch):
    engine = MagicMock()
    ref = "sqlserver://h:1433/biz"
    monkeypatch.setattr(dbc, "_ENGINES", {f"{ref}|ro": engine})
    monkeypatch.setattr(dbc, "parse_db_ref", lambda ref: {"type": "sqlserver"})
    monkeypatch.setattr(dbc, "_SOURCE_CREDS_CACHE", {("test",): {"user": "old"}})
    dbc.invalidate_source_credentials_cache()
    assert dbc._ENGINES == {} and dbc._SOURCE_CREDS_CACHE == {}
    engine.dispose.assert_called_once()
