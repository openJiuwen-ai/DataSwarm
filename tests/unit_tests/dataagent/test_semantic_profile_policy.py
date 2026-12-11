# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Temporal and identifier fields retain schema without automatic observations."""

import sqlite3
from decimal import Decimal

import pytest

from dataswarm.knowledge.engine.semantic import repository
from dataswarm.knowledge.engine.semantic.adapters.base import CollectionOptions
from dataswarm.knowledge.engine.semantic.adapters.connector import ConnectorMetadataAdapter
from dataswarm.knowledge.engine.semantic.adapters.mysql import MySQLMetadataAdapter
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta
from dataswarm.knowledge.engine.access import db_connector
from tests.unit_tests.dataagent.test_semantic_connector_adapter import FakeConnector, collect, fake_adapter, source


@pytest.mark.parametrize("adapter_type", [MySQLMetadataAdapter, ConnectorMetadataAdapter])
def test_dates_and_identifiers_skip_profiles_before_column_limit(tmp_path, semantic_db, adapter_type):
    path = tmp_path / "business.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE orders (record INTEGER PRIMARY KEY, order_id INTEGER, "CustomerId" TEXT, '
                     'occurred DATE, modified DATETIME, clock TIME, amount DECIMAL, status TEXT, paid INTEGER)')
        conn.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?)", [
            (1, 10, "a", "2026-01-01", "2026-01-01 12:00:00", "12:00:00", 10, "open", 1),
            (2, 10, "a", "2026-01-01", "2026-01-01 12:00:00", "12:00:00", 30, "open", 0),
        ])
    adapter = adapter_type()
    source = {"source_id": "policy", "source_type": "sqlite", "db_ref": f"sqlite://{path}",
              "config": {"path": str(path)}}
    try:
        snapshot = adapter.collect(source, "run", "snapshot", CollectionOptions((), profile_max_columns_per_table=3))
        assert not snapshot.errors
        columns = {column.name: column for column in snapshot.tables[0].columns}
        assert columns["record"].column_key == "PRI"
        repository.save_profiles(snapshot)
        profiles = repository.read_field_profiles("policy", "snapshot", [col.node_id for col in columns.values()])
        for name in ("record", "order_id", "CustomerId", "occurred", "modified", "clock"):
            column = columns[name]
            assert column.null_ratio is None and column.distinct_count is None
            assert not column.top_k and not column.numeric_profile
            context = repository.field_context_of(profiles[column.node_id], "snapshot")
            assert context["status"] == "missing"
            assert context["profile"]["collection_status"] == "skipped"
            assert not context["observed_values"]
        assert Decimal(columns["amount"].numeric_profile["mean"]) == 20
        assert columns["status"].top_k == [{"value": "open", "count": 2}]
        assert columns["paid"].distinct_count == 2
    finally:
        if isinstance(adapter, ConnectorMetadataAdapter):
            adapter.close()


def test_native_declared_foreign_key_skips_profile_without_id_name(tmp_path):
    path = tmp_path / "foreign.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE customers (record INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE orders (buyer INTEGER REFERENCES customers(record), amount INTEGER)")
        conn.execute("INSERT INTO orders VALUES (1, 20)")
    snapshot = MySQLMetadataAdapter().collect(
        {"source_id": "foreign", "source_type": "sqlite", "db_ref": f"sqlite://{path}"},
        "run", "snapshot", CollectionOptions(()),
    )
    assert not snapshot.errors
    orders = next(table for table in snapshot.tables if table.name == "orders")
    assert orders.columns[0].distinct_count is None
    assert not orders.columns[0].numeric_profile
    assert Decimal(orders.columns[1].numeric_profile["mean"]) == 20
    assert any(join.source == ["foreign_key"] for join in snapshot.joins)


@pytest.mark.parametrize("data_type", ["DATE", "DATETIME(6)", "TIMESTAMP", "TIME", "YEAR", "UUID"])
def test_native_only_temporal_or_identifier_columns_issue_no_profile_sql(monkeypatch, data_type):
    def unexpected_query(*args, **kwargs):
        pytest.fail("excluded columns must not trigger profile SQL")

    monkeypatch.setattr(db_connector, "query_dict", unexpected_query)
    table = TableMeta("policy", "mysql", "db", "events", columns=[
        ColumnMeta("policy", "mysql", "db", "events", "value", data_type=data_type),
        ColumnMeta("policy", "mysql", "db", "events", "order_id", data_type="BIGINT"),
    ])
    result = MySQLMetadataAdapter()._profile_table("mysql://unused/db", table, CollectionOptions(()))
    assert result["profile_status"] == "skipped"
    assert all(column.null_ratio is None and not column.numeric_profile for column in table.columns)


@pytest.mark.parametrize("source_type,data_type", [
    ("postgresql", "TIMESTAMP WITH TIME ZONE"), ("postgresql", "UUID"),
    ("sqlserver", "DATETIME2(7)"), ("sqlserver", "UNIQUEIDENTIFIER"),
    ("duckdb", "DATE"), ("mongodb", "TIMESTAMP"),
])
def test_connector_only_temporal_or_identifier_columns_never_sample(monkeypatch, source_type, data_type):
    class ExcludedConnector(FakeConnector):
        def schema(self, dataset, schema_name=None):
            result = super().schema(dataset, schema_name)
            result["columns"] = [{"name": "value", "type": data_type}, {"name": "item_id", "type": "BIGINT"}]
            result["primary_key"] = []
            return result

    row = source(source_type, database="db")
    fake = ExcludedConnector([{"name": "events"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    try:
        snapshot = collect(adapter, row)
        assert not snapshot.errors
        assert not fake.queries and not fake.scans
        table = snapshot.tables[0]
        assert len(table.columns) == 2
        assert snapshot.scope["datasets"][table.node_id]["profile_status"] == "skipped"
    finally:
        adapter.close()
