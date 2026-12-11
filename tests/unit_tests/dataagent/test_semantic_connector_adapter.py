# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Connector metadata collection needs no live services or model calls."""

from __future__ import annotations

import json
import sqlite3

import pytest

from dataswarm.knowledge.engine.access.connectors.base import build_catalog, build_schema
from dataswarm.knowledge.engine.semantic.adapters import metadata_adapter_for
from dataswarm.knowledge.engine.semantic.adapters.base import CollectionOptions
from dataswarm.knowledge.engine.semantic.adapters.connector import ConnectorMetadataAdapter
from dataswarm.knowledge.engine.semantic.adapters.mysql import MySQLMetadataAdapter
from dataswarm.knowledge.engine.semantic.fingerprint import diff_snapshots
from dataswarm.knowledge.engine.semantic.graph import build_projection
from dataswarm.knowledge.engine.semantic.model import MetadataSnapshot


def source(source_type="postgresql", **config):
    return {"source_id": "fixture", "source_type": source_type, "config": config, "config_version": 3}


def collect(adapter, row, *, profile=True, schemas=(), sample_rows=10000):
    return adapter.collect(
        row,
        "run",
        "snapshot",
        CollectionOptions(schemas=schemas, include_profile=profile, profile_sample_rows=sample_rows),
    )


class FakeConnector:
    def __init__(self, datasets=None):
        self.datasets = datasets if datasets is not None else [{"name": "orders", "schema": "public"}]
        self.schema_calls = []
        self.queries = []
        self.scans = []
        self.closed = False

    def catalog(self):
        return build_catalog(source_id="fixture", engine="ignored_delegate_engine", datasets=self.datasets)

    def schema(self, dataset, schema_name=None):
        self.schema_calls.append((dataset, schema_name))
        return build_schema(
            source_id="fixture",
            dataset=dataset,
            schema_name=schema_name,
            columns=[
                {"name": "order_id", "type": "BIGINT", "pk": True, "nullable": False},
                {"name": "status", "type": "VARCHAR", "comment": "业务状态"},
                {"name": "phone", "type": "VARCHAR", "default": "sensitive-default"},
            ],
        )

    def preview(self, dataset, limit=100):
        raise AssertionError("preview must not fetch sensitive columns")

    def query(self, sql, params=None, limit=100):
        self.queries.append((sql, limit))
        return {"ok": True, "columns": ["order_id", "status"], "rows": [[1, "open"], [2, "open"]], "truncated": False}

    def scan(self, dataset, filters=None, projection=None, limit=100):
        self.scans.append((dataset, projection, limit))
        return {
            "ok": True,
            "columns": ["order_id", "status", "phone"],
            "rows": [[1, "open", "must-not-persist"], [2, "open", "must-not-persist"], [3, "done", "must-not-persist"]],
        }

    def infer_schema(self, dataset, sample=1000):
        return {
            "sampled": 2,
            "columns": [{"name": "status", "presence": 0.5, "observed_types": ["VARCHAR", "BIGINT"]}],
            "drift_fields": [{"name": "status", "observed_types": ["VARCHAR", "BIGINT"]}],
        }

    def close(self):
        self.closed = True


def fake_adapter(monkeypatch, row, fake):
    from dataswarm.knowledge.engine.semantic.adapters import connector as module

    def get(manager, source_id):
        assert manager._source_loader(source_id) == row
        assert manager._source_loader("unauthorized-other-source") is None
        return fake

    monkeypatch.setattr(module.ConnectorManager, "get", get)
    return ConnectorMetadataAdapter()


@pytest.mark.parametrize(
    "source_type,engine",
    [
        ("doris", "sqlalchemy"),
        ("postgresql", "sqlalchemy"),
        ("hologres", "sqlalchemy"),
        ("sqlserver", "sqlalchemy"),
        ("csv", "duckdb"),
        ("parquet", "duckdb"),
        ("json", "duckdb"),
        ("excel", "duckdb"),
        ("s3", "duckdb"),
        ("oss", "duckdb"),
        ("duckdb", "duckdb"),
        ("mongodb", "sampled"),
        ("redis", "sampled"),
        ("hbase", "sampled"),
        ("ftp", "staged"),
        ("hdfs", "staged"),
        ("ddl", "schema_only"),
    ],
)
def test_factory_routes_registered_engines_without_connecting(source_type, engine):
    adapter = metadata_adapter_for(source(source_type))
    assert isinstance(adapter, ConnectorMetadataAdapter)
    assert adapter.connector is None


def test_factory_preserves_mysql_adapter():
    assert isinstance(metadata_adapter_for(source("mysql")), MySQLMetadataAdapter)


def test_factory_does_not_enable_unknown_sources():
    with pytest.raises(ValueError):
        metadata_adapter_for(source("unknown_source"))


def test_factory_rejects_mismatched_engine():
    with pytest.raises(ValueError, match="engine"):
        metadata_adapter_for({**source("csv"), "engine": "sampled"})


def test_physical_schemas_ids_profiles_and_sensitive_projection(monkeypatch):
    row = source(database="catalog_name", password="do-not-store", user="private-user")
    fake = FakeConnector([{"name": "orders", "schema": "sales"}, {"name": "orders", "schema": "audit"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row)
    assert fake.schema_calls == [("orders", "audit"), ("orders", "sales")]
    assert {table.database for table in snapshot.tables} == {"audit", "sales"}
    assert {table.node_id for table in snapshot.tables} == {
        "tbl:postgresql:fixture:audit.orders",
        "tbl:postgresql:fixture:sales.orders",
    }
    assert all(table.row_count == 2 and not table.row_count_estimated for table in snapshot.tables)
    assert all(column.fingerprint for table in snapshot.tables for column in table.columns)
    assert all("phone" not in query for query, _ in fake.queries)
    assert snapshot.joins and snapshot.joins[0].left_column_id.startswith("col:postgresql:")
    phone = snapshot.tables[0].columns[-1]
    assert phone.is_sensitive and phone.top_k == [] and phone.default_value is None
    assert snapshot.tables[0].columns[1].top_k == [{"value": "open", "count": 2}]
    serialized = json.dumps(snapshot.to_dict())
    assert (
        "do-not-store" not in serialized and "private-user" not in serialized and "sensitive-default" not in serialized
    )
    restored = MetadataSnapshot.from_dict(snapshot.to_dict())
    assert restored.object_map() == snapshot.object_map()
    projection = build_projection(restored)
    assert len(projection.nodes) >= 11
    adapter.close()
    assert fake.closed


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("postgresql", '"Sales East"."Order.Detail"'),
        ("sqlserver", "[Sales East].[Order.Detail]"),
        ("doris", "`Sales East`.`Order.Detail`"),
    ],
)
def test_quoted_identifiers_and_dialect_bounds(monkeypatch, kind, expected):
    # Doris schemas are databases; PG/SQL Server schemas are inside a database.
    row = source(kind, database="Sales East" if kind == "doris" else "actual_database")
    fake = FakeConnector([{"name": "Order.Detail", "schema": "Sales East"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    table = collect(adapter, row, sample_rows=17).tables[0]
    assert adapter.qualified_table(table) == expected
    query, limit = fake.queries[0]
    assert expected in query and limit == 17
    assert "TOP 18" in query if kind == "sqlserver" else "LIMIT 18" in query
    adapter.close()


@pytest.mark.parametrize("kind", ["postgresql", "sqlserver", "hologres"])
@pytest.mark.parametrize("schemas", [(), ("sales",)])
def test_database_does_not_filter_child_schemas(monkeypatch, kind, schemas):
    row = source(kind, database="business_catalog")
    fake = FakeConnector([{"name": "orders", "schema": "sales"}, {"name": "orders", "schema": "audit"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row, profile=False, schemas=schemas)
    expected = set(schemas) if schemas else {"sales", "audit"}
    assert {table.database for table in snapshot.tables} == expected
    assert {schema for _, schema in fake.schema_calls} == expected
    # Recollection must keep the same objects rather than publish a deletion diff.
    adapter.close()
    repeated = collect(adapter, row, profile=False, schemas=schemas)
    assert repeated.object_map() == snapshot.object_map()
    adapter.close()


@pytest.mark.parametrize("kind", ["mysql", "doris", "starrocks"])
def test_mysql_family_catalog_excludes_sibling_databases(monkeypatch, kind):
    row = source(kind, database="business")
    fake = FakeConnector(
        [{"name": "orders", "schema": "business"}, {"name": "private_orders", "schema": "other_business"}]
    )
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row, profile=False)
    assert [(table.database, table.name) for table in snapshot.tables] == [("business", "orders")]
    assert fake.schema_calls == [("orders", "business")]
    adapter.close()


def test_sampled_profiles_are_bounded_cached_and_never_claim_full_counts(monkeypatch):
    row = source("mongodb", database="analytics", sample_size=25, materialize_limit=50)
    fake = FakeConnector([{"name": "events", "schema": None, "type": "collection"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row, sample_rows=2)
    table = snapshot.tables[0]
    sample = adapter.sample_table(table, limit=10000)
    assert fake.schema_calls == [("events", None)]
    assert fake.scans == [("events", ["status"], 3)]
    assert fake.queries == []
    assert sample["rows"] == [["open"], ["open"]]
    assert sample["truncated"] is True and sample["effective_limit"] == 2
    assert table.row_count is None and table.row_count_estimated
    assert snapshot.scope["population_scope"] == "bounded_sample"
    assert snapshot.scope["metadata_scope"] == "sampled_schema"
    assert snapshot.scope["schema_sample_limit"] == 25
    assert snapshot.scope["datasets"][table.node_id]["sql_schema"] is None
    assert snapshot.scope["datasets"][table.node_id]["schema_sampled"] == 2
    assert snapshot.scope["datasets"][table.node_id]["schema_columns"][0]["presence"] == 0.5
    assert snapshot.scope["datasets"][table.node_id]["schema_drift_fields"][0]["observed_types"] == [
        "VARCHAR",
        "BIGINT",
    ]
    assert "must-not-persist" not in json.dumps(snapshot.to_dict())
    assert adapter.qualified_table(table) == '"events"'
    adapter.close()


def test_staged_source_uses_duckdb_without_logical_schema_and_marks_scope(monkeypatch):
    row = source("ftp", database="logical_namespace")
    fake = FakeConnector([{"name": "data", "schema": None, "format": "parquet"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row)
    table = snapshot.tables[0]
    assert table.database == "logical_namespace"
    assert adapter.qualified_table(table) == '"data"'
    assert snapshot.scope["engine"] == "staged"
    assert snapshot.scope["population_scope"] == "staged_files"
    assert table.row_count is None
    adapter.close()


def test_sampled_sampling_respects_configured_materialization_cap(monkeypatch):
    row = source("mongodb", database="analytics", materialize_limit=1)
    fake = FakeConnector([{"name": "events", "schema": None, "type": "collection"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row, sample_rows=100000)
    assert snapshot.scope["profile"]["requested_limit"] == 100000
    assert snapshot.scope["profile"]["effective_limit"] == 1
    assert fake.scans[0][-1] == 2
    assert adapter.sample_table(snapshot.tables[0], limit=100000)["row_count"] == 1
    adapter.close()


def test_sampled_connector_reuses_schema_sample_and_records_type_drift(monkeypatch):
    from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
    from dataswarm.knowledge.engine.access.connectors.sampled_connector import SampledStore, SampledStoreConnector

    class FixtureStore(SampledStore):
        calls = 0
        closed = False

        def list_datasets(self):
            return ["events"]

        def sample(self, dataset, size):
            self.calls += 1
            return [
                {"region": "east", "status": "open", "contact": {"email": "hidden@example.com"}},
                {"region": 2, "status": "done"},
            ]

        def scan(self, dataset, filters, projection, limit):
            assert "contact.email" not in projection
            assert "region" not in projection
            return [
                {"region": "east", "status": "open", "contact": {"email": "hidden@example.com"}},
                {"region": 2, "status": "done"},
            ][:limit]

        def close(self):
            self.closed = True

    row = source("mongodb", database="fixture_db", sample_size=2)
    fixture_store = FixtureStore()
    connector = SampledStoreConnector(SourceDefinition("fixture", "mongodb", "fixture", "sampled", row["config"]))
    connector._store = fixture_store
    adapter = fake_adapter(monkeypatch, row, connector)
    try:
        snapshot = collect(adapter, row)
        table = snapshot.tables[0]
        inference = snapshot.scope["datasets"][table.node_id]
        assert fixture_store.calls == 1
        assert inference["schema_sampled"] == 2
        assert inference["schema_drift_fields"] == [{"name": "region", "observed_types": ["BIGINT", "VARCHAR"]}]
        assert "hidden@example.com" not in json.dumps(snapshot.to_dict())
        assert adapter.sample_table(table)["columns"] == ["status"]
    finally:
        adapter.close()
    assert fixture_store.closed


def test_primary_key_and_partition_name_are_not_physical_index_or_partition_evidence(monkeypatch):
    row = source()
    fake = FakeConnector()
    original_schema = fake.schema

    def schema(*args, **kwargs):
        metadata = original_schema(*args, **kwargs)
        metadata["columns"].append({"name": "dt", "type": "DATE"})
        metadata["partition_key"] = "dt"
        return metadata

    fake.schema = schema
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row, profile=False)
    table = snapshot.tables[0]
    assert table.columns[0].column_key == "PRI"
    assert table.columns[0].is_indexed is False
    assert table.partition_key == "" and table.partition_type == ""
    evidence = snapshot.scope["datasets"][table.node_id]
    assert evidence["index_metadata"] == "not_collected"
    assert evidence["partition_key_candidate"] == "dt"
    assert evidence["partition_candidate_evidence"] == "column_name_heuristic"
    adapter.close()


def test_explicit_index_and_partition_evidence_is_preserved(monkeypatch):
    row = source()
    fake = FakeConnector()
    original_schema = fake.schema

    def schema(*args, **kwargs):
        metadata = original_schema(*args, **kwargs)
        metadata["columns"][0]["is_indexed"] = True
        metadata.update(partition_key="order_id", partition_type="RANGE")
        return metadata

    fake.schema = schema
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row, profile=False)
    assert snapshot.tables[0].columns[0].is_indexed
    assert snapshot.tables[0].partition_key == "order_id"
    assert snapshot.tables[0].partition_type == "RANGE"
    assert snapshot.scope["datasets"][snapshot.tables[0].node_id]["index_metadata"] == "explicit_column_flags"
    adapter.close()


def test_structured_and_unknown_values_never_enter_samples_or_persisted_profiles(monkeypatch):
    row = source()
    fake = FakeConnector()
    original_schema = fake.schema

    def schema(*args, **kwargs):
        metadata = original_schema(*args, **kwargs)
        metadata["columns"].extend(
            [
                {"name": "payload", "type": "JSONB", "default": {"password": "nested-secret"}},
                {"name": "entries", "type": "VARCHAR[]"},
                {"name": "bytes", "type": "BYTEA"},
                {"name": "unknown", "type": "NEW_TYPE"},
                {"name": "wrong_scalar", "type": "VARCHAR"},
            ]
        )
        return metadata

    def query(sql, params=None, limit=100):
        assert all(f'"{name}"' not in sql for name in ["payload", "entries", "bytes", "unknown"])
        return {
            "ok": True,
            "columns": ["order_id", "status", "payload", "wrong_scalar"],
            "rows": [[1, "open", {"password": "nested-secret"}, {"token": "driver-lie"}]],
            "truncated": False,
        }

    fake.schema, fake.query = schema, query
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row)
    sample = adapter.sample_table(snapshot.tables[0])
    assert sample["columns"] == ["status"]
    serialized = json.dumps({"snapshot": snapshot.to_dict(), "sample": sample})
    assert "nested-secret" not in serialized and "driver-lie" not in serialized
    assert snapshot.tables[0].columns[-1].top_k == []
    adapter.close()


def test_schema_filter_and_exclusions_are_applied_before_schema_reads(monkeypatch):
    row = source()
    fake = FakeConnector(
        [
            {"name": "orders", "schema": "public"},
            {"name": "tmp_work", "schema": "public"},
            {"name": "orders", "schema": "other"},
        ]
    )
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row, profile=False, schemas=("public",))
    assert fake.schema_calls == [("orders", "public")]
    assert snapshot.tables[0].row_count is None and not fake.queries
    adapter.close()


def test_missing_requested_schema_fails_instead_of_publishing_empty_snapshot(monkeypatch):
    row = source()
    adapter = fake_adapter(monkeypatch, row, FakeConnector())
    with pytest.raises(ValueError, match="absent"):
        collect(adapter, row, schemas=("database-is-not-a-schema",))
    adapter.close()


def test_dotted_id_collisions_fail_before_overwriting_graph_nodes(monkeypatch):
    row = source()
    fake = FakeConnector([{"name": "b.c", "schema": "a"}, {"name": "c", "schema": "a.b"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    with pytest.raises(ValueError, match="identities"):
        collect(adapter, row, profile=False)
    adapter.close()


def test_profile_failures_are_visible_without_leaking_driver_details(monkeypatch):
    row = source()
    fake = FakeConnector()

    def broken(*args, **kwargs):
        raise RuntimeError("postgresql://private-user:secret-password@host/customer-record")

    fake.query = broken
    adapter = fake_adapter(monkeypatch, row, fake)
    snapshot = collect(adapter, row)
    assert snapshot.errors[0]["stage"] == "profile"
    assert snapshot.scope["datasets"][snapshot.tables[0].node_id]["profile_status"] == "failed"
    assert "secret-password" not in json.dumps(snapshot.to_dict())
    adapter.close()


def test_actual_sqlite_collection_is_read_only_and_ids_are_stable(tmp_path):
    path = tmp_path / "sample.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE "orders" (order_id INTEGER PRIMARY KEY, status TEXT, api_key TEXT)')
        connection.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(1, "open", "hidden"), (2, None, "hidden")])
    row = source("sqlite", path=str(path))
    adapter = ConnectorMetadataAdapter()
    try:
        first = collect(adapter, row)
        assert first.tables[0].database == "main"
        assert first.tables[0].columns[0].column_key == "PRI"
        assert first.tables[0].columns[1].null_ratio == 0.5
        assert "hidden" not in json.dumps(first.to_dict())
    finally:
        adapter.close()
    second_adapter = ConnectorMetadataAdapter()
    try:
        second = collect(second_adapter, row)
        assert diff_snapshots(first, second) == []
    finally:
        second_adapter.close()


def test_near_unique_columns_skip_value_dictionary(monkeypatch):
    """样本量足够时近唯一列跳过 top_k（与 mysql 通路同口径），码值列保留。"""

    class UniqueSampleConnector(FakeConnector):
        def schema(self, dataset, schema_name=None):
            metadata = super().schema(dataset, schema_name)
            metadata["columns"][0].update(name="reference", pk=False)
            metadata["primary_key"] = []
            return metadata

        def query(self, sql, params=None, limit=100):
            self.queries.append((sql, limit))
            return {
                "ok": True,
                "columns": ["reference", "status"],
                "rows": [[index, "open" if index % 2 else "done"] for index in range(1, 13)],
                "truncated": False,
            }

    row = source("postgresql", database="default")
    adapter = fake_adapter(monkeypatch, row, UniqueSampleConnector([{"name": "orders", "schema": "public"}]))
    try:
        snapshot = collect(adapter, row)
        table = snapshot.tables[0]
        by_name = {column.name: column for column in table.columns}
        assert by_name["reference"].distinct_count == 12
        assert not by_name["reference"].top_k
        assert by_name["status"].distinct_count == 2
        assert by_name["status"].top_k
    finally:
        adapter.close()


@pytest.mark.parametrize("file_format", ["csv", "json", "parquet"])
def test_actual_duckdb_file_formats(tmp_path, file_format):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / f"input.{file_format}"
    if file_format == "csv":
        path.write_text("order_id,status,password\n1,open,hidden\n2,done,hidden\n", encoding="utf-8")
    elif file_format == "json":
        path.write_text(
            json.dumps(
                [
                    {"order_id": 1, "status": "open", "password": "hidden"},
                    {"order_id": 2, "status": "done", "password": "hidden"},
                ]
            ),
            encoding="utf-8",
        )
    else:
        connection = duckdb.connect(":memory:")
        try:
            connection.execute(
                "COPY (SELECT 1 AS order_id, 'open' AS status, 'hidden' AS password) TO ? (FORMAT PARQUET)", [str(path)]
            )
        finally:
            connection.close()
    row = source(file_format, location=str(path), sandbox=False, table_name="orders")
    adapter = metadata_adapter_for(row)
    try:
        snapshot = collect(adapter, row)
        table = snapshot.tables[0]
        assert table.database == "default"
        assert table.columns[0].name == "order_id"
        assert table.columns[1].top_k
        assert table.columns[-1].is_sensitive
        assert snapshot.scope["datasets"][table.node_id]["sql_schema"] is None
        assert "hidden" not in json.dumps(snapshot.to_dict())
    finally:
        adapter.close()


def test_actual_native_duckdb_preserves_schemas_and_views(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "native.duckdb"
    connection = duckdb.connect(str(path))
    try:
        connection.execute("CREATE SCHEMA sales")
        connection.execute("CREATE SCHEMA audit")
        connection.execute("CREATE TABLE sales.orders (order_id INTEGER PRIMARY KEY, status VARCHAR)")
        connection.execute("INSERT INTO sales.orders VALUES (1, 'open')")
        connection.execute("CREATE TABLE audit.orders (order_id INTEGER, status VARCHAR)")
        connection.execute("CREATE VIEW sales.active_orders AS SELECT * FROM sales.orders")
    finally:
        connection.close()
    row = source("duckdb", location=str(path), sandbox=False)
    adapter = metadata_adapter_for(row)
    try:
        snapshot = collect(adapter, row)
        assert {table.fqn for table in snapshot.tables} == {"sales.orders", "audit.orders", "sales.active_orders"}
        view = next(table for table in snapshot.tables if table.table_type == "VIEW")
        assert view.node_id.startswith("view:duckdb:") and view.view_definition
        assert view.row_count == 1
    finally:
        adapter.close()


def test_actual_ddl_metadata_only_without_data_queries():
    row = source(
        "ddl",
        ddl_text="CREATE TABLE sales.orders (id BIGINT PRIMARY KEY, status VARCHAR(20)); "
        "CREATE TABLE audit.orders (id BIGINT PRIMARY KEY, phone VARCHAR(20));",
        dialect="postgres",
    )
    adapter = metadata_adapter_for(row)
    try:
        snapshot = collect(adapter, row)
        assert {table.fqn for table in snapshot.tables} == {"sales.orders", "audit.orders"}
        assert snapshot.scope["population_scope"] == "metadata_only"
        assert snapshot.scope["profile"]["skipped_reason"] == "metadata_only"
        assert all(table.row_count is None for table in snapshot.tables)
        assert adapter.sample_table(snapshot.tables[0])["skipped_reason"] == "metadata_only"
        with pytest.raises(ValueError, match="metadata only"):
            adapter.query("SELECT 1")
    finally:
        adapter.close()


def test_actual_ddl_unqualified_and_qualified_names_are_distinct():
    row = source(
        "ddl", ddl_text="CREATE TABLE orders (id INTEGER); CREATE TABLE sales.orders (id INTEGER);", dialect="postgres"
    )
    adapter = metadata_adapter_for(row)
    try:
        snapshot = collect(adapter, row, profile=False)
        assert {table.fqn for table in snapshot.tables} == {"default.orders", "sales.orders"}
        assert snapshot.scope["datasets"]["tbl:ddl:fixture:default.orders"]["sql_schema"] is None
    finally:
        adapter.close()
