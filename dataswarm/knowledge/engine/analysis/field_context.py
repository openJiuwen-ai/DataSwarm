# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Batch-load versioned field observations after any context retrieval strategy."""
from __future__ import annotations

from ..semantic import repository


def attach(payload: dict) -> dict:
    """Attach limited field information, preserving missing and sampled scopes."""
    warnings = payload.setdefault("warnings", [])
    packs = payload.get("packs") or {}
    hits = (payload.get("recall") or {}).get("schema", {}).get("hits", [])
    relevant = {h.get("entity_id") for h in hits}
    for metric in packs.get("metrics_selected", []) + packs.get("metrics_candidates", []):
        for binding in metric.get("bindings", []):
            relevant.update(str(v) for v in (binding.get("column_map") or {}).values())
    for rule in packs.get("knowledge_rules", []):
        relevant.add((rule.get("payload") or {}).get("field"))
    all_columns = [(table, col) for table in packs.get("schema_tables", []) for col in table.get("columns", [])]
    ranked = sorted(all_columns, key=lambda pair: not any(ref in relevant for ref in
                    (pair[1].get("node_id"), pair[1].get("name"), f"{pair[0]['table']}.{pair[1].get('name')}")))
    chosen = {id(col) for _, col in ranked[:30]}
    count = 0
    for table in (payload.get("packs") or {}).get("schema_tables", []):
        source_id, snapshot_id = table.get("source_id"), table.get("snapshot_id")
        if not source_id or not snapshot_id:
            continue
        columns = table.get("columns", [])
        selected = [c for c in columns if id(c) in chosen]
        count += len(selected)
        try:
            profiles = repository.read_field_profiles(source_id, snapshot_id,
                                                       [c["node_id"] for c in selected if c.get("node_id")])
        except (ValueError, RuntimeError, OSError) as exc:
            profiles = {}
            warnings.append(f"field_profiles_unavailable:{type(exc).__name__}")
        for column in selected:
            profile = profiles.get(column.get("node_id"))
            column["field_context"] = repository.field_context_of(profile, snapshot_id)
    return payload
