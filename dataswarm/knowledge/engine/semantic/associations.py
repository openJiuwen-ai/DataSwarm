# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Auditable physical associations for knowledge and glossary assets."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from dataswarm.knowledge.engine.common import timeutil
from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict


def _targets(scope: dict) -> list[tuple[str, str, str]]:
    explicit = scope.get("physical_associations") or []
    if explicit:
        return [(str(item["source_id"]), str(item["target_kind"]), str(item["target_id"]))
                for item in explicit]
    sources = scope.get("source_ids") or []
    if len(sources) == 1:
        source_id = sources[0]
        targets = [(source_id, kind, str(value)) for key, kind in
                   (("table_ids", "table"), ("column_ids", "column")) for value in scope.get(key) or []]
        return targets or [(source_id, "source", source_id)]
    # Legacy multi-source lists do not encode which target belongs to which source.
    return [(str(source_id), "source", str(source_id)) for source_id in sources]


def record_scope(conn: Any, workspace_id: str, asset_kind: str, asset_id: str, scope: dict,
                 *, explicit_write: bool = False) -> None:
    """Store explicit target pairs, or source-level provenance for ambiguous legacy scopes."""
    now = timeutil.now_iso()
    historical_sources = {row["source_id"] for row in _fetch_dicts(
        conn, "SELECT DISTINCT source_id FROM dw_physical_associations WHERE workspace_id=? "
        "AND asset_kind=? AND asset_id=?", (workspace_id, asset_kind, asset_id))}
    for source_id, target_kind, target_id in _targets(scope):
        if not explicit_write and source_id in historical_sources:
            continue
        source = _fetch_one_dict(conn, "SELECT binding_generation FROM dw_datasources "
                                 "WHERE workspace_id=? AND source_id=?", (workspace_id, source_id))
        if not source:
            continue
        generation = int(source["binding_generation"])
        identity = json.dumps([workspace_id, asset_kind, asset_id, source_id, generation,
                               target_kind, target_id], ensure_ascii=False)
        association_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        if _fetch_one_dict(conn, "SELECT association_id FROM dw_physical_associations WHERE association_id=?",
                           (association_id,)):
            continue
        _exec(conn, "INSERT INTO dw_physical_associations "
              "(association_id,workspace_id,asset_kind,asset_id,source_id,binding_generation,"
              "target_kind,target_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (association_id, workspace_id, asset_kind, asset_id, source_id, generation,
               target_kind, target_id, "active", now, now))


def invalidate(conn: Any, workspace_id: str, source_id: str, generation: int,
               event_id: str, reason: str, target_kind: str = "", target_id: str = "") -> int:
    """Mark matching associations invalid while retaining every original row."""
    conditions = ["workspace_id=?", "source_id=?", "binding_generation=?", "status='active'"]
    args: list[Any] = [workspace_id, source_id, generation]
    if target_kind:
        conditions.append("target_kind=?")
        args.append(target_kind)
    if target_id:
        conditions.append("target_id=?")
        args.append(target_id)
    rows = _fetch_dicts(conn, "SELECT association_id FROM dw_physical_associations WHERE "
                        + " AND ".join(conditions), tuple(args))
    for row in rows:
        _exec(conn, "UPDATE dw_physical_associations SET status='invalid',invalid_reason=?,"
              "invalid_event_id=?,updated_at=? WHERE association_id=?",
              (reason, event_id, timeutil.now_iso(), row["association_id"]))
    return len(rows)


def invalidate_physical(conn: Any, workspace_id: str, source_id: str, generation: int,
                        event_id: str, reason: str, target_kind: str, target_ids: set[str]) -> int:
    """Invalidate a removed table/column and ambiguous source-only provenance."""
    rows = _fetch_dicts(conn, "SELECT association_id,target_kind,target_id FROM dw_physical_associations "
                        "WHERE workspace_id=? AND source_id=? AND binding_generation=? AND status='active'",
                        (workspace_id, source_id, generation))
    matched = []
    for row in rows:
        kind, target = row["target_kind"], row["target_id"]
        if target.startswith(("col:", "tbl:", "view:")):
            target = target.split(":", 3)[-1]
        if kind == "source" or kind == target_kind and target in target_ids:
            matched.append(row["association_id"])
        elif target_kind == "table" and kind == "column" and any(
                target.startswith(f"{table}.") for table in target_ids):
            matched.append(row["association_id"])
    for association_id in matched:
        _exec(conn, "UPDATE dw_physical_associations SET status='invalid',invalid_reason=?,"
              "invalid_event_id=?,updated_at=? WHERE association_id=?",
              (reason, event_id, timeutil.now_iso(), association_id))
    return len(matched)


def _project_scope(scope: dict, rows: list[dict]) -> dict:
    """Merge valid physical targets into ``scope`` (shared by live and release reads)."""
    if not rows:
        if scope.get("source_ids") or scope.get("physical_associations"):
            return {**scope, "source_ids": [], "table_ids": [], "column_ids": [],
                    "physical_associations": []}
        return scope
    result = dict(scope)
    result["source_ids"] = sorted({row["source_id"] for row in rows})
    for kind, key in (("table", "table_ids"), ("column", "column_ids")):
        targets = {row["target_id"] for row in rows if row["target_kind"] == kind}
        result[key] = sorted(targets)
    result["physical_associations"] = [
        {"source_id": row["source_id"], "target_kind": row["target_kind"], "target_id": row["target_id"]}
        for row in rows
    ]
    return result


def _pinned_rows(conn: Any, workspace_id: str, asset_kind: str, asset_id: str) -> list[dict]:
    """Release 内容里的关联行，按活表数据源启用状态与代际过滤（物理现实）。"""
    from ..release import context as release_context
    from ..release import reader

    pin = release_context.current()
    if pin is None:
        return []
    pin_workspace, release_id = pin
    enabled = {
        str(row["source_id"]): int(row.get("binding_generation") or 0)
        for row in _fetch_dicts(
            conn, "SELECT source_id,binding_generation FROM dw_datasources WHERE workspace_id=? AND enabled=1",
            (workspace_id,),
        )
    }
    rows: list[dict] = []
    for row in reader.rows(pin_workspace, release_id, "physical_associations"):
        if str(row.get("workspace_id") or pin_workspace) != workspace_id:
            continue
        if row.get("asset_kind") != asset_kind or row.get("asset_id") != asset_id:
            continue
        source_id = str(row.get("source_id") or "")
        if source_id not in enabled:
            continue
        generation = row.get("binding_generation")
        if generation is not None and int(generation) != enabled[source_id]:
            continue
        rows.append(dict(row, source_id=source_id))
    return rows


def active_scope(conn: Any, workspace_id: str, asset_kind: str, asset_id: str, scope: dict) -> dict:
    """Project current valid physical targets without modifying audit scope."""
    from ..release import context as release_context

    if release_context.is_pinned():
        own = conn is None
        c = conn or _connect()
        try:
            rows = [row for row in _pinned_rows(c, workspace_id, asset_kind, asset_id)
                    if str(row.get("status") or "") == "active"]
        finally:
            if own:
                c.close()
    else:
        own = conn is None
        c = conn or _connect()
        try:
            rows = _fetch_dicts(c, "SELECT a.source_id,a.target_kind,a.target_id FROM dw_physical_associations a "
                                "JOIN dw_datasources s ON s.source_id=a.source_id AND s.workspace_id=a.workspace_id "
                                "AND s.binding_generation=a.binding_generation AND s.enabled=1 WHERE a.workspace_id=? AND a.asset_kind=? "
                                "AND a.asset_id=? AND a.status='active'",
                                (workspace_id, asset_kind, asset_id))
        finally:
            if own:
                c.close()
    return _project_scope(scope, rows)


def has_invalid(workspace_id: str, asset_kind: str, asset_id: str, *, conn: Any = None) -> bool:
    """Whether the asset has any invalid physical association (live table or pinned content)."""
    from ..release import context as release_context

    own = conn is None
    c = conn or _connect()
    try:
        if release_context.is_pinned():
            return any(str(row.get("status") or "") == "invalid"
                       for row in _pinned_rows(c, workspace_id, asset_kind, asset_id))
        row = _fetch_one_dict(
            c, "SELECT association_id FROM dw_physical_associations WHERE workspace_id=? "
               "AND asset_kind=? AND asset_id=? AND status='invalid' LIMIT 1",
            (workspace_id, asset_kind, asset_id),
        )
        return row is not None
    finally:
        if own:
            c.close()

