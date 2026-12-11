# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Atomic metadata impact for a source lifecycle operation."""

from __future__ import annotations

import json
import uuid

from dataswarm.knowledge.engine.common import timeutil
from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict
from dataswarm.knowledge.engine.common import workspace_context

from ..datasource import store as source_store
from ..knowledge import store as knowledge_store
from ..metrics import store as metric_store
from . import associations, impact, repository
from .fingerprint import ChangeEvent


def _invalidate_associations(conn, workspace_id: str, source_id: str, generation: int,
                             event_id: str, reason: str) -> None:
    for row in _fetch_dicts(conn, "SELECT asset_id,scope_json FROM dw_business_knowledge WHERE workspace_id=?",
                            (workspace_id,)):
        scope = json.loads(row["scope_json"] or "{}")
        associations.record_scope(conn, workspace_id, "knowledge", row["asset_id"], scope)
        if source_id in scope.get("source_ids", []):
            knowledge_store.mark_physical_association_invalid(row["asset_id"], source_id, reason, conn=conn)
    for row in _fetch_dicts(conn, "SELECT term_id,scope_json FROM dw_ontology_terms"):
        scope = json.loads(row["scope_json"] or "{}")
        associations.record_scope(conn, workspace_id, "term", row["term_id"], scope)
        if source_id not in scope.get("source_ids", []):
            continue
        invalid = scope.setdefault("invalid_source_associations", {})
        invalid[source_id] = reason
        _exec(conn, "UPDATE dw_ontology_terms SET scope_json=?,updated_at=? WHERE term_id=?",
              (json.dumps(scope, ensure_ascii=False), timeutil.now_iso(), row["term_id"]))
    associations.invalidate(conn, workspace_id, source_id, generation, event_id, reason)
    metric_store.revoke_verified_sql_for_source(source_id, reason, conn=conn)


def delete_source(source_id: str, workspace_id: str, operation_id: str = "") -> dict:
    """Commit registration removal and all synchronous metadata effects together."""
    active_id = workspace_context.selected_workspace_id()
    if active_id and active_id != workspace_id:
        raise workspace_context.WorkspaceContextError("WORKSPACE_CONTEXT_CONFLICT")
    operation_id = operation_id or f"source-delete:{uuid.uuid4().hex}"
    context = workspace_context.resolve(workspace_id)
    if workspace_context.is_yaml_workspace(workspace_id):
        raise ValueError("YAML workspaces cannot own managed sources")
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ensure_system_schema(context.metadata_db_ref)
    source_store.ensure_table(context.metadata_db_ref)
    conn = _connect(context.metadata_db_ref)
    try:
        if context.metadata_db_ref.startswith("sqlite://"):
            _exec(conn, "BEGIN IMMEDIATE")
        else:
            _exec(conn, "START TRANSACTION")
        # Take the source lock before the first consistent read. Under MySQL's
        # repeatable-read isolation a snapshot opened before this lock could
        # miss a publication that committed while the lock was being acquired.
        lock = "" if context.metadata_db_ref.startswith("sqlite://") else " FOR UPDATE"
        row = _fetch_one_dict(conn, "SELECT * FROM dw_datasources WHERE source_id=? AND workspace_id=?" + lock,
                              (source_id, workspace_id))
        previous = _fetch_one_dict(conn, "SELECT * FROM dw_semantic_runs WHERE run_id=?", (operation_id,))
        if previous:
            if previous["source_id"] != source_id or previous["trigger_type"] != "source_delete":
                raise ValueError("operation_id belongs to another operation")
            event = _fetch_one_dict(conn, "SELECT * FROM dw_semantic_change_events WHERE run_id=?", (operation_id,))
            conn.rollback()
            return {"ok": True, "source_id": source_id, "operation_id": operation_id,
                    "event_id": (event or {}).get("event_id"), "idempotent": True,
                    "side_effect_status": (event or {}).get("status", "open")}
        if not row:
            raise ValueError("source is unavailable in the current workspace")
        event = ChangeEvent(f"source:{operation_id}:{source_id}", "source", "removed", "high")
        now = timeutil.now_iso()
        repository.create_run(operation_id, source_id, "source_delete", {"workspace_id": workspace_id},
                              operation_id=operation_id, conn=conn)
        repository.save_change_events(operation_id, source_id, [event], operation_id=operation_id, conn=conn)
        _exec(conn, "UPDATE dw_semantic_snapshots SET status='archived' "
              "WHERE source_id=? AND status='published'", (source_id,))
        impact.propagate(source_id, [event], row["db_ref"], conn=conn)
        _invalidate_associations(conn, workspace_id, source_id, int(row["binding_generation"]),
                                 event.event_key, "source_deleted")
        _exec(conn, "DELETE FROM dw_datasources WHERE source_id=? AND workspace_id=?", (source_id, workspace_id))
        _exec(conn, "INSERT INTO dw_source_tombstones "
              "(source_id,workspace_id,physical_key,binding_generation,operation_id,deleted_at) "
              "VALUES (?,?,?,?,?,?)",
              (source_id, workspace_id, row["physical_key"], row["binding_generation"], operation_id, now))
        for target in ("vector", "graph"):
            repository.create_side_effect_task(event.event_key, operation_id, source_id, target, conn=conn)
        _exec(conn, "UPDATE dw_semantic_runs SET status='impact_committed',finished_at=? WHERE run_id=?",
              (now, operation_id))
        conn.commit()
        return {"ok": True, "source_id": source_id, "operation_id": operation_id,
                "event_id": event.event_key, "side_effect_status": "pending"}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def readdress_source(source_id: str, workspace_id: str, config: dict, db_ref: str,
                     description: str, operation_id: str = "") -> dict:
    """Atomically retire old physical dependencies and advance the source generation."""
    from ..knowledge.lifecycle import source_key

    active_id = workspace_context.selected_workspace_id()
    if active_id and active_id != workspace_id:
        raise workspace_context.WorkspaceContextError("WORKSPACE_CONTEXT_CONFLICT")
    context = workspace_context.resolve(workspace_id)
    if workspace_context.is_yaml_workspace(workspace_id):
        raise ValueError("YAML workspaces cannot own managed sources")
    operation_id = operation_id or f"source-readdress:{uuid.uuid4().hex}"
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ensure_system_schema(context.metadata_db_ref)
    conn = _connect(context.metadata_db_ref)
    try:
        _exec(conn, "BEGIN IMMEDIATE" if context.metadata_db_ref.startswith("sqlite://") else "START TRANSACTION")
        lock = "" if context.metadata_db_ref.startswith("sqlite://") else " FOR UPDATE"
        row = _fetch_one_dict(conn, "SELECT * FROM dw_datasources WHERE source_id=? AND workspace_id=?" + lock,
                              (source_id, workspace_id))
        prior = _fetch_one_dict(conn, "SELECT * FROM dw_semantic_runs WHERE run_id=?", (operation_id,))
        if prior:
            if prior["source_id"] != source_id or prior["trigger_type"] != "source_readdress":
                raise ValueError("operation_id belongs to another operation")
            conn.rollback()
            return {"ok": True, "source_id": source_id, "operation_id": operation_id,
                    "idempotent": True}
        if not row:
            raise ValueError("source is unavailable in the current workspace")
        physical_key = source_key(db_ref)
        if physical_key == row["physical_key"]:
            raise ValueError("physical address is unchanged")
        duplicate = _fetch_one_dict(conn, "SELECT source_id FROM dw_datasources WHERE workspace_id=? "
                                    "AND physical_key=?", (workspace_id, physical_key))
        if duplicate:
            raise ValueError(f"physical database already registered in workspace: {duplicate['source_id']}")
        event = ChangeEvent(f"source:{operation_id}:{source_id}", "source", "readdressed", "high")
        now = timeutil.now_iso()
        repository.create_run(operation_id, source_id, "source_readdress", {"workspace_id": workspace_id},
                              operation_id=operation_id, conn=conn)
        repository.save_change_events(operation_id, source_id, [event], operation_id=operation_id, conn=conn)
        _exec(conn, "UPDATE dw_semantic_snapshots SET status='archived' WHERE source_id=? AND status='published'",
              (source_id,))
        impact.propagate(source_id, [event], row["db_ref"], conn=conn)
        _invalidate_associations(conn, workspace_id, source_id, int(row["binding_generation"]),
                                 event.event_key, "source_readdressed")
        _exec(conn, "UPDATE dw_datasources SET physical_key=?,config=?,db_ref=?,description=?,"
              "binding_generation=binding_generation+1,current_snapshot_id='',config_version=config_version+1,"
              "updated_at=? WHERE source_id=? AND workspace_id=?",
              (physical_key, json.dumps(config, ensure_ascii=False), db_ref, description, now,
               source_id, workspace_id))
        _exec(conn, "UPDATE dw_semantic_runs SET status='impact_committed',finished_at=? WHERE run_id=?",
              (now, operation_id))
        conn.commit()
        return {"ok": True, "source_id": source_id, "operation_id": operation_id,
                "event_id": event.event_key, "binding_generation": int(row["binding_generation"]) + 1}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
