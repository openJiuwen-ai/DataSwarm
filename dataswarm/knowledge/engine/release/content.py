# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Collect formal Working Copy rows and project them into the portable Release protocol."""
from __future__ import annotations

import json
from typing import Any

from ..common.meta_db import _connect, _fetch_dicts
from . import protocol


def _rows(table: str, order_by: str, where: str = "", params: tuple = ()) -> list[dict]:
    sql = f"SELECT * FROM {table}" + (f" WHERE {where}" if where else "") + f" ORDER BY {order_by}"
    conn = _connect()
    try:
        return _fetch_dicts(conn, sql, params)
    finally:
        conn.close()


def collect_rows(workspace_id: str) -> dict[str, list[dict]]:
    """Only collect formal assets. Local rows never go directly into a package."""
    definitions = _rows("dw_metric_defs", "metric_id", "workspace_id=? AND status!='archived' "
                        "AND current_revision_id IS NOT NULL AND current_revision_id != ''", (workspace_id,))
    current = {row["current_revision_id"] for row in definitions}
    revisions = [row for row in _rows("dw_metric_revisions", "revision_id", "workspace_id=? AND status='published'",
                                      (workspace_id,)) if row["revision_id"] in current]
    published_revision_ids = tuple(row["revision_id"] for row in revisions)
    assets: dict[str, list[dict]] = {
        # 术语删除是软删除（status=deprecated 落库）；正式口径只收 active——
        # 与消费侧一致（release_graph 装配、glossary release_view 默认都滤非 active），
        # 否则已删术语仍进发布内容、计数与口径声明（只含已发布口径）矛盾。
        "glossary_terms": _rows("dw_ontology_terms", "term_id", "status='active'"),
        "ontology_workbench": _rows("dw_ontology_workbench", "record_kind, record_id"),
        "semantic_join_status": _rows("dw_semantic_join_status", "join_node_id"),
        "metric_defs": definitions,
        "metric_revisions": revisions,
        "metric_bindings": _in_set("dw_metric_bindings", "binding_id", "revision_id", published_revision_ids),
        "metric_concept_map": _in_set("dw_metric_concept_map", "mapping_id", "revision_id", published_revision_ids),
        "knowledge_assets": _rows("dw_business_knowledge", "asset_id", "status='published' AND active=1"),
    }
    return {section: [row for row in rows if row.get("workspace_id", workspace_id) == workspace_id]
            for section, rows in assets.items()}


def _in_set(table: str, order_by: str, column: str, values: tuple[str, ...]) -> list[dict]:
    if not values:
        return []
    marks = ",".join("?" * len(values))
    return _rows(table, order_by, f"{column} IN ({marks})", values)


def logical_digest(content: dict[str, Any]) -> str:
    """Return the logical digest of the current semantic Release protocol."""
    if content.get("format_version") != 2:
        raise ValueError("只支持当前 Release 内容格式")
    return protocol.logical_digest(content)


def canonical_bytes(content: dict[str, Any]) -> bytes:
    """Return canonical UTF-8 bytes for the current semantic Release protocol."""
    if content.get("format_version") != 2:
        raise ValueError("只支持当前 Release 内容格式")
    return protocol.canonical_bytes(content)


def load_content(data: bytes) -> dict[str, Any]:
    """Parse stored object bytes and verify they are a well-formed content document.

    Args:
        data: Canonical bytes read from the object store.

    Returns:
        The parsed content document.

    Raises:
        ValueError: When the bytes are not valid JSON.
        TypeError: When the parsed value is not a content-shaped object.
    """
    parsed = json.loads(data.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise TypeError("对象内容不是合法的 Release 内容文档")
    if parsed.get("format_version") != 2:
        raise ValueError("只支持当前 Release 内容格式")
    protocol.validate_document(parsed)
    return parsed


def build_release_content(workspace_id: str) -> dict[str, Any]:
    from ..semantic import repository
    assets = collect_rows(workspace_id)
    if assets.get("metric_bindings"):
        sources = _rows("dw_datasources", "source_id", "workspace_id=?", (workspace_id,))
        names = {row["db_ref"]: row["source_id"] for row in sources}
        for row in assets["metric_bindings"]:
            if row.get("datasource_ref"):
                row["datasource_alias"] = names.get(row["datasource_ref"], "")
                if not row["datasource_alias"]:
                    raise protocol.ProtocolError("指标绑定缺少可移植的同名数据源")
    document = protocol.from_rows(assets)
    joins: list[dict[str, Any]] = []
    contract = document.get("physical_contract") or {"sources": []}
    by_source = {str(item.get("source")): item for item in contract.get("sources") or []}
    snapshots = {}
    for row in assets.get("semantic_join_status") or []:
        source_id = str(row.get("source_id") or "").strip()
        node_id = str(row.get("join_node_id") or "").strip()
        if not source_id or not node_id or row.get("status") not in {"verified", "rejected"}:
            continue
        if source_id not in snapshots:
            snapshots[source_id] = repository.latest_published_snapshot(source_id, join_overlay_rows=[])
        snapshot = snapshots[source_id]
        join = next((item for item in (snapshot.joins if snapshot else []) if item.node_id == node_id), None)
        if join is None:
            raise protocol.ProtocolError(f"数据源 {source_id} 的人工 Join 缺少可移植的列引用")
        left = protocol.node_ref(join.left_column_id)
        right = protocol.node_ref(join.right_column_id)
        if not left or not right:
            raise protocol.ProtocolError("无法解析人工 Join 的列引用")
        joins.append({"source": source_id, "left": left, "right": right,
                      "status": row.get("status") or "candidate",
                      "note": row.get("note") or ""})
        for ref in (left, right):
            entry = by_source.setdefault(ref["source"], {"source": ref["source"], "refs": []})
            if ref not in entry["refs"]:
                entry["refs"].append(ref)
    document["joins"] = joins
    document["physical_contract"] = {"sources": sorted(by_source.values(), key=lambda item: item["source"])}
    document["release_id"] = protocol.release_id(document)
    return document
