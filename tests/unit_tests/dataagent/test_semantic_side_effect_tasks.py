"""Persistent semantic side effects and transaction ownership."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.semantic import associations, repository
from dataswarm.knowledge.engine.semantic import side_effects, source_changes
from dataswarm.knowledge.engine.semantic import impact
from dataswarm.knowledge.engine.semantic.fingerprint import ChangeEvent
from dataswarm.knowledge.engine.semantic.model import DataSourceMeta, MetadataSnapshot
from dataswarm.knowledge.engine.semantic.semantica import InMemorySemanticaAdapter
from dataswarm.knowledge.engine.semantic.graph import GraphNode, GraphProjection
from dataswarm.knowledge.engine.metrics import store as metric_store
from dataswarm.knowledge.engine.metrics.model import BINDING_FAILED, Binding, ExpressionSpec, MetricRevision, REVISION_PUBLISHED
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
from dataswarm.knowledge.engine.common import workspace_context


@pytest.fixture
def metadata(tmp_path: Path, monkeypatch):
    path = tmp_path / "semantic.db"
    ref = f"sqlite://{path}"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", ref)
    context = workspace_context.WorkspaceContext("ws", "ws", "", ref)
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda workspace_id: False)
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: "ws")
    ensure_system_schema(ref)
    return path


def test_task_deduplication_and_retry_state(metadata):
    first = repository.create_side_effect_task("event-1", "op-1", "source-1", "vector")
    again = repository.create_side_effect_task("event-1", "op-1", "source-1", "vector")
    other = repository.create_side_effect_task("event-1", "op-1", "source-1", "graph")
    assert first["task_id"] == again["task_id"]
    assert first["task_id"] != other["task_id"]
    repository.update_side_effect_task(first["task_id"], "running")
    retry = repository.update_side_effect_task(first["task_id"], "retry", error="unavailable",
                                               retry_at="2026-11-25T00:00:00")
    assert retry["status"] == "retry" and retry["attempts"] == 1
    assert retry["last_error"] == "unavailable" and retry["next_retry_at"]
    complete = repository.update_side_effect_task(first["task_id"], "complete")
    assert complete["status"] == "complete" and complete["completed_at"]


def test_external_connection_keeps_run_and_task_atomic(metadata):
    with sqlite3.connect(metadata) as conn:
        conn.execute("BEGIN")
        run = repository.create_run("op-2", "source-1", "source_delete", {}, operation_id="op-2", conn=conn)
        repository.create_side_effect_task("event-2", "op-2", "source-1", "vector", conn=conn)
        assert run["operation_id"] == "op-2"
        conn.rollback()
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_runs WHERE run_id='op-2'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_side_effect_tasks").fetchone()[0] == 0


def _registered_source(path: Path):
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO dw_datasources "
                     "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                     "VALUES ('source-1','ws','physical:key','sqlite','{}','sqlite://business.db','now','now')")


def test_source_delete_is_atomic_and_idempotent(metadata):
    _registered_source(metadata)
    with sqlite3.connect(metadata) as conn:
        conn.execute("INSERT INTO dw_business_knowledge "
                     "(asset_id,workspace_id,asset_type,title,content,scope_json,source_json,created_at,updated_at) "
                     "VALUES ('asset-1','ws','mapping','mapping','body',?, '{}','now','now')",
                     (json.dumps({"source_ids": ["source-1", "source-2"]}),))
        conn.execute("INSERT INTO dw_ontology_terms "
                     "(term_id,name,definition,scope_json,created_at,updated_at) "
                     "VALUES ('term-1','term','definition',?,'now','now')",
                     (json.dumps({"source_ids": ["source-1", "source-2"]}),))
    result = source_changes.delete_source("source-1", "ws", "operation-1")
    assert result["event_id"] and result["side_effect_status"] == "pending"
    again = source_changes.delete_source("source-1", "ws", "operation-1")
    assert again["idempotent"] and again["event_id"] == result["event_id"]
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dw_datasources").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM dw_source_tombstones").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_change_events").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_side_effect_tasks").fetchone()[0] == 2
        knowledge = conn.execute("SELECT scope_json,validation_json FROM dw_business_knowledge").fetchone()
        assert json.loads(knowledge[0])["source_ids"] == ["source-1", "source-2"]
        assert json.loads(knowledge[1])["invalid_source_associations"] == {"source-1": "source_deleted"}
        term = json.loads(conn.execute("SELECT scope_json FROM dw_ontology_terms").fetchone()[0])
        assert term["source_ids"] == ["source-1", "source-2"]
        assert term["invalid_source_associations"] == {"source-1": "source_deleted"}


def test_physical_associations_keep_other_source_and_audit(metadata):
    _registered_source(metadata)
    with sqlite3.connect(metadata) as conn:
        conn.execute("INSERT INTO dw_datasources "
                     "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                     "VALUES ('source-2','ws','physical:key-2','sqlite','{}','sqlite://other.db','now','now')")
        scope = {"source_ids": ["source-1", "source-2"], "physical_associations": [
            {"source_id": "source-1", "target_kind": "table", "target_id": "orders"},
            {"source_id": "source-2", "target_kind": "table", "target_id": "invoices"},
        ]}
        associations.record_scope(conn, "ws", "knowledge", "asset-1", scope)
        conn.commit()
    source_changes.delete_source("source-1", "ws", "operation-physical")
    with sqlite3.connect(metadata) as conn:
        current = associations.active_scope(conn, "ws", "knowledge", "asset-1", scope)
        rows = conn.execute("SELECT source_id,target_id,status,invalid_event_id "
                            "FROM dw_physical_associations ORDER BY source_id").fetchall()
        assert current["source_ids"] == ["source-2"]
        assert current["table_ids"] == ["invoices"]
        assert rows[0][0:3] == ("source-1", "orders", "invalid")
        assert rows[0][3]
        assert rows[1][0:3] == ("source-2", "invoices", "active")


def test_readdress_invalidates_old_generation_and_is_idempotent(metadata):
    _registered_source(metadata)
    definition = metric_store.create_def(workspace_id="ws", metric_key="sales.total", name="Sales")
    revision = MetricRevision(
        revision_id="revision-1", metric_id=definition.metric_id, workspace_id="ws", revision_no=1,
        expression=ExpressionSpec(unparsed_reason="impact test"), status=REVISION_PUBLISHED)
    metric_store.create_revision(revision)
    metric_store.create_binding(Binding(binding_id="binding-1", revision_id="revision-1",
                                        workspace_id="ws", datasource_ref="sqlite://business.db",
                                        source_table="orders", verify_status="verified"))
    with sqlite3.connect(metadata) as conn:
        associations.record_scope(conn, "ws", "knowledge", "asset-1", {"source_ids": ["source-1"]})
    result = source_changes.readdress_source("source-1", "ws", {}, "sqlite://new.db", "new", "move-1")
    assert result["binding_generation"] == 2
    assert source_changes.readdress_source("source-1", "ws", {}, "sqlite://new.db", "new", "move-1")[
        "idempotent"]
    with sqlite3.connect(metadata) as conn:
        source = conn.execute("SELECT binding_generation,current_snapshot_id,db_ref FROM dw_datasources").fetchone()
        assert source == (2, "", "sqlite://new.db")
        old = conn.execute("SELECT status,invalid_reason FROM dw_physical_associations").fetchone()
        assert old == ("invalid", "source_readdressed")
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_change_events").fetchone()[0] == 1
    binding = metric_store.list_bindings("revision-1")[0]
    assert binding.verify_status == BINDING_FAILED
    assert "改址" in binding.verify_detail


def test_readdress_rolls_back_on_association_failure(metadata, monkeypatch):
    _registered_source(metadata)

    def fail(*_args, **_kwargs):
        raise RuntimeError("association failure")

    monkeypatch.setattr(source_changes, "_invalidate_associations", fail)
    with pytest.raises(RuntimeError, match="association failure"):
        source_changes.readdress_source("source-1", "ws", {}, "sqlite://new.db", "", "move-2")
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT binding_generation FROM dw_datasources").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_runs").fetchone()[0] == 0


@pytest.mark.parametrize("kind,target,object_id", [
    ("table", "orders", "tbl:sqlite:source-1:db.orders"),
    ("column", "orders.amount", "col:sqlite:source-1:db.orders.amount"),
])
def test_physical_change_invalidates_only_matching_association(metadata, kind, target, object_id):
    _registered_source(metadata)
    with sqlite3.connect(metadata) as conn:
        conn.execute("INSERT INTO dw_datasources "
                     "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                     "VALUES ('source-2','ws','physical:key-2','sqlite','{}','sqlite://other.db','now','now')")
        scope = {"physical_associations": [
            {"source_id": "source-1", "target_kind": kind, "target_id": target},
            {"source_id": "source-2", "target_kind": kind, "target_id": target},
        ]}
        associations.record_scope(conn, "ws", "knowledge", "asset-1", scope)
    event = ChangeEvent(object_id, "col" if kind == "column" else "tbl", "removed", "high")
    impact.propagate("source-1", [event], "sqlite://business.db")
    with sqlite3.connect(metadata) as conn:
        rows = conn.execute("SELECT source_id,status FROM dw_physical_associations ORDER BY source_id").fetchall()
        assert rows == [("source-1", "invalid"), ("source-2", "active")]


def test_source_delete_rolls_back_on_impact_failure(metadata, monkeypatch):
    _registered_source(metadata)
    def fail(*_args, **_kwargs):
        raise RuntimeError("impact failed")

    monkeypatch.setattr(source_changes, "_invalidate_associations", fail)
    with pytest.raises(RuntimeError, match="impact failed"):
        source_changes.delete_source("source-1", "ws", "operation-2")
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dw_datasources").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_runs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM dw_source_tombstones").fetchone()[0] == 0


@pytest.mark.parametrize("failed_step", ["associations", "side_effect"])
def test_source_delete_rolls_back_after_asset_updates(metadata, monkeypatch, failed_step):
    _registered_source(metadata)
    with sqlite3.connect(metadata) as conn:
        conn.execute("INSERT INTO dw_business_knowledge "
                     "(asset_id,workspace_id,asset_type,title,content,scope_json,source_json,created_at,updated_at) "
                     "VALUES ('asset-1','ws','mapping','mapping','body',?, '{}','now','now')",
                     (json.dumps({"source_ids": ["source-1"]}),))

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected failure")

    if failed_step == "associations":
        monkeypatch.setattr(source_changes.knowledge_store, "mark_physical_association_invalid", fail)
    else:
        monkeypatch.setattr(source_changes.repository, "create_side_effect_task", fail)
    with pytest.raises(RuntimeError, match="injected failure"):
        source_changes.delete_source("source-1", "ws", f"failure-{failed_step}")

    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dw_datasources").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_runs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_change_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_side_effect_tasks").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM dw_source_tombstones").fetchone()[0] == 0
        validation = conn.execute("SELECT validation_json FROM dw_business_knowledge").fetchone()[0]
        assert json.loads(validation) == {}


def test_source_delete_rejects_other_selected_workspace(metadata, monkeypatch):
    _registered_source(metadata)
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: "other")
    with pytest.raises(workspace_context.WorkspaceContextError, match="WORKSPACE_CONTEXT_CONFLICT"):
        source_changes.delete_source("source-1", "ws", "operation-3")


def test_side_effect_worker_retries_before_resolving_event(metadata, monkeypatch):
    from datetime import datetime, timedelta, timezone

    _registered_source(metadata)
    deleted = source_changes.delete_source("source-1", "ws", "cleanup-1")
    attempts = []

    def clean(task, workspace_id, graph_adapter):
        attempts.append(task["target"])
        if task["target"] == "graph" and attempts.count("graph") == 1:
            raise RuntimeError("graph unavailable")

    monkeypatch.setattr(side_effects, "_clean", clean)
    now = datetime.now(timezone.utc)
    first = side_effects.run_pending("ws", now=now)
    assert sorted(item["status"] for item in first) == ["complete", "retry"]
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT status FROM dw_semantic_change_events WHERE event_id=?",
                            (deleted["event_id"],)).fetchone()[0] == "open"
    assert side_effects.run_pending("ws", now=now) == []
    second = side_effects.run_pending("ws", now=now + timedelta(minutes=2))
    assert [item["status"] for item in second] == ["complete"]
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT status FROM dw_semantic_change_events WHERE event_id=?",
                            (deleted["event_id"],)).fetchone()[0] == "resolved"
    assert side_effects.run_pending("ws", now=now + timedelta(minutes=3)) == []


def test_readdress_hides_old_snapshot_before_index_cleanup(metadata, monkeypatch):
    from dataswarm.knowledge.engine.semantic import vector_store

    _registered_source(metadata)
    snapshot = MetadataSnapshot("old-snapshot", "old-run", DataSourceMeta("source-1", "sqlite", ""))
    snapshot.scope["binding_generation"] = 1
    repository.save_snapshot(snapshot, "published")
    assert repository.latest_published_snapshot("source-1") is not None
    source_changes.readdress_source("source-1", "ws", {}, "sqlite://new.db", "", "move-hidden")
    assert repository.latest_published_snapshot("source-1") is None
    monkeypatch.setattr(vector_store, "_faiss_store", lambda workspace_id: pytest.fail("stale index read"))
    assert vector_store.recall("ws", "source-1", "orders")["tables"] == []


def test_deleted_source_hides_snapshot_before_side_effects_finish(metadata, monkeypatch):
    from dataswarm.knowledge.engine.semantic import vector_store

    _registered_source(metadata)
    snapshot = MetadataSnapshot("deleted-snapshot", "old-run", DataSourceMeta("source-1", "sqlite", ""))
    repository.save_snapshot(snapshot, "published")
    deleted = source_changes.delete_source("source-1", "ws", "delete-stale-index")
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT status FROM dw_semantic_change_events WHERE event_id=?",
                            (deleted["event_id"],)).fetchone()[0] == "open"
    assert repository.latest_published_snapshot("source-1") is None
    monkeypatch.setattr(vector_store, "_faiss_store", lambda workspace_id: pytest.fail("stale index read"))
    assert vector_store.recall("ws", "source-1", "orders")["tables"] == []


def test_late_snapshot_publish_rejected_inside_write_transaction(metadata):
    _registered_source(metadata)
    snapshot = MetadataSnapshot("late-snapshot", "late-run", DataSourceMeta("source-1", "sqlite", ""))
    snapshot.scope["binding_generation"] = 1
    source_changes.readdress_source("source-1", "ws", {}, "sqlite://new.db", "", "move-publish")
    with pytest.raises(ValueError, match="source_generation_changed"):
        repository.save_snapshot(snapshot, "published", enforce_generation=True)
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dw_semantic_snapshots WHERE snapshot_id='late-snapshot'").fetchone()[0] == 0


def test_old_graph_cleanup_does_not_delete_new_generation():
    adapter = InMemorySemanticaAdapter()
    old = GraphProjection([GraphNode("old", "Table")], [])
    new = GraphProjection([GraphNode("new", "Table")], [])
    prefix = "physical/ws/source-1"
    adapter.publish(adapter.stage(f"{prefix}/generation-1", "old", old))
    adapter.publish(adapter.stage(f"{prefix}/generation-2", "new", new))
    adapter.delete_graph_nodes(f"{prefix}/generation-1")
    assert f"{prefix}/generation-2" in adapter.published_graphs
    assert f"{prefix}/generation-1" not in adapter.published_graphs


def test_late_knowledge_worker_cannot_publish_after_readdress(metadata):
    from dataswarm.knowledge.engine.knowledge import lifecycle

    _registered_source(metadata)
    token = lifecycle.SOURCE_BINDING.set(("ws", "source-1", 1, "physical:key"))
    try:
        lifecycle.check()
        source_changes.readdress_source("source-1", "ws", {}, "sqlite://new.db", "", "move-late")
        with pytest.raises(lifecycle.Superseded, match="generation changed"):
            lifecycle.check()
    finally:
        lifecycle.SOURCE_BINDING.reset(token)
