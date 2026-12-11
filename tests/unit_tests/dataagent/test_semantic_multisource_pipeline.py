# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local multi-source collection through persistence, graph publishing and recall.

All business files and metadata live under tmp_path. Real embedding providers,
FAISS imports and external graph services are replaced or explicitly disabled.
"""
from __future__ import annotations

import csv
import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.access.connectors import duckdb_connector
from dataswarm.knowledge.engine.datasource.registry import get_source_type
from dataswarm.knowledge.engine.metrics import embedding
from dataswarm.knowledge.engine.semantic import repository, scheduler, service, vector_store
from dataswarm.knowledge.engine.semantic.semantica import InMemorySemanticaAdapter
from dataswarm.knowledge.engine.common import workspace_context


ROWS = [
    {"id": 1, "region": "east", "phone": "private-phone-1"},
    {"id": 2, "region": "west", "phone": "private-phone-2"},
    {"id": 3, "region": "east", "phone": "private-phone-3"},
]


@pytest.fixture()
def pipeline(monkeypatch, tmp_path, semantic_db):
    context = workspace_context.WorkspaceContext(
        "pipeline-workspace", "Pipeline", "", f"sqlite://{semantic_db}")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    token = workspace_context.set_current(context.workspace_id)
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    monkeypatch.setenv("DATASWARM_VALUE_DICT_MAX_DISTINCT", "1000")
    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    monkeypatch.setattr(duckdb_connector, "_warehouse_base_dir", lambda: warehouse)
    sources = {}
    lookups = []

    def find_source(source_id, workspace_id=None):
        lookups.append((source_id, workspace_id))
        assert workspace_id == context.workspace_id
        return sources.get(source_id)

    monkeypatch.setattr(service.datasource_store, "find_local_source", find_source)
    monkeypatch.setattr(service.datasource_store, "find_source", lambda *args, **kwargs: None)
    monkeypatch.setattr(service.datasource_store, "list_sources", lambda *args, **kwargs: list(sources.values()))
    # Default tests must never reach an embedding client, even when a developer
    # machine has provider credentials in its platform configuration.
    monkeypatch.setattr(embedding, "emb_available", lambda: False)
    monkeypatch.setattr(embedding, "embed_texts", lambda *args, **kwargs:
                        pytest.fail("unexpected real embedding channel"))
    monkeypatch.setattr(service, "from_environment", lambda:
                        pytest.fail("tests must inject an in-memory graph adapter"))

    def register(source_type, **config):
        source_id = f"{source_type}-source"
        source = {"source_id": source_id, "source_type": source_type, "enabled": True,
                  "workspace_id": context.workspace_id,
                  "config": config, "config_version": 1,
                  "db_ref": get_source_type(source_type).build_ref(config)}
        with sqlite3.connect(semantic_db) as conn:
            conn.execute("INSERT INTO dw_datasources (source_id,workspace_id,physical_key,source_type,config,db_ref,"
                         "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                         (source_id, context.workspace_id, source_id, source_type, json.dumps(config), source["db_ref"],
                          "now", "now"))
        sources[source_id] = source
        return source

    yield SimpleNamespace(register=register, sources=sources, workspace_id=context.workspace_id,
                          root=tmp_path, metadata_path=semantic_db, lookups=lookups)
    duckdb_connector.close_warehouses()
    workspace_context.reset(token)


def _file_source(pipeline, file_format):
    path = pipeline.root / f"orders.{file_format if file_format != 'excel' else 'xlsx'}"
    if file_format == "csv":
        with path.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(ROWS[0]))
            writer.writeheader()
            writer.writerows(ROWS)
    elif file_format == "json":
        path.write_text(json.dumps(ROWS), encoding="utf-8")
    elif file_format == "excel":
        openpyxl = pytest.importorskip("openpyxl")
        pytest.importorskip("pandas")
        workbook = openpyxl.Workbook()
        worksheet = workbook.active
        worksheet.append(list(ROWS[0]))
        for row in ROWS:
            worksheet.append(list(row.values()))
        workbook.save(path)
        workbook.close()
    else:
        duckdb = pytest.importorskip("duckdb")
        connection = duckdb.connect()
        try:
            connection.execute("CREATE TABLE orders (id INTEGER, region VARCHAR, phone VARCHAR)")
            connection.executemany("INSERT INTO orders VALUES (?, ?, ?)", [list(row.values()) for row in ROWS])
            escaped = str(path).replace("'", "''")
            connection.execute(f"COPY orders TO '{escaped}' (FORMAT PARQUET)")
        finally:
            connection.close()
    return pipeline.register(file_format, path=str(path), table_name="orders")


def _run(source, run_id="run-one", adapter=None):
    return service.start_run(
        {"source_id": source["source_id"], "run_id": run_id, "include_profile": True},
        adapter=adapter or InMemorySemanticaAdapter(), synchronous=True)


def _assert_data_plane(pipeline, source, run):
    assert run["status"] == "published", run
    diagnostics = run["diagnostics"]
    assert diagnostics["vectors"] == {"status": "skipped", "reason": "embedding_not_configured"}
    assert diagnostics["value_dictionary"]["status"] == "ok"
    assert diagnostics["value_dictionary"]["rows"] == 2
    snapshot = repository.latest_published_snapshot(source["source_id"])
    assert snapshot is not None and snapshot.run_id == run["run_id"]
    table = next(table for table in snapshot.tables if table.name == "orders")
    assert table.row_count == 3 and table.row_count_estimated is False
    columns = {column.name: column for column in table.columns}
    assert columns["region"].distinct_count == 2
    assert columns["region"].top_k == [{"value": "east", "count": 2}, {"value": "west", "count": 1}]
    assert columns["phone"].is_sensitive and not columns["phone"].top_k
    assert columns["id"].distinct_count is None
    assert not columns["id"].numeric_profile and not columns["id"].top_k
    profiles = repository.read_field_profiles(source["source_id"], snapshot.snapshot_id,
                                               [columns["region"].node_id, columns["id"].node_id])
    assert profiles[columns["id"].node_id]["collection_status"] == "skipped"
    assert not repository.read_field_profiles(source["source_id"], "other-snapshot", [columns["id"].node_id])
    with sqlite3.connect(pipeline.metadata_path) as connection:
        profile = connection.execute(
            "SELECT distinct_count,top_k_json FROM dw_semantic_profile WHERE column_id=?",
            (columns["region"].node_id,),
        ).fetchone()
    assert profile[0] == 2
    assert json.loads(profile[1]) == columns["region"].top_k
    values = repository.recall_value_dict(source["source_id"], "east")
    assert values and values[0]["value_text"] == "east"
    assert values[0]["column_id"] == columns["region"].node_id
    assert not repository.recall_value_dict(source["source_id"], "private-phone")
    assert "private-phone" not in json.dumps(snapshot.to_dict())
    assert source["config"].get("path", "not-a-real-value") not in snapshot.source.conn_ref
    return snapshot


@pytest.mark.parametrize("file_format", ["csv", "json", "parquet", "excel"])
def test_file_sources_publish_snapshots_profiles_and_value_dictionaries(pipeline, file_format):
    pytest.importorskip("duckdb")
    source = _file_source(pipeline, file_format)
    graph = InMemorySemanticaAdapter()

    run = _run(source, adapter=graph)

    snapshot = _assert_data_plane(pipeline, source, run)
    namespace = f"physical/{pipeline.workspace_id}/{source['source_id']}/generation-1"
    assert graph.published_graphs[namespace].nodes
    assert snapshot.source.source_type == file_format
    assert pipeline.lookups == [(source["source_id"], pipeline.workspace_id)]


@pytest.mark.parametrize("file_format", ["csv", "json", "parquet", "excel", "duckdb"])
def test_real_file_profiles_reach_analysis_materials(pipeline, file_format, monkeypatch):
    """Read real files through DuckDB, publish and consume exact stored profiles."""
    duckdb = pytest.importorskip("duckdb")
    if file_format == "duckdb":
        path = pipeline.root / "profile.duckdb"
        with duckdb.connect(str(path)) as connection:
            connection.execute("CREATE TABLE orders (id INTEGER, region VARCHAR, phone VARCHAR)")
            connection.executemany("INSERT INTO orders VALUES (?, ?, ?)", [list(row.values()) for row in ROWS])
        source = pipeline.register("duckdb", location=str(path))
    else:
        source = _file_source(pipeline, file_format)
    snapshot = _assert_data_plane(pipeline, source, _run(source))
    from dataswarm.knowledge.engine.analysis import fetch_service, service as analysis_service

    table = snapshot.tables[0]
    payload = {"route": "full_context", "packs": {"schema_tables": [{
        "source_id": source["source_id"], "snapshot_id": snapshot.snapshot_id,
        "table": table.name, "table_id": table.node_id,
        "columns": [{"name": col.name, "node_id": col.node_id} for col in table.columns]}]}}
    monkeypatch.setattr(analysis_service, "_build_context", lambda *a, **kw: payload)
    projected = fetch_service.model_materials(analysis_service.build_context("检查地区订单"))
    columns = {col["name"]: col["field_context"] for col in projected["packs"]["schema_tables"][0]["columns"]}
    assert columns["id"]["profile"]["sample_rows"] == 3
    assert columns["id"]["status"] == "missing"
    assert not columns["id"]["profile"]["complete"]
    assert not columns["id"]["profile"]["numeric_profile"]
    assert columns["region"]["observed_values"] == [{"value": "east", "count": 2}, {"value": "west", "count": 1}]
    assert columns["phone"]["status"] == "missing"
    assert "private-phone" not in json.dumps(projected)


def test_native_duckdb_preserves_schema_identity_through_full_pipeline(pipeline):
    duckdb = pytest.importorskip("duckdb")
    path = pipeline.root / "native.duckdb"
    connection = duckdb.connect(str(path))
    try:
        connection.execute("CREATE SCHEMA sales")
        connection.execute("CREATE TABLE sales.orders (id INTEGER PRIMARY KEY, region VARCHAR, phone VARCHAR)")
        connection.executemany("INSERT INTO sales.orders VALUES (?, ?, ?)", [list(row.values()) for row in ROWS])
    finally:
        connection.close()
    source = pipeline.register("duckdb", location=str(path))

    snapshot = _assert_data_plane(pipeline, source, _run(source))

    assert snapshot.tables[0].database == "sales"
    assert snapshot.tables[0].node_id == "tbl:duckdb:duckdb-source:sales.orders"
    assert snapshot.tables[0].columns[0].column_key == "PRI"


def test_ddl_publishes_schema_only_with_explicit_data_channel_skips(pipeline):
    source = pipeline.register("ddl", dialect="postgresql", ddl_text=(
        'CREATE TABLE "sales"."orders" (id INT PRIMARY KEY, region VARCHAR(20));'
        'CREATE TABLE "archive"."orders" (legacy_id INT, legacy_region VARCHAR(20));'))

    run = _run(source)

    assert run["status"] == "published", run
    snapshot = repository.latest_published_snapshot(source["source_id"])
    assert {table.fqn for table in snapshot.tables} == {"sales.orders", "archive.orders"}
    assert snapshot.scope["population_scope"] == "metadata_only"
    assert snapshot.scope["profile"]["skipped_reason"] == "metadata_only"
    assert run["diagnostics"]["value_dictionary"]["status"] == "skipped"
    assert run["diagnostics"]["value_dictionary"]["reason"] == "metadata_only"
    assert run["diagnostics"]["vectors"]["status"] == "skipped"
    for table in snapshot.tables:
        assert table.row_count is None
        assert all(column.distinct_count is None and not column.top_k for column in table.columns)
    assert not repository.list_value_dict_texts(source["source_id"])
    assert service.search_graph(source["source_id"], query="region", kind="col")


class FakeFAISS:
    """In-memory vector interface with actual dot-product retrieval, no FAISS import."""

    def __init__(self):
        self.index = SimpleNamespace(metadata={})
        self.vectors = {}
        self.saved = []

    def add_vectors(self, vectors, ids=None, metadata=None):
        for vector_id, vector, meta in zip(ids, vectors, metadata):
            self.vectors[vector_id] = tuple(float(value) for value in vector)
            self.index.metadata[vector_id] = dict(meta)

    def delete_vectors(self, ids):
        for vector_id in ids:
            self.vectors.pop(vector_id, None)
            self.index.metadata.pop(vector_id, None)

    def save_index(self, path):
        self.saved.append(path)

    def search_similar(self, query_vector, k=10):
        results = [{"id": vector_id, "metadata": self.index.metadata[vector_id],
                    "distance": sum(left * float(right) for left, right in zip(vector, query_vector))}
                   for vector_id, vector in self.vectors.items()]
        return sorted(results, key=lambda result: -result["distance"])[:k]


def test_collection_embeds_schema_docs_and_recalls_columns_with_fake_vectors(monkeypatch, pipeline):
    source = _file_source(pipeline, "csv")
    store = FakeFAISS()
    embedded = []

    def embed(texts, **kwargs):
        texts = tuple(texts)
        embedded.extend(texts)
        vectors = tuple((1.0, 0.0) if "region" in text else (0.0, 1.0) for text in texts)
        return embedding.EmbedOutcome(vectors=vectors, texts=texts, model="pipeline-fake", dims=2)

    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    monkeypatch.setattr(embedding, "embed_texts", embed)
    monkeypatch.setattr(embedding, "query_vectors", lambda question, **kwargs: embed([question]))
    monkeypatch.setattr(vector_store, "_faiss_store", lambda workspace_id, dims=None: store)

    run = _run(source)

    assert run["status"] == "published", run
    assert run["diagnostics"]["vectors"]["status"] == "ok"
    assert "orders.region" in embedded
    assert all("private-phone" not in text and "east" not in text and "west" not in text for text in embedded)
    assert store.saved and len(store.vectors) >= 4
    result = service.vector_recall(source["source_id"], "region")
    assert result["warnings"] == []
    assert result["tables"][0]["table_name"] == "orders"
    assert result["tables"][0]["columns"][0]["column_name"] == "region"
    assert result["tables"][0]["table_id"].startswith("tbl:csv:csv-source:")
    assert all(meta["workspace_id"] == pipeline.workspace_id for meta in store.index.metadata.values())


@pytest.mark.parametrize("failure_phase", ["collect", "publish"])
def test_failed_recollection_keeps_previous_snapshot_and_dictionary(pipeline, failure_phase):
    source = _file_source(pipeline, "csv")
    first = _run(source, "run-good")
    assert first["status"] == "published"

    class FailingPublish(InMemorySemanticaAdapter):
        def publish(self, stage_id):
            raise RuntimeError("postgresql://private-user:private-password@db/shop")

    if failure_phase == "collect":
        source["config"]["path"] = str(pipeline.root / "missing.csv")
    else:
        with (pipeline.root / "orders.csv").open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(ROWS[0]))
            writer.writeheader()
            writer.writerows({**row, "region": "south"} for row in ROWS)
    failed = _run(source, "run-failed", FailingPublish() if failure_phase == "publish" else None)

    assert failed["status"] == "failed"
    assert failed["diagnostics"]["phase"] == failure_phase
    assert "private-password" not in json.dumps(failed)
    assert repository.latest_published_snapshot(source["source_id"]).run_id == "run-good"
    assert repository.recall_value_dict(source["source_id"], "east")
    assert not repository.recall_value_dict(source["source_id"], "south")
    assert (pipeline.workspace_id, source["source_id"]) not in service._running_sources


@pytest.mark.parametrize("entry_name", ["start_run_for_binding", "start_run_for_query"])
@pytest.mark.parametrize("source_type", ["unknown_source", "unreleased_fixture"])
def test_automatic_unsupported_sources_report_status_without_a_thread(
    monkeypatch, pipeline, entry_name, source_type,
):
    source_id = "excluded-source"
    pipeline.sources[source_id] = {"source_id": source_id, "workspace_id": pipeline.workspace_id,
                                   "source_type": source_type, "enabled": True}
    if source_type == "unreleased_fixture":
        from dataswarm.knowledge.engine.datasource import registry

        monkeypatch.setattr(registry, "get_source_type", lambda source_type:
                            SimpleNamespace(released=False, engine="duckdb"))
    monkeypatch.setattr(service.threading, "Thread", lambda *args, **kwargs:
                        pytest.fail("unsupported collection must not create a background thread"))

    result = getattr(service, entry_name)(source_id, pipeline.workspace_id)

    assert result == {"status": "unsupported", "reason": "semantic_source_unsupported",
                      "warnings": ["semantic_source_unsupported"]}
    assert repository.list_runs(source_id) == []


def test_create_run_failure_releases_lock_for_a_later_success(monkeypatch, pipeline):
    source = _file_source(pipeline, "csv")
    original_create = repository.create_run

    def fail_create(*args, **kwargs):
        raise RuntimeError("metadata store temporarily unavailable")

    monkeypatch.setattr(repository, "create_run", fail_create)
    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        _run(source, "run-create-failed")
    assert (pipeline.workspace_id, source["source_id"]) not in service._running_sources
    monkeypatch.setattr(repository, "create_run", original_create)

    assert _run(source, "run-retry")["status"] == "published"


def test_daily_scheduler_collects_non_mysql_sources_and_deduplicates_the_day(monkeypatch, pipeline):
    file_source = _file_source(pipeline, "csv")
    ddl_source = pipeline.register("ddl", dialect="mysql", ddl_text="CREATE TABLE region (name VARCHAR(20));")
    pipeline.sources["excluded"] = {"source_id": "excluded", "source_type": "unknown_source", "enabled": True}
    pipeline.sources["disabled"] = {"source_id": "disabled", "source_type": "csv", "enabled": False}
    monkeypatch.setenv("DATAAGENT_SEMANTIC_P0_ENABLED", "true")
    monkeypatch.setenv("DATAAGENT_SEMANTIC_SCHEDULE_HOUR", "2")
    monkeypatch.setenv("DATAAGENT_SEMANTIC_SCHEDULE_MINUTE", "0")
    original_start = service.start_run
    requests = []

    def start_synchronously(data):
        requests.append(dict(data))
        return original_start(data, adapter=InMemorySemanticaAdapter(), synchronous=True)

    monkeypatch.setattr(service, "start_run", start_synchronously)
    now = datetime.now().replace(hour=2, minute=0)

    assert scheduler.tick(now) == 2
    assert {request["source_id"] for request in requests} == {file_source["source_id"], ddl_source["source_id"]}
    assert all(request["trigger_type"] == "daily" for request in requests)
    assert all(run["status"] == "published" for run in repository.list_runs())
    assert scheduler.tick(now) == 0
    assert len(requests) == 2


def test_duckdb_dictionary_preserves_case_and_width_variants(pipeline):
    duckdb = pytest.importorskip("duckdb")
    path = pipeline.root / "case-variants.duckdb"
    connection = duckdb.connect(str(path))
    try:
        connection.execute("CREATE TABLE labels (label VARCHAR)")
        connection.executemany("INSERT INTO labels VALUES (?)", [(text,) for text in ("A", "a", "Ａ", "A")])
    finally:
        connection.close()
    source = pipeline.register("duckdb", location=str(path))

    run = _run(source, "case-variants")

    assert run["status"] == "published", run
    assert run["diagnostics"]["value_dictionary"]["status"] == "ok"
    assert run["diagnostics"]["value_dictionary"]["rows"] == 3
    snapshot = repository.latest_published_snapshot(source["source_id"])
    assert snapshot.tables[0].columns[0].distinct_count == 3
    hits = repository.recall_value_dict(source["source_id"], "ａ")
    assert {hit["value_text"] for hit in hits} == {"A", "a", "Ａ"}
    assert len({hit["value_id"] for hit in hits}) == 3
    assert all(hit["match_type"] == "exact" for hit in hits)
    assert {text for _, text in repository.list_value_dict_texts(source["source_id"])} == {"A", "a", "Ａ"}
