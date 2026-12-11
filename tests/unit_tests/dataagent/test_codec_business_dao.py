# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Business-data routing and bounded previews for non-MySQL codecs."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access.business_data import get_dao
from dataswarm.knowledge.engine.datasource import registry, store
from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.common import workspace_context as wc


ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def isolated_context(monkeypatch, tmp_path):
    for key in ("JIUWENSWARM_WORKSPACE_ID", "JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_ORCH_DB"):
        monkeypatch.delenv(key, raising=False)
    token = wc._current_workspace_id.set(None)
    monkeypatch.setattr(dbc, "_read_config_section", lambda _: {})
    monkeypatch.setattr(dbc, "_lookup_source_credentials", lambda *args, **kwargs: {})
    monkeypatch.setenv("JIUWENSWARM_STAGED_CACHE", str(tmp_path / "staged-cache"))
    yield
    wc.reset(token)


@pytest.mark.parametrize("ref,expected", [
    ("sqlite://fixture.db", "sqlite"),
    ("mysql://localhost:3306/db", "doris"),
    ("doris://localhost:9030/db", "doris"),
    ("duckdb://fixture.csv?source_type=csv&table_name=orders", "duckdb"),
    ("duckdb://fixture.parquet?source_type=parquet&table_name=orders", "duckdb"),
    ("duckdb://s3%3A%2F%2Fbucket%2Ford?source_type=s3&table_name=orders", "duckdb"),
    ("duckdb://sftp%3A%2F%2Fh%3A22%2F%2A.csv?source_type=ftp&table_name=orders", "codec"),
    ("duckdb://webhdfs%3A%2F%2Fh%3A9870%2F%2A.csv?source_type=hdfs&table_name=orders", "codec"),
    ("postgresql://localhost:5432/db", "codec"),
    ("hologres://localhost:80/db", "codec"),
    ("sqlserver://localhost:1433/db", "codec"),
    ("mongodb://localhost:27017/db", "codec"),
    ("redis://localhost:6379/0", "codec"),
    ("hbase://localhost:9090", "codec"),
    ("ddl://0123456789abcdef", "codec"),
])
def test_factory_routes_by_execution_capability(ref, expected):
    assert get_dao(db_ref=ref).dao_type == expected


def test_factory_requires_explicit_ref(monkeypatch):
    monkeypatch.setattr(dbc, "default_db_ref", lambda: pytest.fail("default business ref read"))
    with pytest.raises(ValueError, match="source_id is required"):
        get_dao()


def test_unsupported_reference_is_not_silently_treated_as_mysql():
    with pytest.raises(ValueError):
        get_dao(db_ref="unknown://host/database")


def metadata_only(monkeypatch, names):
    monkeypatch.setattr(dbc, "tables", lambda ref: {"tables": names})
    metadata = {"columns": [{"name": "id", "type": "BIGINT", "null": False,
                              "pk": True, "comment": "业务主键", "default": "7"}],
                "comment": "订单"}
    monkeypatch.setattr(dbc, "schema", lambda ref, table: metadata)
    for endpoint in ("query", "list_indexes", "show_create_table", "batch_stats"):
        monkeypatch.setattr(
            dbc,
            endpoint,
            lambda *a, **k: pytest.fail("metadata browsing must not query/count or call optional endpoints"),
        )
    return metadata


@pytest.mark.parametrize("ref,name", [
    ("postgresql://localhost:5432/business", "business"),
    ("redis://localhost:6379/0", "0"),
])
def test_metadata_browsing_never_queries_rows_and_preserves_schema(monkeypatch, ref, name):
    metadata = metadata_only(monkeypatch, ["orders"])
    dao = get_dao(db_ref=ref)
    assert dao.list_databases()[0] == {"name": name, "path": "", "type": ref.split(":", 1)[0],
                                        "size_bytes": None, "table_count": 1}
    assert dao.list_tables(name)[0]["row_count"] is None
    detail = dao.get_table_detail(name, "orders")
    assert detail["row_count"] is None
    assert detail["columns"][0] == {**metadata["columns"][0], "nullable": False,
                                     "primary_key": True, "default_value": "7"}
    assert detail["comment"] == "订单"
    assert detail["preview_supported"] is True
    assert not any(detail[key] for key in ("ddl_supported", "indexes_supported", "foreign_keys_supported"))


def test_optional_metadata_is_preserved_when_schema_supplies_it(monkeypatch):
    metadata = metadata_only(monkeypatch, ["orders"])
    metadata.update(ddl="CREATE TABLE orders (id BIGINT)", indexes=[{"name": "pk", "columns": ["id"]}], foreign_keys=[])
    detail = get_dao(db_ref="postgresql://localhost/db").get_table_detail("db", "orders")
    assert all(detail[key] for key in ("ddl_supported", "indexes_supported", "foreign_keys_supported"))
    assert detail["ddl"] == metadata["ddl"] and detail["indexes"] == metadata["indexes"]


@pytest.mark.parametrize("ref,table,expected", [
    ("postgresql://localhost/db", 'odd"name', 'SELECT * FROM "odd""name" LIMIT 6'),
    ("hologres://localhost/db", "orders", 'SELECT * FROM "orders" LIMIT 6'),
    ("postgresql://localhost/db", 'chinook."Album"', 'SELECT * FROM "chinook"."Album" LIMIT 6'),
    ("hologres://localhost/db", 'sales.orders', 'SELECT * FROM "sales"."orders" LIMIT 6'),
    ("sqlserver://localhost/db", "[sales].[a]]b]", 'SELECT TOP (6) * FROM [sales].[a]]b]'),
    ("redis://localhost/0", "orders.history", 'SELECT * FROM "orders.history" LIMIT 6'),
])
def test_preview_is_one_bounded_dialect_query_without_params(monkeypatch, ref, table, expected):
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": [table]})
    calls = []
    result = {"columns": ["id"], "rows": [[n] for n in range(6)], "row_count": 6,
              "truncated": False, "elapsed_ms": 3, "materialize_truncated": [table],
              "materialize_limit": 6}

    def query(*args, **kwargs):
        calls.append((args, kwargs))
        return result

    monkeypatch.setattr(dbc, "query", query)
    preview = get_dao(db_ref=ref).preview_table("db", table, limit=3, offset=2)
    assert calls == [((ref, expected), {"limit": 6})]
    assert preview["rows"] == [[2], [3], [4]] and preview["row_count"] == 3
    assert preview["total"] is None and preview["has_more"] is True
    assert preview["truncated"] is True and preview["window_truncated"] is False
    for key in ("materialize_truncated", "materialize_limit"):
        assert preview[key] == result[key]


@pytest.mark.parametrize(
    "limit,offset", [(0, 0), (1001, 0), (10, -1), (10, 9991), ("1; DROP TABLE t", 0), (True, 0), (1.5, 0)]
)
def test_invalid_preview_bounds_fail_before_io(monkeypatch, limit, offset):
    monkeypatch.setattr(dbc, "tables", lambda _: pytest.fail("no I/O for invalid bounds"))
    with pytest.raises(ValueError, match="preview"):
        get_dao(db_ref="redis://localhost/0").preview_table("db", "orders", limit, offset)


def test_catalog_membership_is_checked_before_query(monkeypatch):
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": ["orders"]})
    monkeypatch.setattr(dbc, "query", lambda *a, **k: pytest.fail("unregistered table must not query"))
    dao = get_dao(db_ref="postgresql://localhost/db")
    with pytest.raises(LookupError):
        dao.preview_table("db", "orders; DROP TABLE orders")
    with pytest.raises(LookupError):
        dao.get_table_detail("db", "other.orders")


def test_last_preview_window_does_not_claim_a_complete_total(monkeypatch):
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": ["orders"]})
    seen = []

    def query(ref, sql, *, limit):
        seen.append((sql, limit))
        return {"columns": ["id"], "rows": [[n] for n in range(10_000)], "truncated": False}

    monkeypatch.setattr(dbc, "query", query)
    result = get_dao(db_ref="postgresql://localhost/db").preview_table("db", "orders", 10, 9990)
    assert seen == [('SELECT * FROM "orders" LIMIT 10000', 10000)]
    assert len(result["rows"]) == 10 and result["rows"][0] == [9990]
    assert result["total"] is None and result["has_more"] is False
    assert result["window_truncated"] is True and result["truncated"] is True


@pytest.fixture
def source_registry(monkeypatch, tmp_path):
    ref = f"sqlite://{tmp_path / 'metadata.db'}"
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", ref)
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(ROOT / "deploy" / "schema"))
    yield
    dbc._invalidate(ref, read_only=False)
    dbc._invalidate(ref, read_only=True)
    store._initialized_refs.discard(ref)


def save_source(kind, config):
    ref = registry.get_source_type(kind).build_ref(config)
    store.insert_source("dao-fixture", kind, "DAO fixture", config, ref)
    return ref


def test_real_saved_ddl_browses_metadata_and_rejects_preview(source_registry, monkeypatch):
    ref = save_source(
        "ddl",
        {
            "ddl_text": "CREATE TABLE orders (id BIGINT PRIMARY KEY, amount DECIMAL(12,2) NOT NULL);",
            "dialect": "postgresql",
        },
    )
    monkeypatch.setattr(dbc, "query", lambda *a, **k: pytest.fail("DDL metadata must not execute SQL"))
    dao = get_dao(db_ref=ref)
    assert dao.list_databases()[0]["name"] == "ddl"
    assert dao.list_tables("ddl")[0]["name"] == "orders"
    detail = dao.get_table_detail("ddl", "orders")
    assert detail["columns"][0]["primary_key"] is True
    assert detail["columns"][1]["nullable"] is False
    assert detail["preview_supported"] is False
    with pytest.raises(ValueError, match="metadata-only"):
        dao.preview_table("ddl", "orders")


@pytest.fixture
def ftp_endpoint(tmp_path):
    pytest.importorskip("pyftpdlib")
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer

    root = tmp_path / "remote"
    root.mkdir()
    (root / "orders.csv").write_text("id,amount\n1,12.5\n2,20.0\n3,40.0\n", encoding="utf-8")
    authorizer = DummyAuthorizer()
    authorizer.add_user("dao-test", "local-only", str(root), perm="elr")

    class Handler(FTPHandler):
        pass

    Handler.authorizer = authorizer
    server = FTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={"timeout": 0.05, "handle_exit": False}, daemon=True)
    worker.start()
    try:
        yield server.socket.getsockname()[1]
    finally:
        server.close_all()
        worker.join(5)
        assert not worker.is_alive()


def test_real_saved_ftp_dao_metadata_and_paged_preview(source_registry, ftp_endpoint, monkeypatch):
    config = {"protocol": "ftp", "host": "127.0.0.1", "port": ftp_endpoint,
              "user": "dao-test", "password": "local-only", "path": "/*.csv",
              "format": "csv", "table_name": "orders"}
    ref = save_source("ftp", config)
    dao = get_dao(db_ref=ref)
    real_query = dbc.query
    monkeypatch.setattr(dbc, "query", lambda *a, **k: pytest.fail("metadata must not COUNT"))
    assert dao.list_databases()[0]["name"] == "orders"
    assert dao.list_tables("orders")[0]["row_count"] is None
    detail = dao.get_table_detail("orders", "orders")
    assert [c["name"] for c in detail["columns"]] == ["id", "amount"]
    assert detail["row_count"] is None and detail["preview_supported"] is True
    monkeypatch.setattr(dbc, "query", real_query)
    first = dao.preview_table("orders", "orders", 1, 0)
    assert first["rows"] == [[1, 12.5]] and first["has_more"] is True
    last = dao.preview_table("orders", "orders", 2, 1)
    assert last["rows"] == [[2, 20.0], [3, 40.0]]
    assert last["has_more"] is False and last["total"] is None


# --------------------------------------------------------------------------
# 带 schema 的目录：裸表名按目录条目解析（DuckDB 原生库多 schema）
# --------------------------------------------------------------------------
DUCKDB_NATIVE = "duckdb://stockindex.duckdb?source_type=duckdb"


def test_bare_table_name_resolves_against_qualified_catalog(monkeypatch):
    names = ['"main"."index_trade"', '"indextrade_database"."index_info"']
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": names})
    seen = []

    def schema(ref, table):
        seen.append(table)
        return {"columns": [{"name": "ts_code", "type": "VARCHAR"}]}

    monkeypatch.setattr(dbc, "schema", schema)
    detail = get_dao(db_ref=DUCKDB_NATIVE).get_table_detail("stockindex.duckdb", "index_info")
    assert detail["name"] == '"indextrade_database"."index_info"'
    assert seen == ['"indextrade_database"."index_info"']


def test_sqlserver_bare_name_prefers_dbo_schema(monkeypatch):
    """T-SQL 裸名落到用户默认 schema（dbo）：同名的 [dbo]/[sales] 不该误报歧义。"""
    names = ["[dbo].[orders]", "[sales].[orders]"]
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": names})
    monkeypatch.setattr(dbc, "schema", lambda ref, table: {"columns": []})
    detail = get_dao(db_ref="sqlserver://localhost:1433/business").get_table_detail("business", "orders")
    assert detail["name"] == "[dbo].[orders]"


def test_bare_table_name_prefers_main_like_duckdb_search_path(monkeypatch):
    """main 与业务 schema 双暴露同一张表时，裸名按 DuckDB 默认 search_path 落到 main。"""
    names = ['"main"."index_trade"', '"indextrade_database"."index_trade"']
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": names})
    monkeypatch.setattr(dbc, "schema", lambda ref, table: {"columns": []})
    detail = get_dao(db_ref=DUCKDB_NATIVE).get_table_detail("stockindex.duckdb", "index_trade")
    assert detail["name"] == '"main"."index_trade"'


def test_ambiguous_bare_table_name_outside_main_lists_candidates(monkeypatch):
    names = ['"warehouse"."metrics"', '"reporting"."metrics"']
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": names})
    monkeypatch.setattr(dbc, "schema", lambda *a, **k: pytest.fail("ambiguous name must not resolve"))
    dao = get_dao(db_ref=DUCKDB_NATIVE)
    with pytest.raises(LookupError, match="ambiguous across schemas") as exc:
        dao.get_table_detail("stockindex.duckdb", "metrics")
    assert '"reporting"."metrics"' in str(exc.value)


def test_preview_of_bare_name_uses_canonical_qualified_name(monkeypatch):
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": ['"indextrade_database"."index_info"']})
    calls = []

    def query(ref, sql, **kwargs):
        calls.append(sql)
        return {"columns": ["ts_code"], "rows": [["000001"]], "truncated": False}

    monkeypatch.setattr(dbc, "query", query)
    preview = get_dao(db_ref=DUCKDB_NATIVE).preview_table("stockindex.duckdb", "index_info", limit=1)
    assert calls == ['SELECT * FROM "indextrade_database"."index_info" LIMIT 2']
    assert preview["rows"] == [["000001"]]


def test_missing_table_name_is_reported_as_not_found(monkeypatch):
    monkeypatch.setattr(dbc, "tables", lambda _: {"tables": ['"main"."index_trade"']})
    with pytest.raises(LookupError, match="not found"):
        get_dao(db_ref=DUCKDB_NATIVE).get_table_detail("stockindex.duckdb", "index_info")
