# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Propagate dangerous physical changes to explicitly bound metrics."""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from dataswarm.knowledge.engine.common import timeutil, workspace_context
from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict
from dataswarm.knowledge.engine.metrics import store as metric_store
from dataswarm.knowledge.engine.metrics.model import BINDING_FAILED

from . import associations
from .fingerprint import ChangeEvent

logger = logging.getLogger(__name__)


def propagate(source_id: str, events: list[ChangeEvent], datasource_ref: str = "", *,
              conn: Any = None) -> list[dict]:
    """Apply dangerous physical impact in one metadata transaction."""
    if not any(event.change_type in {"removed", "type_changed", "readdressed"} and
               (_parse_physical_id(event.object_id) or event.object_kind == "source") for event in events):
        return []
    own = conn is None
    conn = conn or _connect()
    try:
        results = _propagate_in_transaction(source_id, events, datasource_ref, conn)
        if own:
            conn.commit()
        return results
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()


def _propagate_in_transaction(source_id: str, events: list[ChangeEvent], datasource_ref: str,
                              conn: Any) -> list[dict]:
    results: list[dict] = []
    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    options = {"conn": conn}
    for event in events:
        parsed = _parse_physical_id(event.object_id)
        source_event = event.object_kind == "source" and event.change_type in {"removed", "readdressed"}
        if event.change_type not in {"removed", "type_changed", "readdressed"} or not (parsed or source_event):
            continue
        affected_revisions: set[str] = set()
        for definition in metric_store.list_defs(workspace_id, **options):
            for revision in metric_store.list_revisions(definition.metric_id, **options):
                for binding in metric_store.list_bindings(revision.revision_id, **options):
                    if datasource_ref and binding.datasource_ref != datasource_ref:
                        continue
                    if not source_event:
                        if binding.source_table not in {parsed["table"], parsed["fqn"]}:
                            continue
                        if parsed.get("column") and parsed["column"] not in {column.split(".")[-1] for column in binding.columns}:
                            continue
                    if source_event:
                        reason = f"数据源 {source_id} 已删除或改址，旧物理绑定失效"
                    elif parsed.get("column"):
                        reason = f"列 {parsed['column']} 已删除或改变类型"
                    else:
                        label = "视图" if event.object_kind == "view" else "表"
                        reason = f"{label} {parsed['fqn']} 已删除或改变类型"
                    metric_store.update_binding_status(binding.binding_id, BINDING_FAILED,
                                                       verify_detail=reason, **options)
                    affected_revisions.add(revision.revision_id)
                    results.append(_save_alert(source_id, event, definition.metric_id, reason, **options))
        if parsed and event.change_type in {"removed", "type_changed"}:
            source = _fetch_one_dict(conn, "SELECT binding_generation FROM dw_datasources "
                                     "WHERE workspace_id=? AND source_id=?", (workspace_id, source_id))
            if not source:
                from .availability_impact import apply

                results.extend(apply(conn, workspace_id, source_id, event, affected_revisions, parsed))
                continue
            for kind, table, id_field in (("knowledge", "dw_business_knowledge", "asset_id"),
                                          ("term", "dw_ontology_terms", "term_id")):
                sql = f"SELECT {id_field},scope_json FROM {table}"
                if kind == "knowledge":
                    sql += " WHERE workspace_id=?"
                rows = _fetch_dicts(conn, sql, (workspace_id,) if kind == "knowledge" else ())
                for row in rows:
                    associations.record_scope(conn, workspace_id, kind, row[id_field],
                                              json.loads(row["scope_json"] or "{}"))
            target_kind = "column" if parsed.get("column") else "table"
            target_ids = {parsed["fqn"], parsed["table"]}
            if parsed.get("column"):
                target_ids = {f"{table}.{parsed['column']}" for table in target_ids}
            target_ids.add(event.object_id)
            associations.invalidate_physical(conn, workspace_id, source_id,
                                             int(source["binding_generation"]), event.event_key,
                                             f"{target_kind}_invalid", target_kind, target_ids)
            metric_store.revoke_verified_sql_for_source(source_id, f"{target_kind}_invalid", conn=conn)
        from .availability_impact import apply

        results.extend(apply(conn, workspace_id, source_id, event, affected_revisions, parsed))
    try:
        from ..release import binding as release_binding

        unbound = release_binding.invalidate_for_events(conn, workspace_id, source_id, events)
        if unbound:
            logger.info("[release] 物理变更使 Binding 无法使用 source=%s releases=%s", source_id, unbound)
    except Exception as exc:  # noqa: BLE001 - 失败状态持久化，等待后台重试
        queued = release_binding.enqueue_retry_for_events(conn, workspace_id, source_id, events)
        logger.warning("[release] Binding 状态更新失败，已登记重试 source=%s releases=%s error=%s",
                       source_id, queued, type(exc).__name__)
    return results


def _parse_physical_id(object_id: str) -> dict[str, str] | None:
    prefix, _, suffix = object_id.partition(":")
    if prefix not in {"tbl", "view", "col"}:
        return None
    parts = suffix.split(":", 2)
    if len(parts) != 3:
        return None
    location = parts[2].split(".")
    if prefix == "col" and len(location) >= 3:
        database, table, column = location[0], location[1], ".".join(location[2:])
        return {"database": database, "table": table, "column": column, "fqn": f"{database}.{table}"}
    if len(location) >= 2:
        database, table = location[0], ".".join(location[1:])
        return {"database": database, "table": table, "fqn": f"{database}.{table}"}
    return None


def _save_alert(source_id: str, event: ChangeEvent, metric_id: str, reason: str, *,
                conn: Any = None) -> dict:
    raw = f"{event.event_key}|{metric_id}|{reason}"
    alert_id = "semantic-alert:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    message = f"物理对象 {event.object_id} 发生 {event.change_type}，指标 {metric_id} 绑定校验失败：{reason}"
    own = conn is None
    conn = conn or _connect()
    try:
        existing = _fetch_one_dict(conn, "SELECT * FROM dw_semantic_alerts WHERE alert_id=?", (alert_id,))
        if not existing:
            _exec(
                conn,
                "INSERT INTO dw_semantic_alerts "
                "(alert_id,event_id,source_id,metric_id,severity,message,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (alert_id, event.event_key, source_id, metric_id, event.severity, message, "open",
                 timeutil.now_iso()),
            )
            if own:
                conn.commit()
            existing = _fetch_one_dict(conn, "SELECT * FROM dw_semantic_alerts WHERE alert_id=?", (alert_id,))
        return existing or {"alert_id": alert_id, "metric_id": metric_id, "status": "open"}
    finally:
        if own:
            conn.close()


def list_alerts(source_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict]:
    """List semantic impact alerts."""
    conditions: list[str] = []
    params: list[object] = []
    if source_id:
        conditions.append("source_id=?")
        params.append(source_id)
    if status:
        conditions.append("status=?")
        params.append(status)
    sql = "SELECT * FROM dw_semantic_alerts"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(max(1, min(limit, 500)))
    conn = _connect()
    try:
        return _fetch_dicts(conn, sql, tuple(params))
    finally:
        conn.close()
