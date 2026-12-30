# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-local binding of portable Release physical contracts."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

from ..common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _is_sqlite_conn, _now
from ..datasource import store as datasource_store
from ..semantic import repository
from . import binding_store, protocol

READY = binding_store.READY
UNBOUND = binding_store.UNBOUND


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _type_compatible(expected: str, actual: str) -> bool:
    expected = _norm(expected).lower().split("(")[0].strip()
    actual = _norm(actual).lower().split("(")[0].strip()
    if not expected or expected == actual:
        return True
    groups = (
        ({"number", "numeric", "decimal", "integer", "int", "smallint", "tinyint", "bigint", "float", "double", "real"}),
        ({"string", "text", "varchar", "char"}),
        ({"boolean", "bool"}),
        ({"date", "datetime", "timestamp"}),
    )
    return any(expected in group and actual in group for group in groups)


def _refs(document: Mapping[str, Any]) -> list[dict[str, str]]:
    contract = document.get("physical_contract") or {}
    out: list[dict[str, str]] = []
    for source in contract.get("sources") or []:
        source_name = str(source.get("source") or "").strip()
        for raw in source.get("refs") or []:
            ref = protocol.normalize_ref(raw)
            ref.setdefault("source", source_name)
            identity = json.dumps([ref.get(key, "") for key in protocol.PHYSICAL_KEYS])
            ref["ref_id"] = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
            ref["source_name"] = source_name
            out.append(ref)
    return list({item["ref_id"]: item for item in out}.values())


def resolve(document: Mapping[str, Any], workspace_id: str, *,
            sources: list[dict[str, Any]] | None = None,
            snapshot_loader: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """Resolve all physical refs against current registered sources and snapshots."""
    protocol.validate_document(document)
    source_rows = sources if sources is not None else datasource_store.list_sources_readonly(workspace_id)
    by_source = {str(row.get("source_id") or ""): row for row in source_rows}
    load_snapshot = snapshot_loader or repository.latest_published_snapshot
    resolved: list[dict[str, Any]] = []
    snapshots = {}
    for ref in _refs(document):
        source_name = ref["source_name"]
        source = by_source.get(source_name)
        if not source or not source.get("enabled", True):
            return {"status": UNBOUND, "reason_code": "SOURCE_NOT_FOUND" if not source else "SOURCE_DISABLED",
                    "reason_detail": f"无法绑定数据源 {source_name}", "refs": resolved}
        if source_name not in snapshots:
            snapshots[source_name] = load_snapshot(source_name)
        snapshot = snapshots[source_name]
        if snapshot is None:
            return {"status": UNBOUND, "reason_code": "SNAPSHOT_NOT_AVAILABLE",
                    "reason_detail": f"数据源 {source_name} 没有已发布物理 Snapshot", "refs": resolved}
        if (snapshot.source.source_id != source_name or
                int(snapshot.scope.get("binding_generation") or 1) != int(source.get("binding_generation") or 1)):
            return {"status": UNBOUND, "reason_code": "SOURCE_GENERATION_CHANGED",
                    "reason_detail": f"数据源 {source_name} 已变化，已发布快照与当前来源不一致", "refs": resolved}
        if not ref.get("table"):
            resolved.append({**ref, "resolved_source_id": source["source_id"],
                             "resolved_snapshot_id": snapshot.snapshot_id,
                             "resolved_generation": source.get("binding_generation")})
            continue
        tables = [table for table in snapshot.tables if table.status == "active"
                  and _norm(table.name) == _norm(ref.get("table"))
                  and (not ref.get("database") or _norm(table.database) == _norm(ref.get("database")))]
        if len(tables) != 1:
            code = "TABLE_NOT_FOUND" if not tables else "AMBIGUOUS_PHYSICAL_REF"
            return {"status": UNBOUND, "reason_code": code,
                    "reason_detail": f"无法唯一绑定 {source_name}.{ref.get('database')}.{ref.get('table')}",
                    "refs": resolved}
        table = tables[0]
        item = {**ref, "resolved_source_id": source["source_id"], "resolved_table_id": table.node_id,
                "resolved_snapshot_id": snapshot.snapshot_id,
                "resolved_generation": source.get("binding_generation")}
        if ref.get("column"):
            columns = [column for column in table.columns if column.status == "active"
                       and _norm(column.name) == _norm(ref["column"])]
            if len(columns) != 1:
                return {"status": UNBOUND, "reason_code": "COLUMN_NOT_FOUND",
                        "reason_detail": f"无法绑定 {source_name}.{ref.get('database')}.{ref.get('table')}.{ref.get('column')}",
                        "refs": resolved}
            column = columns[0]
            item["resolved_column_id"] = column.node_id
            expected = _norm(ref.get("logical_type"))
            actual = _norm(column.data_type or column.column_type)
            if expected and not _type_compatible(expected, actual):
                return {"status": UNBOUND, "reason_code": "TYPE_INCOMPATIBLE",
                        "reason_detail": f"列 {column.name} 类型不兼容：期望 {ref['logical_type']}，实际 {column.data_type or column.column_type}",
                        "refs": resolved}
        resolved.append(item)
    return {"status": READY, "reason_code": "", "reason_detail": "", "refs": resolved}


def bind_in_transaction(document: Mapping[str, Any], release_id: str, workspace_id: str, conn: Any) -> dict[str, Any]:
    """Resolve and persist one Binding using the caller's metadata transaction.

    Args:
        document: Validated semantic Release document.
        release_id: Installed Release identity.
        workspace_id: Target Workspace identity.
        conn: Caller-owned metadata transaction connection.
    Returns:
        Binding result with status, reason and resolved refs.
    """
    names = sorted({ref["source_name"] for ref in _refs(document)})
    marks = ",".join("?" * len(names))
    lock = "" if _is_sqlite_conn(conn) else " FOR UPDATE"
    sources = _fetch_dicts(conn, "SELECT source_id,enabled,binding_generation FROM dw_datasources "
                           f"WHERE workspace_id=? AND source_id IN ({marks}) ORDER BY source_id" + lock,
                           (workspace_id, *names)) if names else []

    def load(source_id: str):
        row = _fetch_one_dict(conn, "SELECT snapshot_json FROM dw_semantic_snapshots WHERE source_id=? "
                             "AND status='published' ORDER BY published_at DESC,created_at DESC,snapshot_id DESC LIMIT 1",
                             (source_id,))
        if not row:
            return None
        return repository.MetadataSnapshot.from_dict(json.loads(row["snapshot_json"]))

    result = resolve(document, workspace_id, sources=sources, snapshot_loader=load)
    _exec(conn, "UPDATE dw_workspace_release_binding_jobs SET status='superseded',updated_at=? "
          "WHERE workspace_id=? AND release_id=? AND status IN ('queued','retry')", (_now(), workspace_id, release_id))
    binding_store.replace_refs(conn, workspace_id, release_id, result["refs"])
    binding_store.upsert(conn, workspace_id=workspace_id, release_id=release_id,
                         status=result["status"], reason_code=result["reason_code"],
                         reason_detail=result["reason_detail"],
                         bound_at=_now() if result["status"] == READY else None)
    return {"workspace_id": workspace_id, "release_id": release_id, **result}


def bind(document: Mapping[str, Any], release_id: str, workspace_id: str) -> dict[str, Any]:
    """Synchronously resolve and persist one Binding.

    Args:
        document: Validated semantic Release document.
        release_id: Installed Release identity.
        workspace_id: Target Workspace identity.
    Returns:
        Binding result with status, reason and resolved refs.
    """
    conn = _connect()
    try:
        _exec(conn, "BEGIN IMMEDIATE" if _is_sqlite_conn(conn) else "START TRANSACTION")
        try:
            result = bind_in_transaction(document, release_id, workspace_id, conn)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()


def _parse_event_object(object_id: str) -> dict[str, str] | None:
    prefix, _, rest = str(object_id or "").partition(":")
    if prefix not in {"tbl", "view", "col"}:
        return None
    parts = rest.split(":", 2)
    if len(parts) != 3:
        return None
    _source_type, source_id, location = parts
    bits = location.split(".")
    if prefix == "col" and len(bits) >= 3:
        return {"kind": "column", "source_id": source_id, "database": bits[0],
                "table": bits[1], "column": ".".join(bits[2:])}
    if len(bits) >= 2:
        return {"kind": "table", "source_id": source_id, "database": bits[0], "table": ".".join(bits[1:]),
                "column": ""}
    return None


def _event_matches_ref(ref: Mapping[str, Any], source_id: str, event: Any) -> bool:
    if str(ref.get("source_name") or "") != source_id:
        return False
    if getattr(event, "object_kind", "") == "source":
        return getattr(event, "change_type", "") in {"removed", "readdressed"}
    identity = str(getattr(event, "object_id", ""))
    parsed = _parse_event_object(identity)
    if not parsed or parsed["source_id"] != source_id:
        return False
    column = _norm(ref.get("column_name"))
    is_column = parsed["kind"] == "column"
    if is_column and not column:
        return False
    resolved = ref.get("resolved_column_id" if is_column else "resolved_table_id")
    if resolved:
        if resolved != identity:
            return False
    elif (ref.get("database_name") != parsed["database"] or ref.get("table_name") != parsed["table"]
          or (is_column and parsed["column"] != column)):
        return False
    change_type = getattr(event, "change_type", "")
    if change_type == "removed":
        return True
    if change_type == "type_changed" and is_column:
        details = getattr(event, "details", None) or {}
        new_type = _norm(details.get("new_data_type") or details.get("new_column_type"))
        return bool(new_type) and not _type_compatible(_norm(ref.get("logical_type")), new_type)
    return False


def invalidate_for_events(conn: Any, workspace_id: str, source_id: str, events: list[Any]) -> list[str]:
    """Mark installed bindings unbound for confirmed physical changes.

    Release content is never read or modified.  The refs index is the only
    dependency lookup used by this path.
    """
    if not events:
        return []
    matches = _matching_refs(conn, workspace_id, source_id, events)
    affected = sorted(matches)
    for release_id in affected:
        matching, event = matches[release_id]
        name = ".".join(matching[key] for key in ("source_name", "table_name", "column_name") if matching[key])
        reason = f"物理引用 {name} 已确认不可用：{event.change_type}"
        binding_store.upsert(conn, workspace_id=workspace_id, release_id=release_id, status=UNBOUND,
                             reason_code="PHYSICAL_REFERENCE_UNAVAILABLE", reason_detail=reason)
    return affected


def _matching_refs(conn: Any, workspace_id: str, source_id: str, events: list[Any]) -> dict[str, tuple[dict, Any]]:
    refs = _fetch_dicts(conn, "SELECT r.* FROM dw_workspace_release_binding_refs r "
                        "JOIN dw_workspace_release_bindings b ON b.workspace_id=r.workspace_id "
                        "AND b.release_id=r.release_id WHERE r.workspace_id=? AND b.status=? AND r.source_name=?",
                        (workspace_id, READY, source_id))
    matches = {}
    for ref in refs:
        rid = ref["release_id"]
        if rid not in matches:
            for event in events:
                if _event_matches_ref(ref, source_id, event):
                    matches[rid] = (ref, event)
                    break
    return matches


def enqueue_retry_for_events(conn: Any, workspace_id: str, source_id: str, events: list[Any]) -> list[str]:
    """Persist retry jobs for bindings that may be affected by failed propagation."""
    matches = _matching_refs(conn, workspace_id, source_id, events)
    release_ids = sorted(matches)
    for release_id in release_ids:
        binding_store.queue_job(conn, workspace_id, release_id, str(matches[release_id][1].event_key),
                                "Binding 状态更新失败，等待重试")
    return release_ids
