# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent cleanup of external semantic indexes after source deletion."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Any

from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict
from dataswarm.knowledge.engine.common import workspace_context

from . import repository, vector_store
from .semantica import from_environment, graph_projection_enabled

logger = logging.getLogger(__name__)
_running: set[str] = set()
_running_lock = threading.Lock()


def schedule(workspace_id: str) -> bool:
    """Start at most one nonblocking cleanup pass per workspace."""
    with _running_lock:
        if workspace_id in _running:
            return False
        _running.add(workspace_id)

    def work() -> None:
        try:
            run_pending(workspace_id)
        except Exception:
            logger.exception("semantic side effect cleanup failed for workspace %s", workspace_id)
        finally:
            with _running_lock:
                _running.discard(workspace_id)

    threading.Thread(target=work, name=f"semantic-cleanup-{workspace_id}", daemon=True).start()
    return True


def _clean(task: dict, workspace_id: str, graph_adapter: Any = None) -> None:
    source_id = task["source_id"]
    if task["target"] == "semantic_vector":
        from ..metrics import embedding

        embedding.invalidate_semantic_assets(workspace_id)
    elif task["target"] == "semantic_graph":
        if graph_adapter is None and not graph_projection_enabled():
            raise RuntimeError("graph_projection_disabled")
        from ..metrics import graph_projection, store as metric_store
        from ..knowledge import store as knowledge_store

        adapter = graph_adapter or from_environment()
        for asset in knowledge_store.list_assets(status="outdated"):
            adapter.delete_graph_nodes(f"knowledge/{workspace_id}/{asset['asset_id']}")
        if metric_store.list_effective_published(workspace_id):
            graph_projection.reproject_workspace(workspace_id, adapter=adapter)
        else:
            adapter.delete_graph_nodes(graph_projection.metrics_namespace(workspace_id))
    elif task["target"] == "vector":
        vector_store.delete_source_vectors(workspace_id, source_id)
    elif task["target"] == "graph":
        if graph_adapter is None and not graph_projection_enabled():
            return
        adapter = graph_adapter or from_environment()
        prefix = f"physical/{workspace_id}/{source_id}"
        adapter.delete_graph_nodes(prefix)
        conn = _connect(workspace_context.resolve(workspace_id).metadata_db_ref)
        try:
            row = _fetch_one_dict(conn, "SELECT binding_generation AS generation "
                                  "FROM dw_source_tombstones WHERE workspace_id=? AND source_id=?",
                                  (workspace_id, source_id))
        finally:
            conn.close()
        for generation in range(1, int((row or {}).get("generation") or 1) + 1):
            adapter.delete_graph_nodes(f"{prefix}/generation-{generation}")
    else:
        raise ValueError(f"unknown semantic side effect target: {task['target']}")


def run_pending(workspace_id: str, *, graph_adapter: Any = None, limit: int = 20,
                now: datetime | None = None) -> list[dict]:
    """Retry due cleanup tasks and resolve events only after every target completes."""
    token = workspace_context.set_current(workspace_id)
    try:
        return _run_pending(workspace_id, graph_adapter=graph_adapter, limit=limit, now=now)
    finally:
        workspace_context.reset(token)


def _run_pending(workspace_id: str, *, graph_adapter: Any, limit: int, now: datetime | None) -> list[dict]:
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    context = workspace_context.resolve(workspace_id)
    ensure_system_schema(context.metadata_db_ref)
    now = (now or datetime.now(timezone.utc)).astimezone()
    now_text = now.isoformat(timespec="seconds")
    stale_at = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    conn = _connect(context.metadata_db_ref)
    try:
        tasks = _fetch_dicts(conn, "SELECT t.* FROM dw_semantic_side_effect_tasks t "
                             "LEFT JOIN dw_source_tombstones s ON s.operation_id=t.operation_id "
                             "LEFT JOIN dw_datasources d ON d.source_id=t.source_id "
                             "WHERE (s.workspace_id=? OR d.workspace_id=?) AND t.status IN ('pending','retry','running') "
                             "AND (t.status='pending' OR t.status='retry' AND t.next_retry_at<=? "
                             "OR t.status='running' AND t.updated_at<=?) "
                             "ORDER BY t.created_at,t.task_id LIMIT ?",
                             (workspace_id, workspace_id, now_text, stale_at, limit))
    finally:
        conn.close()
    outcomes = []
    for task in tasks:
        conn = _connect(context.metadata_db_ref)
        try:
            _exec(conn, "BEGIN IMMEDIATE" if context.metadata_db_ref.startswith("sqlite://")
                  else "START TRANSACTION")
            claimed = _exec(conn, "UPDATE dw_semantic_side_effect_tasks SET status='running',"
                            "attempts=attempts+1,updated_at=? WHERE task_id=? AND "
                            "(status='pending' OR status='retry' AND next_retry_at<=? "
                            "OR status='running' AND updated_at<=?)",
                            (now_text, task["task_id"], now_text, stale_at))
            conn.commit()
        finally:
            conn.close()
        if int(getattr(claimed, "rowcount", 0) or 0) != 1:
            continue
        try:
            _clean(task, workspace_id, graph_adapter)
        except Exception as exc:
            retry_at = (now + timedelta(seconds=min(3600, 2 ** min(task["attempts"] + 1, 10)))).isoformat(
                timespec="seconds")
            conn = _connect(context.metadata_db_ref)
            try:
                repository.update_side_effect_task(task["task_id"], "retry", error=type(exc).__name__,
                                                   retry_at=retry_at, conn=conn)
                conn.commit()
            finally:
                conn.close()
            outcomes.append({"task_id": task["task_id"], "status": "retry"})
            continue
        conn = _connect(context.metadata_db_ref)
        try:
            repository.update_side_effect_task(task["task_id"], "complete", conn=conn)
            remaining = _fetch_one_dict(conn, "SELECT COUNT(*) AS count FROM dw_semantic_side_effect_tasks "
                                        "WHERE event_id=? AND status!='complete'", (task["event_id"],))
            if int(remaining["count"]) == 0:
                _exec(conn, "UPDATE dw_semantic_change_events SET status='resolved',resolved_at=? "
                      "WHERE event_id=?", (now_text, task["event_id"]))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        outcomes.append({"task_id": task["task_id"], "status": "complete"})
    return outcomes
