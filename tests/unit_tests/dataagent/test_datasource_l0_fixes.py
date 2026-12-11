# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for source-layer issues found by the per-source L0 run (2026-11-10).

- Doris internal schema leaked into catalogs.
- DDL named PRIMARY KEY constraints (PostgreSQL / T-SQL style) were dropped.
- Local parquet/json globs were rejected as "file not found".
- The PostgreSQL / Hologres Schema field was ignored on every connection path.
- File connection tests passed for files that could not be read.
"""
from __future__ import annotations

import json
import sys
import types
from unittest.mock import MagicMock

import pytest
from sqlalchemy.engine import make_url

from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector as sa
from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError, FileAccessError
from dataswarm.knowledge.engine.access.connectors.paths import resolve_local_path
from dataswarm.knowledge.engine.access.connectors.schema_only_connector import parse_ddl
from dataswarm.knowledge.engine.datasource import registry, store
from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.access.dialect_registry import is_system_schema
from dataswarm.knowledge.engine.access.ref_codec import codec_for


def test_doris_internal_schema_is_a_system_schema():
    assert is_system_schema("doris", "__internal_schema")
    assert not is_system_schema("doris", "sales")


@pytest.mark.parametrize("dialect,ddl", [
    ("tsql", "CREATE TABLE orders ([Row ID] BIGINT NOT NULL, [Profit] FLOAT NOT NULL, "
             "CONSTRAINT PK_orders PRIMARY KEY ([Row ID]))"),
    ("postgres", 'CREATE TABLE orders ("Row ID" BIGINT NOT NULL, "Profit" DOUBLE PRECISION NOT NULL, '
                 'CONSTRAINT pk_orders PRIMARY KEY ("Row ID"))'),
    ("mysql", "CREATE TABLE orders (`Row ID` BIGINT NOT NULL, `Profit` DOUBLE NOT NULL, PRIMARY KEY (`Row ID`))"),
    ("postgres", 'CREATE TABLE t ("a" INT, "b" INT, CONSTRAINT pk_t PRIMARY KEY ("a", "b"))'),
])
def test_ddl_table_level_primary_keys_are_kept_for_every_dialect(dialect, ddl):
    (table,) = parse_ddl(ddl, dialect)
    pks = sorted(c["name"] for c in table["columns"] if c["pk"])
    assert pks == (["a", "b"] if table["name"] == "t" else ["Row ID"])
    assert all(c["nullable"] is False for c in table["columns"] if c["pk"])


def test_local_glob_is_resolved_and_must_match(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    (tmp_path / "by_year").mkdir()
    for year in (2016, 2017):
        (tmp_path / "by_year" / f"orders_{year}.csv").write_text("id\n1\n", encoding="utf-8")
    pattern = tmp_path / "by_year" / "*.csv"
    assert resolve_local_path(str(pattern)).name == "*.csv"
    assert resolve_local_path("by_year/orders_*.csv").name == "orders_*.csv"
    with pytest.raises(FileAccessError, match="no files match"):
        resolve_local_path(str(tmp_path / "by_year" / "*.parquet"))
    with pytest.raises(FileAccessError):
        resolve_local_path("../elsewhere/*.csv", must_exist=False)


def test_local_parquet_glob_source_reads_every_file(tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    con = duckdb.connect()
    for year, rows in ((2016, 3), (2017, 5)):
        target = str(tmp_path / f"orders_{year}.parquet").replace("\\", "/")
        con.execute(f"COPY (SELECT range AS id, {year} AS y FROM range({rows})) TO '{target}' (FORMAT parquet)")
    source = SourceDefinition("by_year", "parquet", "by_year", "duckdb",
                              {"location": str(tmp_path / "*.parquet"), "table_name": "orders"})
    connector = DuckDBConnector(source)
    assert connector.test_connection()["ok"] is True
    result = connector.query("SELECT y, COUNT(*) FROM orders GROUP BY y ORDER BY y")
    assert result["rows"] == [[2016, 3], [2017, 5]]


def test_pg_schema_option_is_validated():
    assert dbc.pg_search_path_options("sales") == '-c search_path="sales",public'
    assert dbc.pg_search_path_options("用户库") == '-c search_path="用户库",public'
    assert dbc.pg_search_path_options("") == ""
    for bad in ("a b", "a,b", 'a"b', "a;b", "a\\b"):
        with pytest.raises(ValueError):
            dbc.pg_search_path_options(bad)
    with pytest.raises(ValueError):
        registry.get_source_type("postgresql").validate(
            dict(host="h", port=5432, user="u", database="d", schema="x; drop"))


@pytest.mark.parametrize("kind", ["postgresql", "hologres"])
def test_pg_schema_reaches_every_connection_path(monkeypatch, kind):
    config = dict(host="pg.example", port=5432, user="u", password="p", database="datasets", schema="sales")
    url = sa._url_for(SourceDefinition("s", kind, "s", "sqlalchemy", config))
    assert url.query["options"] == '-c search_path="sales",public'
    codec_url = make_url(codec_for(kind).engine_url(dict(type=kind, **config), False))
    assert codec_url.query["options"] == '-c search_path="sales",public'

    captured = {}

    def fake_connect(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=fake_connect))
    codec_for(kind).connect_direct(dict(type=kind, **config), True)
    assert "default_transaction_read_only=on" in captured["options"]
    assert 'search_path="sales",public' in captured["options"]

    no_schema = {k: v for k, v in config.items() if k != "schema"}
    assert "options" not in sa._url_for(SourceDefinition("s", kind, "s", "sqlalchemy", no_schema)).query
    assert "?" not in codec_for(kind).engine_url(dict(type=kind, **no_schema), False)
    with pytest.raises(ConnectorError):
        sa._url_for(SourceDefinition("s", kind, "s", "sqlalchemy", dict(config, schema="a b")))


def test_saved_pg_schema_survives_credential_lookup(monkeypatch):
    config = dict(host="h", port=5432, user="u", password="p", database="datasets", schema="music")
    monkeypatch.setattr(store, "_ensure_table", lambda ref: None)
    monkeypatch.setattr(store, "_connect", lambda ref: MagicMock())
    monkeypatch.setattr(store, "_fetch_dicts", lambda *args: [{"config": json.dumps(config)}])
    credentials = store._find_credentials_in("unused", "postgresql", "h", 5432, "datasets")
    assert credentials["schema"] == "music"


def test_file_connection_test_reads_content(tmp_path, monkeypatch):
    pytest.importorskip("duckdb")
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    good = tmp_path / "good.csv"
    good.write_text("id,name\n1,a\n", encoding="utf-8")
    bad = tmp_path / "cp1252.csv"
    rows = "".join(f"{i},plain\n" for i in range(30))
    bad.write_bytes(("id,name\n" + rows).encode("ascii") + b'31,Sticky note \x93Important\x94\n')

    def conn(path):
        return DuckDBConnector(SourceDefinition("f", "csv", "f", "duckdb", {"path": str(path)}))

    assert conn(good).test_connection()["ok"] is True
    result = conn(bad).test_connection()
    assert result["ok"] is False
    assert result["error"]
    # the form's "test connection" goes through the CSV adapter, not the connector directly
    adapter = registry.get_source_type("csv")
    assert adapter.test_connection({"path": str(good)})["ok"] is True
    assert adapter.test_connection({"path": str(bad)})["ok"] is False
