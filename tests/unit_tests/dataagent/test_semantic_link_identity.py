# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Semantic recall must not confuse repeated table names across namespaces."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.metrics import graph_projection, store
from dataswarm.knowledge.engine.metrics import semantic_link
from dataswarm.knowledge.engine.metrics.model import Binding, MetricDef, MetricRevision, Release
from dataswarm.knowledge.engine.metrics.semantic_link import core
from dataswarm.knowledge.engine.semantic import vector_store
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, MetadataSnapshot, TableMeta


def _snapshot(source_id="source", schemas=("sales", "archive")):
    tables = [TableMeta(
        source_id, "postgresql", schema, "orders",
        columns=[ColumnMeta(source_id, "postgresql", schema, "orders", "amount")],
    ) for schema in schemas]
    return MetadataSnapshot("snapshot", "run", DataSourceMeta(source_id, "postgresql", ""),
                            tables=tables)


def _recall(monkeypatch, tables):
    monkeypatch.setattr(vector_store, "recall", lambda *a, **k: {"tables": tables, "warnings": []})


def test_snapshot_index_retains_exact_ids_and_rejects_ambiguous_bare_names():
    snapshot = _snapshot()
    index = semantic_link.snapshot_index({"source": snapshot})
    for table in snapshot.tables:
        assert semantic_link._resolve_table_node_id(index, "source", table.node_id) == table.node_id
        assert semantic_link._resolve_table_node_id(index, "source", table.fqn) == table.node_id
        assert semantic_link._resolve_column_node_id(index, "source", table.node_id, "amount") == table.columns[0].node_id
    assert semantic_link._resolve_table_node_id(index, "source", "orders") == ""
    assert semantic_link._resolve_column_node_id(index, "source", "orders", "amount") == ""
    assert semantic_link.anchor_to_snapshot(index, "orders", {"amount": "orders.amount"}) == ("", {})


def test_embedding_hits_prefer_full_identity_and_never_fallback_from_stale_id(monkeypatch):
    snapshot = _snapshot()
    sales, archive = snapshot.tables
    _recall(monkeypatch, [
        {"table_id": sales.node_id, "table_fqn": archive.fqn, "table_name": "orders", "score": .8,
         "columns": [{"column_name": "amount", "score": .8, "emb_via": "金额"}]},
        {"table_id": archive.node_id, "table_name": "orders", "score": .7},
        {"table_id": "tbl:postgresql:source:removed.orders", "table_fqn": sales.fqn,
         "table_name": "orders", "score": .99},
    ])
    hits, warnings = semantic_link.emb_schema_hits("ws", "问题", {"source": snapshot})
    assert warnings == []
    assert hits == {sales.columns[0].node_id: (.8, "金额"), archive.node_id: (.7, "")}


def test_embedding_fqn_and_legacy_bare_name_match_only_without_ambiguity(monkeypatch):
    snapshot = _snapshot()
    _recall(monkeypatch, [
        {"table_fqn": "sales.orders", "table_name": "orders", "score": .7},
        {"table_name": "orders", "score": .99,
         "columns": [{"column_name": "amount", "score": .99}]},
    ])
    hits, _ = semantic_link.emb_schema_hits("ws", "问题", {"source": snapshot})
    assert hits == {snapshot.tables[0].node_id: (.7, "")}
    unique = _snapshot(schemas=("sales",))
    _recall(monkeypatch, [{"table_name": "orders", "score": .7,
                          "columns": [{"column_name": "amount", "score": .6}]}])
    hits, _ = semantic_link.emb_schema_hits("ws", "问题", {"source": unique})
    assert hits == {unique.tables[0].columns[0].node_id: (.6, "")}


def test_other_source_identity_is_not_matched_and_ambiguous_anchor_is_empty(monkeypatch):
    first, second = _snapshot(schemas=("sales",)), _snapshot("second", schemas=("sales",))
    index = semantic_link.snapshot_index({"source": first, "second": second})
    assert semantic_link._resolve_table_node_id(index, "source", second.tables[0].node_id) == ""
    assert semantic_link.anchor_to_snapshot(index, "orders", {"amount": "orders.amount"}) == ("", {})
    _recall(monkeypatch, [{"table_id": second.tables[0].node_id, "table_name": "orders", "score": .9}])
    hits, _ = semantic_link.emb_schema_hits("ws", "问题", {"source": first})
    assert hits == {}


def test_ambiguous_source_does_not_make_another_source_the_default_anchor():
    index = semantic_link.snapshot_index({
        "source": _snapshot(), "second": _snapshot("second", schemas=("sales",)),
    })
    assert semantic_link.anchor_to_snapshot(index, "orders", {"amount": "orders.amount"}) == ("", {})
    assert semantic_link._resolve_table_node_id(index, "source", "orders") == ""
    assert semantic_link._resolve_table_node_id(index, "second", "orders") == "tbl:postgresql:second:sales.orders"


def test_qualified_binding_anchors_to_its_exact_schema():
    snapshot = _snapshot()
    revision = SimpleNamespace(time_dimension=None, allowed_dimensions=["amount"])
    binding = SimpleNamespace(source_table="archive.orders", column_map={"amount": "amount"})
    result = semantic_link._physical_bindings(revision, [binding], {"source": snapshot})
    assert result[0].table_id == snapshot.tables[1].node_id
    assert result[0].node_ids == {"amount": snapshot.tables[1].columns[0].node_id}


def test_subgraph_expands_only_the_seed_namespace():
    snapshot = _snapshot()
    sales, archive = snapshot.tables
    graph = semantic_link.build_exploration_subgraph({"source": snapshot}, [sales.columns[0].node_id])
    assert {item["id"] for item in graph["tables"]} == {sales.node_id}
    assert {item["id"] for item in graph["columns"]} == {sales.columns[0].node_id}
    assert archive.node_id not in str(graph)


def test_table_view_and_quoted_dots_use_exact_ids(monkeypatch):
    snapshot = _snapshot(schemas=("sales.region",))
    table = snapshot.tables[0]
    table.name = "order.items"
    table.table_type = "VIEW"
    table.columns[0].table = table.name
    table.columns[0].name = "line.amount"
    _recall(monkeypatch, [{"table_id": table.node_id, "table_name": table.name, "score": .8,
                          "columns": [{"column_name": "line.amount", "score": .8}]}])
    hits, _ = semantic_link.emb_schema_hits("ws", "问题", {"source": snapshot})
    assert hits == {table.columns[0].node_id: (.8, "")}
    graph = semantic_link.build_exploration_subgraph({"source": snapshot}, list(hits))
    assert graph["tables"][0]["id"] == table.node_id


def _bound_metrics(monkeypatch, entries, snapshots):
    """Exercise both production consumers with real bindings and snapshot models."""
    definitions = {}
    revisions = {}
    bindings = {}
    for key, source_ref, table_ref, physical in entries:
        revision_id = f"revision-{key}"
        definitions[key] = MetricDef(key, "ws", key, key, current_revision_id=revision_id)
        revisions[revision_id] = MetricRevision(
            revision_id, key, "ws", 1, status="published",
            time_dimension="logical_amount", allowed_dimensions=("logical_amount",))
        bindings[revision_id] = [Binding(
            f"binding-{key}", revision_id, "ws", datasource_ref=source_ref,
            source_table=table_ref, column_map={"logical_amount": physical})]
    source_map = {f"ref-{source}": source for source in snapshots}
    monkeypatch.setattr(core, "resolve_source_map", lambda _ws: source_map)
    monkeypatch.setattr(graph_projection, "resolve_source_map", lambda _ws: source_map, raising=False)
    monkeypatch.setattr(store, "get_revision", revisions.get)
    monkeypatch.setattr(store, "get_def", definitions.get)
    monkeypatch.setattr(store, "list_bindings", lambda rid: bindings.get(rid, []))
    monkeypatch.setattr(store, "list_effective_published", lambda _ws: [
        (definitions[revision.metric_id], revision) for revision in revisions.values()])
    release = Release("release", "ws", revision_ids=tuple(revisions))

    def propagate(node_id, node_type="col"):
        hit = semantic_link.SchemaHit(node_id, node_type, "amount", "orders.amount", .8)
        return semantic_link.propagate_to_metrics("ws", release, snapshots, [hit])

    _projection, edges = graph_projection.build_metric_projection(
        "ws", release, list(revisions.values()), definitions, bindings, [], {}, snapshots)
    edge_targets = {(edge.source, edge.type, edge.target) for edge in edges}
    return propagate, edge_targets


def _edge(metric, kind, target):
    return graph_projection.metric_node_id("ws", metric), kind, target


def test_bindings_preserve_schema_in_metric_propagation_and_projection(monkeypatch):
    snapshot = _snapshot()
    sales, archive = snapshot.tables
    propagate, edges = _bound_metrics(monkeypatch, [
        ("sales", "ref-source", sales.fqn, "amount"),
        ("archive", "ref-source", archive.fqn, "amount"),
    ], {"source": snapshot})

    for key, table in (("sales", sales), ("archive", archive)):
        assert set(propagate(table.columns[0].node_id)) == {key}
        assert set(propagate(table.node_id, "tbl")) == {key}
        assert _edge(key, "usesTable", table.node_id) in edges
        assert _edge(key, "timeField", table.columns[0].node_id) in edges
        assert _edge(key, "canGroupBy", table.columns[0].node_id) in edges
    assert len(edges) == 6


def test_bindings_preserve_source_when_fqns_are_identical(monkeypatch):
    first = _snapshot(schemas=("sales",))
    second = _snapshot("second", schemas=("sales",))
    propagate, edges = _bound_metrics(monkeypatch, [
        ("first", "ref-source", "sales.orders", "amount"),
        ("second", "ref-second", "sales.orders", "amount"),
    ], {"source": first, "second": second})

    for key, snapshot in (("first", first), ("second", second)):
        table = snapshot.tables[0]
        assert set(propagate(table.columns[0].node_id)) == {key}
        assert _edge(key, "usesTable", table.node_id) in edges
        assert _edge(key, "timeField", table.columns[0].node_id) in edges
    assert len(edges) == 6


def test_binding_cannot_borrow_missing_column_from_another_source(monkeypatch):
    first = _snapshot(schemas=("sales",))
    first.tables[0].columns[0].name = "count"
    second = _snapshot("second", schemas=("sales",))
    propagate, edges = _bound_metrics(monkeypatch, [
        ("metric", "ref-source", "sales.orders", "amount"),
    ], {"source": first, "second": second})

    assert propagate(second.tables[0].columns[0].node_id) == {}
    assert propagate(first.tables[0].columns[0].node_id) == {}
    assert edges == {_edge("metric", "usesTable", first.tables[0].node_id)}


@pytest.mark.parametrize("source_ref,table_ref", [
    ("ref-unknown", "sales.orders"),
    ("ref-source", "sales.orders"),
    ("ref-source", "tbl:postgresql:second:sales.orders"),
    ("ref-second", "tbl:postgresql:second:removed.orders"),
])
def test_missing_binding_identity_never_falls_back_to_another_source_or_table(
    monkeypatch, source_ref, table_ref,
):
    first = _snapshot(schemas=("archive",))
    second = _snapshot("second", schemas=("sales",))
    propagate, edges = _bound_metrics(monkeypatch, [
        ("metric", source_ref, table_ref, "amount"),
    ], {"source": first, "second": second})

    assert propagate(second.tables[0].columns[0].node_id) == {}
    assert edges == set()


@pytest.mark.parametrize("schemas,expected", [(("sales",), True), (("sales", "archive"), False)])
def test_legacy_bare_binding_requires_unambiguous_table_within_its_source(monkeypatch, schemas, expected):
    snapshot = _snapshot(schemas=schemas)
    other = _snapshot("second", schemas=("sales",))
    propagate, edges = _bound_metrics(monkeypatch, [
        ("metric", "ref-source", "orders", "amount"),
    ], {"source": snapshot, "second": other})

    table = snapshot.tables[0]
    assert set(propagate(table.columns[0].node_id)) == ({"metric"} if expected else set())
    assert (_edge("metric", "usesTable", table.node_id) in edges) is expected
    assert propagate(other.tables[0].columns[0].node_id) == {}
    assert all(target != other.tables[0].node_id for _source, _kind, target in edges)


def test_binding_dotted_view_and_column_names_keep_exact_identity(monkeypatch):
    snapshot = _snapshot(schemas=("sales.region",))
    table = snapshot.tables[0]
    table.name = "order.items"
    table.table_type = "VIEW"
    table.columns[0].table = table.name
    table.columns[0].name = "line.amount"
    propagate, edges = _bound_metrics(monkeypatch, [
        ("metric", "ref-source", table.node_id, "line.amount"),
    ], {"source": snapshot})

    assert set(propagate(table.columns[0].node_id)) == {"metric"}
    assert _edge("metric", "usesTable", table.node_id) in edges
    assert _edge("metric", "timeField", table.columns[0].node_id) in edges


@pytest.mark.parametrize("physical,expected_column", [
    ("orders.amount", "orders.amount"),
    ("sales.orders.amount", "amount"),
    ("wrong.orders.amount", None),
])
def test_binding_columns_prefer_exact_name_and_only_strip_the_bound_table_prefix(
    monkeypatch, physical, expected_column,
):
    snapshot = _snapshot(schemas=("sales",))
    table = snapshot.tables[0]
    table.columns.append(ColumnMeta("source", "postgresql", "sales", "orders", "orders.amount"))
    propagate, edges = _bound_metrics(monkeypatch, [
        ("metric", "ref-source", table.fqn, physical),
    ], {"source": snapshot})

    for column in table.columns:
        expected = column.name == expected_column
        assert set(propagate(column.node_id)) == ({"metric"} if expected else set())
        assert (_edge("metric", "timeField", column.node_id) in edges) is expected


@pytest.mark.parametrize("table_ref,missing_archive_column,expected_reason", [
    ("archive.orders", False, ""),
    ("archive.orders", True, "binding_columns_missing"),
    ("removed.orders", False, "binding_table_missing"),
    ("orders", False, "binding_table_missing"),
    ("tbl:postgresql:source:removed.orders", False, "binding_table_missing"),
])
def test_binding_validation_uses_the_same_exact_identity(
    monkeypatch, table_ref, missing_archive_column, expected_reason,
):
    snapshot = _snapshot()
    if missing_archive_column:
        snapshot.tables[1].columns[0].name = "count"
    binding = Binding("binding", "revision", "ws", datasource_ref="ref-source",
                      source_table=table_ref, column_map={"logical_amount": "amount"})
    monkeypatch.setattr(core, "resolve_source_map", lambda _ws: {"ref-source": "source"})
    monkeypatch.setattr(core, "workspace_semantic_refs", lambda: [])
    monkeypatch.setattr(core, "load_snapshots", lambda *_args: {"source": snapshot})
    updates = []
    monkeypatch.setattr(store, "update_binding_status",
                        lambda binding_id, status, **details: updates.append((status, details)))
    warnings = []

    refs = semantic_link.ensure_semantic_refs("ws", {"revision": [binding]}, warnings)

    if expected_reason:
        assert refs == []
        assert updates[0][0] == "failed"
        assert any(expected_reason in warning for warning in warnings)
    else:
        assert refs == [{"source_id": "source", "snapshot_id": snapshot.snapshot_id}]
        assert updates[0][0] == "verified"
        assert warnings == []
    expected_table = snapshot.tables[1] if table_ref == "archive.orders" else None
    assert semantic_link._snapshot_table(snapshot, "orders", binding) is expected_table
