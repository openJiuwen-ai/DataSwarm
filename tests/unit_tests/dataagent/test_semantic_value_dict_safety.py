# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Value dictionaries must not bypass the profile's scalar-value boundary."""
import json
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.semantic import service
from dataswarm.knowledge.engine.semantic.adapters import metadata_adapter_for
from dataswarm.knowledge.engine.semantic.adapters.base import CollectionOptions
from dataswarm.knowledge.engine.semantic.adapters.connector import is_scalar_type
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, MetadataSnapshot, TableMeta


def snapshot(data_type="VARCHAR", source_type="duckdb"):
    column = ColumnMeta("fixture", source_type, "main", "records", "attributes", data_type=data_type)
    table = TableMeta("fixture", source_type, "main", "records", columns=[column])
    return MetadataSnapshot("snapshot", "run", DataSourceMeta("fixture", source_type, ""), tables=[table])


def test_real_duckdb_array_values_are_excluded_before_dictionary_query(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "arrays.duckdb"
    connection = duckdb.connect(str(path))
    try:
        connection.execute("CREATE TABLE records (attributes VARCHAR[], category VARCHAR)")
        connection.execute("INSERT INTO records VALUES (['token=demo-secret'], 'safe')")
    finally:
        connection.close()
    source = {"source_id": "fixture", "source_type": "duckdb", "config": {"location": str(path), "sandbox": False}}
    collector = metadata_adapter_for(source)
    try:
        collected = collector.collect(source, "run", "snapshot", CollectionOptions(schemas=(), include_profile=False))
        diagnostics = {}
        rows = service.extract_value_dict("", collected, collector=collector, diagnostics=diagnostics)
        assert [row["value_text"] for row in rows] == ["safe"]
        assert all(row["column_id"].endswith(".category") for row in rows)
        assert "demo-secret" not in json.dumps({"snapshot": collected.to_dict(), "rows": rows, "diagnostics": diagnostics})
    finally:
        collector.close()


@pytest.mark.parametrize("engine", ["duckdb", "sampled"])
@pytest.mark.parametrize("unsafe", [{"token": "demo-secret"}, ["demo-secret"], ("demo-secret",), b"demo-secret", 123])
def test_dictionary_rejects_non_text_driver_values_with_column_diagnostics(engine, unsafe):
    collector = SimpleNamespace(
        engine=engine, sql_source_type="duckdb", quote_identifier=lambda name: f'"{name}"',
        qualified_table=lambda table: '"records"',
        query=lambda *args, **kwargs: {"ok": True, "rows": [[unsafe]], "truncated": False},
        sample_table=lambda table: {"columns": ["attributes"], "rows": [[unsafe]]},
    )
    diagnostics = {}
    assert service.extract_value_dict("", snapshot(), collector=collector, diagnostics=diagnostics) == []
    assert diagnostics["status"] == "partial"
    assert diagnostics["failures"] == [{"column_id": "col:duckdb:fixture:main.records.attributes",
                                        "reason": "non_text_value", "error": "UnsupportedValueType"}]
    assert "demo-secret" not in json.dumps(diagnostics)


@pytest.mark.parametrize("data_type", ["ENUM('ARRAY','MAP')", "SET('LIST','STRUCT')"])
def test_mysql_enum_and_set_literals_remain_scalar_dictionary_values(monkeypatch, data_type):
    assert is_scalar_type("mysql", data_type)
    answers = iter([[{"n": 1}], [{"v": "ARRAY"}]])
    monkeypatch.setattr(service.db_connector, "query_dict", lambda *args, **kwargs: next(answers))
    rows = service.extract_value_dict("mysql://fixture/db", snapshot(data_type, "mysql"))
    assert [row["value_text"] for row in rows] == ["ARRAY"]


@pytest.mark.parametrize("source_type,bound", [("sqlserver", "TOP 3"), ("postgresql", "LIMIT 3"), ("duckdb", "LIMIT 3")])
def test_dictionary_applies_server_row_bound_in_each_sql_dialect(monkeypatch, source_type, bound):
    from dataswarm.knowledge.engine.access.dialect_registry import quote_ident

    monkeypatch.setenv("DATASWARM_VALUE_DICT_MAX_DISTINCT", "2")
    queries = []

    def query(sql, *, limit):
        queries.append((sql, limit))
        return {"ok": True, "rows": [["open"], ["done"]], "truncated": False}

    collector = SimpleNamespace(
        engine="duckdb" if source_type == "duckdb" else "sqlalchemy", sql_source_type=source_type,
        quote_identifier=lambda name: quote_ident(source_type, name),
        qualified_table=lambda table: quote_ident(source_type, "records"), query=query,
    )
    rows = service.extract_value_dict("", snapshot(source_type=source_type), collector=collector)
    assert len(rows) == 2 and len(queries) == 1
    assert bound in queries[0][0] and queries[0][1] == 3


@pytest.mark.parametrize("count,fetch_values", [(0, False), (3, False), (2, True)])
def test_doris_uses_cardinality_guard_without_aggregation_limit(monkeypatch, count, fetch_values):
    monkeypatch.setenv("DATASWARM_VALUE_DICT_MAX_DISTINCT", "2")
    queries = []

    def query(sql, *, limit):
        queries.append((sql, limit))
        assert "LIMIT" not in sql.upper() and "TOP" not in sql.upper()
        values = [[count]] if "COUNT(DISTINCT" in sql else [["open"], ["done"]]
        return {"ok": True, "rows": values, "truncated": False}

    collector = SimpleNamespace(
        engine="sqlalchemy", sql_source_type="doris", quote_identifier=lambda name: f'`{name}`',
        qualified_table=lambda table: "`records`", query=query,
    )
    rows = service.extract_value_dict("", snapshot(source_type="doris"), collector=collector)
    assert len(queries) == (2 if fetch_values else 1)
    assert queries[0][1] == 1
    assert len(rows) == (2 if fetch_values else 0)
