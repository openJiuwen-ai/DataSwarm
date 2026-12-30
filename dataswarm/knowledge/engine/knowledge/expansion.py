# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Directed knowledge relations, verified against published metadata authority."""
from __future__ import annotations

from .selection import target_refs, visible_assets


def seed_refs(recall_results: dict, workspace_id: str, versions: dict, source_ids: list[str] | None) -> dict:
    """Resolve L1 knowledge IDs before the ordinary metric/schema expansion.

    Graph edges are discovery evidence, never authority. The metadata relation
    set is always unioned so missing projections or graph limits cannot hide
    reviewed applicability links.
    """
    assets = visible_assets(source_ids=source_ids, versions=versions)
    by_id = {asset["asset_id"]: asset for asset in assets}
    wanted = {hit.entity_id for name in ("mappings", "rules")
              for hit in getattr(recall_results.get(name), "hits", ())}
    anchors = {hit.entity_id for name in ("terms", "metrics", "schema")
               for hit in getattr(recall_results.get(name), "hits", ())}
    wanted.update(asset["asset_id"] for asset in assets if asset["asset_type"] == "mapping"
                  and target_refs(asset["scope"]).intersection(anchors))
    selected, edges, dropped = {}, [], []
    metric_keys, term_ids, columns, tables = set(), set(), set(), set()
    queue = list(wanted)
    while queue:
        asset_id = queue.pop()
        if asset_id in selected:
            continue
        asset = by_id.get(asset_id)
        if asset is None:
            dropped.append({"kind": "knowledge", "id": asset_id, "reason": "not_visible_or_published"})
            continue
        selected[asset_id] = asset
        scope = asset["scope"]
        for key, out in (("metric_keys", metric_keys), ("term_ids", term_ids),
                         ("column_ids", columns), ("table_ids", tables)):
            out.update(scope.get(key) or [])
        for ref in target_refs(scope):
            edges.append({"asset_id": asset_id, "target": ref, "type": "appliesTo", "via": "metadata"})
        queue.extend(ref for ref in scope.get("entity_ids") or [] if ref not in selected)
    graph_path, warnings = "not_required", []
    from ..release import context as release_context

    if selected and not release_context.is_pinned():
        try:
            from ..semantic.semantica import from_environment
            graph = from_environment()
            nodes = [f"knowledge:{workspace_id}:{asset_id}" for asset_id in selected]
            records = graph.read_neighbors(nodes, edge_types=["appliesTo"], direction="out", limit=200)
            graph_path = "graph_read+metadata"
            for edge in edges:
                targets = {edge["target"], f"metric:{workspace_id}:{edge['target']}",
                           f"term:{workspace_id}:{edge['target']}", f"knowledge:{workspace_id}:{edge['target']}"}
                if any(record.get("source") == f"knowledge:{workspace_id}:{edge['asset_id']}"
                       and record.get("target") in targets for record in records):
                    edge["via"] = "graph+metadata"
        except Exception as exc:  # noqa: BLE001 — metadata retains the complete reviewed relation set
            graph_path = "metadata_fallback"
            warnings.append(f"knowledge_graph_fallback:{type(exc).__name__}")
    return {"assets": list(selected.values()), "metric_keys": metric_keys, "term_ids": term_ids,
            "column_ids": columns, "table_ids": tables, "edges": edges, "dropped": dropped,
            "path": graph_path, "warnings": warnings}
