# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Declared MySQL-family database bounds apply before source I/O."""

from unittest.mock import MagicMock

import pytest

from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector as sa
from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError, QueryValidationError
from dataswarm.knowledge.engine.semantic.adapters.base import CollectionOptions
from dataswarm.knowledge.engine.semantic.adapters.mysql import MySQLMetadataAdapter


def connector(kind, database="superstore"):
    return sa.SQLAlchemyConnector(
        SourceDefinition("s", kind, "test", "sqlalchemy", {"database": database})
    )


@pytest.mark.parametrize("kind", ["mysql", "mariadb", "doris", "starrocks"])
def test_catalog_reads_only_declared_database(monkeypatch, kind):
    source = connector(kind)
    inspector = MagicMock()
    inspector.get_table_names.return_value = ["orders"]
    monkeypatch.setattr(source, "_engine", lambda: object())
    monkeypatch.setattr(sa, "inspect", lambda engine: inspector)
    catalog = source.catalog()
    assert catalog["datasets"] == [
        {"name": "orders", "schema": "superstore", "type": "table"}
    ]
    inspector.get_schema_names.assert_not_called()
    inspector.get_table_names.assert_called_once_with(schema="superstore")


@pytest.mark.parametrize("kind", ["postgresql", "sqlserver", "hologres"])
def test_child_schemas_remain_available(monkeypatch, kind):
    source = connector(kind)
    inspector = MagicMock()
    inspector.get_schema_names.return_value = ["sales", "audit"]
    inspector.get_table_names.return_value = ["orders"]
    monkeypatch.setattr(source, "_engine", lambda: object())
    monkeypatch.setattr(sa, "inspect", lambda engine: inspector)
    assert {d["schema"] for d in source.catalog()["datasets"]} == {"sales", "audit"}


@pytest.mark.parametrize("kind", ["mysql", "doris", "starrocks", "mariadb"])
@pytest.mark.parametrize("entry", ["schema", "preview", "query"])
def test_cross_database_access_rejected_before_connect(monkeypatch, kind, entry):
    source = connector(kind)
    engine = MagicMock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(source, "_engine", engine)
    with pytest.raises(ConnectorError, match="scope"):
        if entry == "query":
            source.query("SELECT * FROM dacomp_user.t04")
        else:
            getattr(source, entry)("dacomp_user.t04")
    engine.assert_not_called()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM superstore.orders JOIN dacomp_user.t04 ON 1=1",
        "WITH x AS (SELECT * FROM dacomp_user.t04) SELECT * FROM x",
        "SELECT (SELECT COUNT(*) FROM dacomp_user.t04) FROM orders",
        "SELECT * FROM orders UNION ALL SELECT * FROM dacomp_user.t04",
        "SELECT * FROM internal.dacomp_user.t04",
        "SELECT * FROM information_schema.tables",
        "SHOW DATABASES",
        "SHOW SCHEMAS",
        "SHOW PROCESSLIST",
        "SHOW TABLES FROM dacomp_user",
        "SHOW COLUMNS FROM t04 FROM dacomp_user",
        "SHOW CREATE TABLE dacomp_user.t04",
        "DESCRIBE dacomp_user.t04",
        "EXPLAIN SELECT * FROM dacomp_user.t04",
        "/*!50000 SELECT 1; */ SELECT 1",
        "SELECT * FROM orders /*!50000 UNION SELECT * FROM dacomp_user.t04 */",
    ],
)
def test_sql_scope_covers_nested_queries_and_metadata_commands(monkeypatch, sql):
    source = connector("doris")
    engine = MagicMock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(source, "_engine", engine)
    with pytest.raises(ConnectorError):
        source.query(sql)
    engine.assert_not_called()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(sales) FROM orders",
        "SELECT * FROM `superstore`.`orders`",
        "WITH x AS (SELECT * FROM superstore.orders) SELECT * FROM x",
        "SELECT 'dacomp_user.t04' AS literal",
        "SELECT @@version_comment",
        "SHOW TABLES",
        "SHOW TABLES FROM superstore",
        "SHOW COLUMNS FROM orders FROM superstore",
        "SHOW CREATE TABLE superstore.orders",
        "DESCRIBE superstore.orders",
        "EXPLAIN SELECT * FROM superstore.orders",
    ],
)
def test_in_scope_sql_still_executes(monkeypatch, sql):
    source = connector("doris")
    engine = MagicMock()
    result = engine.connect.return_value.__enter__.return_value.execute.return_value
    result.fetchmany.return_value = [(1,)]
    result.keys.return_value = ["value"]
    monkeypatch.setattr(source, "_engine", lambda: engine)
    assert source.query(sql)["rows"] == [[1]]


def test_schema_defaults_to_declared_database_and_rejects_explicit_override(
    monkeypatch,
):
    source = connector("mysql")
    inspector = MagicMock()
    inspector.get_columns.return_value = [{"name": "id", "type": "BIGINT"}]
    inspector.get_pk_constraint.return_value = {}
    monkeypatch.setattr(source, "_engine", lambda: object())
    monkeypatch.setattr(sa, "inspect", lambda engine: inspector)
    assert source.schema("orders")["schema"] == "superstore"
    inspector.get_columns.assert_called_once_with("orders", schema="superstore")
    with pytest.raises(ConnectorError, match="scope"):
        source.schema("orders", schema_name="dacomp_user")
    assert inspector.get_columns.call_count == 1
    source.schema("Order.Detail", schema_name="superstore")
    inspector.get_columns.assert_called_with("Order.Detail", schema="superstore")


def _inspector(monkeypatch, source):
    inspector = MagicMock()
    inspector.get_columns.return_value = [{"name": "id", "type": "BIGINT"}]
    inspector.get_pk_constraint.return_value = {}
    monkeypatch.setattr(source, "_engine", lambda: object())
    monkeypatch.setattr(sa, "inspect", lambda engine: inspector)
    return inspector


def test_schema_accepts_catalog_qualified_name_for_declared_database(monkeypatch):
    """``catalog.database.table`` still names a table of the declared database."""
    source = connector("doris")
    inspector = _inspector(monkeypatch, source)
    assert source.schema("internal.superstore.orders")["schema"] == "superstore"
    inspector.get_columns.assert_called_once_with("orders", schema="superstore")
    with pytest.raises(ConnectorError, match="scope"):
        source.schema("internal.dacomp_user.orders")
    assert inspector.get_columns.call_count == 1


def test_schema_accepts_database_qualified_name_for_schema_families(monkeypatch):
    """``database.schema.table`` names a schema the connection already lists."""
    source = connector("sqlserver")
    inspector = _inspector(monkeypatch, source)
    assert source.schema("sales.dbo.orders")["schema"] == "dbo"
    inspector.get_columns.assert_called_once_with("orders", schema="dbo")


def test_dataset_lookup_matches_the_last_two_parts_of_a_qualified_name():
    from dataswarm.knowledge.engine.datasource import access

    probe = MagicMock()
    probe.schema.return_value = {"columns": []}
    environment = {"sql_dialect": "mysql", "target_sql_dialect": None}
    entries = [{"dataset": "orders", "sql_schema": "superstore", "sql_identifier": "`superstore`.`orders`"}]
    for name in ("internal.superstore.orders", "superstore.orders", "orders"):
        assert access._schema(probe, environment, name, entries=entries)["dataset"] == "orders", name
    with pytest.raises(QueryValidationError):
        access._schema(probe, environment, "internal.other.orders", entries=entries)


@pytest.mark.parametrize("entry", ["catalog", "schema", "query"])
def test_missing_database_fails_closed(monkeypatch, entry):
    source = connector("mysql", "")
    engine = MagicMock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(source, "_engine", engine)
    with pytest.raises(ConnectorError, match="database is required"):
        getattr(source, entry)(
            *({"schema": ["orders"], "query": ["SELECT 1"]}.get(entry, []))
        )
    engine.assert_not_called()


@pytest.mark.parametrize("schemas", [("dacomp_user",), ("superstore", "dacomp_user")])
def test_mysql_semantic_collection_cannot_override_declared_database(
    monkeypatch, schemas
):
    from dataswarm.knowledge.engine.semantic.adapters import mysql

    query = MagicMock(side_effect=AssertionError("must not query"))
    monkeypatch.setattr(
        mysql.db_connector, "parse_db_ref", lambda ref: {"database": "superstore"}
    )
    monkeypatch.setattr(mysql.db_connector, "query_dict", query)
    with pytest.raises(ValueError, match="scope"):
        MySQLMetadataAdapter().collect(
            {
                "source_id": "s",
                "source_type": "mysql",
                "db_ref": "mysql://h/superstore",
            },
            "run",
            "snapshot",
            CollectionOptions(schemas, include_profile=False),
        )
    query.assert_not_called()


@pytest.mark.parametrize("schemas", [(), ("superstore",)])
def test_mysql_semantic_queries_are_restricted_to_declared_database(
    monkeypatch, schemas
):
    from dataswarm.knowledge.engine.semantic.adapters import mysql

    calls = []
    monkeypatch.setattr(
        mysql.db_connector, "parse_db_ref", lambda ref: {"database": "superstore"}
    )
    monkeypatch.setattr(
        mysql.db_connector,
        "query_dict",
        lambda ref, sql, limit: calls.append(sql) or [],
    )
    snapshot = MySQLMetadataAdapter().collect(
        {"source_id": "s", "source_type": "mysql", "db_ref": "mysql://h/superstore"},
        "run",
        "snapshot",
        CollectionOptions(schemas, include_profile=False),
    )
    assert len(calls) == 6 and all(
        "TABLE_SCHEMA IN ('superstore')" in sql for sql in calls
    )
    foreign_keys = next(sql for sql in calls if "KEY_COLUMN_USAGE" in sql)
    assert "REFERENCED_TABLE_SCHEMA IN ('superstore')" in foreign_keys
    assert snapshot.scope["schemas"] == ["superstore"]


def test_doris_semantic_explicit_schemas_rejected_before_catalog(monkeypatch):
    from dataswarm.knowledge.engine.semantic.adapters.connector import ConnectorMetadataAdapter
    from dataswarm.knowledge.engine.access.connectors.manager import ConnectorManager

    fake = MagicMock()
    monkeypatch.setattr(ConnectorManager, "get", lambda *args: fake)
    with pytest.raises(ValueError, match="scope"):
        ConnectorMetadataAdapter().collect(
            {
                "source_id": "s",
                "source_type": "doris",
                "config": {"database": "superstore"},
            },
            "run",
            "snapshot",
            CollectionOptions(("dacomp_user",), include_profile=False),
        )
    fake.catalog.assert_not_called()
    fake.schema.assert_not_called()


def test_mysql_semantic_ref_and_config_must_agree(monkeypatch):
    from dataswarm.knowledge.engine.semantic.adapters import mysql

    query = MagicMock()
    monkeypatch.setattr(
        mysql.db_connector, "parse_db_ref", lambda ref: {"database": "dacomp_user"}
    )
    monkeypatch.setattr(mysql.db_connector, "query_dict", query)
    with pytest.raises(ValueError, match="scope"):
        MySQLMetadataAdapter().collect(
            {
                "source_id": "s",
                "source_type": "mysql",
                "config": {"database": "superstore"},
                "db_ref": "mysql://h/dacomp_user",
            },
            "run",
            "snapshot",
            CollectionOptions((), include_profile=False),
        )
    query.assert_not_called()
