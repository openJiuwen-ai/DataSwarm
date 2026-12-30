# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only semantic browser over published metadata; no graph/model dependency."""

from __future__ import annotations

import re
import time
from typing import Any

from dataswarm.knowledge.engine.common import workspace_context

from ..analysis import evidence, task_store
from ..analysis.trace_view import sanitize
from ..datasource import store as source_store
from ..glossary import db as glossary_store
from ..knowledge import selection
from ..knowledge import store as knowledge_store
from ..metrics import store as metric_store
from . import repository

KIND_LABELS = {
    "metric": "指标",
    "term": "业务术语",
    "table": "数据表",
    "column": "字段",
    "rule": "业务规则",
    "mapping": "业务映射",
    "example": "参考示例",
}


def _page(items: list, page: int, size: int) -> dict:
    total = len(items)
    page = min(max(1, page), max(1, (total + size - 1) // size))
    return {"items": items[(page - 1) * size : page * size], "total": total, "page": page, "page_size": size}


def _catalog(source_id: str = "", *, join_overlays: dict | None = None) -> tuple[dict, dict, list[str]]:
    workspace = workspace_context.current_workspace().workspace_id or "default"
    registered = {
        str(row["source_id"]): row for row in source_store.list_sources_readonly(workspace) if row.get("enabled", True)
    }
    if source_id and source_id not in registered:
        raise PermissionError("数据源不在当前空间中或已停用")
    allowed = {source_id: registered[source_id]} if source_id else registered
    warnings: list[str] = []
    snapshots = {}
    for sid in allowed:
        snapshot = (repository.latest_published_snapshot(sid) if join_overlays is None else
                    repository.latest_published_snapshot(sid, join_overlay_rows=join_overlays.get(sid, [])))
        if snapshot is not None:
            snapshots[sid] = snapshot
        else:
            warnings.append(f"{allowed[sid].get('name') or sid} 尚无已发布的语义快照")
    return allowed, snapshots, warnings


def _versions(snapshots: dict, workspace: str) -> dict:
    release = metric_store.get_active_release(workspace)
    return {
        "release_id": release.release_id if release else None,
        "snapshots": [{"source_id": sid, "snapshot_id": snap.snapshot_id} for sid, snap in snapshots.items()],
    }


def _assets(sources: dict, snapshots: dict, workspace: str) -> list[dict]:
    context: dict[str, Any] = {"source_ids": list(sources), "semantic_versions": _versions(snapshots, workspace)}
    context["release_id"] = context["semantic_versions"]["release_id"]
    return [
        asset
        for asset in knowledge_store.list_assets(status="published")
        if not selection.scope_reason(asset.get("scope") or {}, context, set())
        and (
            not (asset.get("scope") or {}).get("source_ids") or set(asset["scope"]["source_ids"]).intersection(sources)
        )
    ]


def _node(identity: str, kind: str, label: str, description: str = "", **details: Any) -> dict:
    return {
        "id": identity,
        "kind": kind,
        "kind_label": KIND_LABELS.get(kind, "知识资料"),
        "label": label,
        "description": description,
        "details": details,
    }


_SQL_CACHE: dict[str, tuple[float, list[dict]]] = {}
_SQL_CACHE_TTL = 120.0
_SQL_PATTERN_CACHE: dict[str, re.Pattern[str]] = {}


def _sql_table_pattern(name: str) -> re.Pattern[str]:
    pattern = _SQL_PATTERN_CACHE.get(name)
    if pattern is None:
        pattern = re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(name)}(?![A-Za-z0-9_$])")
        _SQL_PATTERN_CACHE[name] = pattern
    return pattern


def _workspace_sql_records(workspace: str) -> list[dict]:
    """Flatten saved SQL from recent analyses and the verified pool for read-only recall."""
    now = time.monotonic()
    cached = _SQL_CACHE.get(workspace)
    if cached and now - cached[0] < _SQL_CACHE_TTL:
        return cached[1]
    records: list[dict] = []
    for row in metric_store.list_verified_sql(workspace, limit=100):
        if row.get("validated_status") != "verified":
            continue
        records.append(
            {
                "sql": str(row.get("sql_text") or ""),
                "origin": "verified",
                "question": "",
                "purpose": "",
                "source_id": str(row.get("source_id") or ""),
                "at": str(row.get("confirmed_at") or row.get("created_at") or ""),
            }
        )
    for state in task_store.list_states(limit=20):
        question = str((state.get("intent") or {}).get("question_raw") or "")
        for task in (state.get("tasks") or {}).values():
            for result in evidence.results(task):
                sql = str(result.get("sql") or "")
                if not sql:
                    continue
                records.append(
                    {
                        "sql": sql,
                        "origin": "analysis",
                        "question": question,
                        "purpose": str((task.get("spec") or {}).get("purpose") or ""),
                        "source_id": "",
                        "at": str(state.get("updated_at") or state.get("created_at") or ""),
                    }
                )
    records.sort(key=lambda record: record["at"], reverse=True)
    _SQL_CACHE[workspace] = (now, records)
    return records


def _history_sql(sid: str, workspace: str, table: Any) -> list[dict]:
    """Saved SQL that referenced this table; read-only history, never executed here."""
    pattern = _sql_table_pattern(table.name)
    picked: dict[str, dict] = {}
    for record in _workspace_sql_records(workspace):
        if record["source_id"] and record["source_id"] != sid:
            continue
        if not pattern.search(record["sql"]):
            continue
        key = " ".join(record["sql"].casefold().split())
        if key not in picked:
            picked[key] = record
    return [{key: record[key] for key in ("sql", "origin", "question", "purpose", "at")} for record in picked.values()]


def _graph(sources: dict, snapshots: dict, workspace: str) -> tuple[list, list]:
    nodes, edges, aliases = {}, [], {}

    def add(node: dict, *refs: str) -> None:
        nodes[node["id"]] = node
        for ref in (node["id"], *refs):
            aliases[ref] = node["id"]

    def edge(start: str, end: str, label: str, basis: str) -> None:
        if start in nodes and end in nodes:
            edges.append(
                {"id": f"{start}|{label}|{end}", "source": start, "target": end, "label": label, "basis": basis}
            )

    for sid, snapshot in snapshots.items():
        for table in snapshot.tables:
            if table.status != "active":
                continue
            add(
                _node(
                    table.node_id,
                    "table",
                    table.comment or table.name,
                    table.comment,
                    source_id=sid,
                    source_name=sources[sid].get("name") or sid,
                    physical_name=table.fqn,
                    snapshot_id=snapshot.snapshot_id,
                )
            )
            for col in table.columns:
                if col.status != "active":
                    continue
                add(
                    _node(
                        col.node_id,
                        "column",
                        col.comment or col.name,
                        col.comment,
                        source_id=sid,
                        physical_name=col.fqn,
                        table_id=table.node_id,
                        data_type=col.data_type,
                        sensitive=col.is_sensitive,
                        snapshot_id=snapshot.snapshot_id,
                    )
                )
                edge(table.node_id, col.node_id, "包含字段", "已发布数据结构")
        for join in snapshot.joins:
            if join.status == "verified":
                edge(join.left_table_id, join.right_table_id, "已确认关联", "已确认的表关系")
        for link in snapshot.lineages:
            edge(link.view_id, link.source_table_id, "派生自", "已发布血缘")
    for term in glossary_store.list_terms(status="active"):
        tid = str(term["term_id"])
        add(
            _node(
                "term:" + tid,
                "term",
                term["name"],
                term.get("definition") or "",
                synonyms=term.get("synonyms_list") or [],
                updated_at=term.get("updated_at"),
            ),
            tid,
        )
    source_map = {row.get("db_ref"): sid for sid, row in sources.items() if row.get("db_ref")}
    metrics = []
    for metric, revision in metric_store.list_effective_published(workspace):
        bindings = metric_store.list_bindings(revision.revision_id)
        visible = [binding for binding in bindings
                   if source_map.get(binding.datasource_ref) in snapshots
                   and getattr(binding, "verify_status", "") != "failed"]
        if not visible:
            continue
        identity = "metric:" + metric.metric_key
        definition = revision.definition_payload()
        add(
            _node(
                identity,
                "metric",
                revision.display_name or metric.name,
                metric.description,
                definition=definition,
                unit=revision.unit,
                revision_id=revision.revision_id,
                revision_no=revision.revision_no,
                status="published",
            ),
            metric.metric_key,
        )
        metrics.append((metric, revision, visible))
    for metric, revision, bindings in metrics:
        identity = "metric:" + metric.metric_key
        for binding in bindings:
            sid = source_map[binding.datasource_ref]
            snapshot = snapshots.get(sid)
            tables = (
                [
                    table
                    for table in snapshot.tables
                    if table.name == binding.source_table or table.fqn == binding.source_table
                ]
                if snapshot
                else []
            )
            if len(tables) != 1:
                continue
            table = tables[0]
            edge(identity, table.node_id, "取自", "已发布指标的数据绑定")
            for logical, physical in binding.column_map.items():
                cols = [
                    col
                    for col in table.columns
                    if col.name == physical or col.fqn == physical or f"{table.name}.{col.name}" == physical
                ]
                if len(cols) == 1:
                    edge(identity, cols[0].node_id, "使用字段", f"指标绑定：{logical}")
        for mapping in metric_store.list_concept_maps(revision.revision_id, status="confirmed"):
            term_ref = "term:" + mapping.target_ref.removeprefix("term:")
            target = term_ref if term_ref in nodes else None
            if target:
                edge(identity, target, "解释业务含义", "已确认的指标与术语关系")
        for dependency in revision.dependencies:
            edge(identity, "metric:" + dependency, "引用指标", "已发布指标的依赖定义")
    assets = _assets(sources, snapshots, workspace)
    for asset in assets:
        if asset["asset_type"] not in {"mapping", "rule", "example"}:
            continue
        add(
            _node(
                "knowledge:" + asset["asset_id"],
                asset["asset_type"],
                asset["title"],
                asset["content"],
                asset_id=asset["asset_id"],
                revision=asset["revision"],
                scope=asset["scope"],
            ),
            asset["asset_id"],
        )
    for asset in assets:
        for ref in selection.target_refs(asset.get("scope") or {}):
            if ref in aliases:
                edge("knowledge:" + asset["asset_id"], aliases[ref], "适用于", "已发布知识的适用范围")
    return list(nodes.values()), list({row["id"]: row for row in edges}.values())


def browse(
    view: str = "graph",
    *,
    source_id: str = "",
    query: str = "",
    kind: str = "",
    page: int = 1,
    page_size: int = 12,
    focus: str = "",
    field_id: str = "",
    sort: str = "updated",
    table_id: str = "",
) -> dict:
    """Browse published objects and non-graph knowledge in the current workspace.

    Pagination is bounded at the API boundary. Reading never runs SQL against a
    business source, samples data, embeds text, or connects to Neo4j.
    """
    size = max(1, min(page_size, 60))
    sources, snapshots, warnings = _catalog(source_id)
    workspace = workspace_context.current_workspace().workspace_id or "default"
    common = {
        "sources": [{"id": sid, "name": row.get("name") or sid} for sid, row in sources.items()],
        "warnings": warnings,
    }
    needle = query.casefold().strip()
    if view == "graph":
        nodes, edges = _graph(sources, snapshots, workspace)
        by_id = {node["id"]: node for node in nodes}
        selected = [
            node
            for node in nodes
            if (not kind or node["kind"] == kind)
            and (needle in (node["label"] + " " + node["description"]).casefold())
            and (node["kind"] != "column" or needle or focus or kind == "column")
        ]
        result = _page(selected, page, size)
        chosen = {node["id"] for node in result["items"]}
        if focus in by_id:
            chosen = {focus}
            for item in edges:
                if focus in {item["source"], item["target"]}:
                    chosen.update((item["source"], item["target"]))
            ordered = [focus, *sorted(chosen - {focus})]
            chosen = set(ordered[:120])
            result["items"] = [by_id[key] for key in ordered[:120]]
            result["neighborhood_total"] = len(ordered)
            result["total"] = len(result["items"])
            result["page"] = 1
            result["page_size"] = max(1, len(result["items"]))
        result["edges"] = [item for item in edges if item["source"] in chosen and item["target"] in chosen]
        return sanitize({**common, **result})
    if view == "documents":
        assets = _assets(sources, snapshots, workspace)
        rows = [
            {
                "id": "knowledge:" + a["asset_id"],
                "kind": a["asset_type"],
                "kind_label": KIND_LABELS.get(a["asset_type"], "知识资料"),
                "label": a["title"],
                "description": a["content"],
                "details": {
                    "revision": a["revision"],
                    "scope": a["scope"],
                    "payload": a.get("payload") or {},
                    "updated_at": a.get("updated_at"),
                    "origin": (a.get("source") or {}).get("origin") or "",
                    "document_id": (a.get("source") or {}).get("document_id") or "",
                    "document_version_id": (a.get("source") or {}).get("document_version_id") or "",
                    "evidence_quote": (a.get("source") or {}).get("evidence_quote") or "",
                },
            }
            for a in assets
            if (not kind or a["asset_type"] == kind) and needle in (a["title"] + " " + a["content"]).casefold()
        ]
        rows.sort(
            key=lambda item: item["label"] if sort == "name" else item["details"].get("updated_at") or "",
            reverse=sort != "name",
        )
        return sanitize({**common, **_page(rows, page, size)})
    if view == "tables":
        tables = [
            {
                "id": table.node_id,
                "label": table.comment or table.name,
                "name": table.name,
                "source_id": sid,
                "source_name": sources[sid].get("name") or sid,
                "field_count": sum(col.status == "active" for col in table.columns),
                "snapshot_id": snapshot.snapshot_id,
            }
            for sid, snapshot in snapshots.items()
            for table in snapshot.tables
            if table.status == "active"
        ]
        return {
            **common,
            **_page([row for row in tables if needle in (row["label"] + " " + row["name"]).casefold()], page, size),
        }
    if view == "history-sql":
        matches = [
            (sid, snapshot, table)
            for sid, snapshot in snapshots.items()
            for table in snapshot.tables
            if table.node_id == table_id and table.status == "active"
        ]
        if not matches:
            raise ValueError("请选择当前已发布的数据表")
        sid, _, table = matches[0]
        return {**common, **_page(_history_sql(sid, workspace, table), page, size)}
    if view == "table-profile":
        matches = [
            (sid, snapshot, table)
            for sid, snapshot in snapshots.items()
            for table in snapshot.tables
            if table.node_id == table_id and table.status == "active"
        ]
        if not matches:
            raise ValueError("请选择当前已发布的数据表")
        sid, snapshot, table = matches[0]
        columns = [col for col in table.columns if col.status == "active"]
        profiles = {}
        for start in range(0, len(columns), 100):
            profiles.update(
                repository.read_field_profiles(
                    sid, snapshot.snapshot_id, [col.node_id for col in columns[start : start + 100]]
                )
            )
        rows = []
        for col in columns:
            saved = profiles.get(col.node_id)
            context = repository.field_context_of(saved, snapshot.snapshot_id)
            if col.is_sensitive or (saved or {}).get("is_sensitive"):
                context = {"status": "protected", "profile": {}, "observed_values": []}
            rows.append(
                {
                    "id": col.node_id,
                    "label": col.comment or col.name,
                    "name": col.name,
                    "data_type": col.data_type,
                    "sensitive": col.is_sensitive,
                    "context": context,
                }
            )
        filtered = [row for row in rows if needle in (row["label"] + " " + row["name"]).casefold()]
        observed = [row for row in rows if row["context"]["status"] == "observed"]
        scope = snapshot.scope.get("datasets", {}).get(table.node_id, {})
        return {
            **common,
            **_page(filtered, page, size),
            "table": {
                "id": table.node_id,
                "label": table.comment or table.name,
                "name": table.name,
                "source_id": sid,
                "source_name": sources[sid].get("name") or sid,
                "snapshot_id": snapshot.snapshot_id,
                "row_count": table.row_count,
                "row_count_estimated": table.row_count_estimated,
            },
            "overview": {
                "field_count": len(columns),
                "observed_fields": len(observed),
                "protected_fields": sum(row["context"]["status"] == "protected" for row in rows),
                "missing_fields": sum(row["context"]["status"] == "missing" for row in rows),
                "sample_rows": scope.get("profile_rows"),
                "population_scope": scope.get("profile_scope"),
                "collection_status": scope.get("profile_status"),
            },
        }
    fields = [
        {
            "id": col.node_id,
            "label": col.comment or col.name,
            "table": table.name,
            "table_id": table.node_id,
            "source_id": sid,
            "source_name": sources[sid].get("name") or sid,
            "data_type": col.data_type,
            "physical_name": col.fqn,
            "sensitive": col.is_sensitive,
            "snapshot_id": snapshot.snapshot_id,
        }
        for sid, snapshot in snapshots.items()
        for table in snapshot.tables
        if table.status == "active"
        for col in table.columns
        if col.status == "active"
    ]
    if view == "fields":
        return {
            **common,
            **_page(
                [
                    f
                    for f in fields
                    if (not table_id or f["table_id"] == table_id)
                    and needle in (f["label"] + " " + f["physical_name"]).casefold()
                ],
                page,
                size,
            ),
        }
    field = next((item for item in fields if item["id"] == field_id), None)
    if field is None:
        raise ValueError("请先选择当前已发布快照中的字段")
    profile = repository.read_field_profiles(field["source_id"], field["snapshot_id"], [field_id]).get(field_id)
    if view == "profile":
        context = repository.field_context_of(profile, field["snapshot_id"])
        if field["sensitive"] or (profile or {}).get("is_sensitive"):
            context = {"status": "protected", "snapshot_id": field["snapshot_id"], "profile": {}, "observed_values": []}
        return {**common, "field": field, "context": context}
    if view == "values":
        if field["sensitive"] or (profile or {}).get("is_sensitive"):
            return {**common, "field": field, "status": "protected", **_page([], page, size)}
        mappings: list[dict[str, Any]] = []
        logical = {field_id, field["physical_name"], ".".join(field["physical_name"].split(".")[-2:])}
        for asset in _assets(sources, snapshots, workspace):
            payload = asset.get("payload") or {}
            scoped_sources = (asset.get("scope") or {}).get("source_ids") or []
            if scoped_sources and field["source_id"] not in scoped_sources:
                continue
            if asset["asset_type"] != "mapping" or not logical.intersection(payload.get("field_refs") or []):
                continue
            refs = set(payload.get("field_refs") or [])
            if field_id not in refs and not scoped_sources:
                matched_fields = [
                    item
                    for item in fields
                    if {
                        item["id"],
                        item["physical_name"],
                        ".".join(item["physical_name"].split(".")[-2:]),
                    }.intersection(refs)
                ]
                if len(matched_fields) != 1:
                    continue
            mappings.extend(
                {**entry, "asset_id": asset["asset_id"], "title": asset["title"], "revision": asset["revision"]}
                for entry in payload.get("entries") or []
            )
        mapped_codes = [
            str(item["code"]) for item in mappings if needle and needle in str(item.get("label") or "").casefold()
        ]
        conn = repository._connect()
        try:
            clause = " WHERE source_id=? AND snapshot_id=? AND column_id=?"
            args: list[Any] = [field["source_id"], field["snapshot_id"], field_id]
            if needle:
                clause += " AND (value_norm LIKE ? ESCAPE '!'"
                args.append("%" + repository._escape_like(repository._norm_text(query)) + "%")
                if mapped_codes:
                    clause += " OR value_text IN (" + ",".join("?" for _ in mapped_codes) + ")"
                    args.extend(mapped_codes)
                clause += ")"
            count = repository._fetch_one_dict(
                conn, "SELECT COUNT(*) AS n FROM dw_semantic_value_dict" + clause, tuple(args)
            )
            total = int(count["n"])
            page = min(max(1, page), max(1, (total + size - 1) // size))
            rows = repository._fetch_dicts(
                conn,
                "SELECT value_id,value_text FROM dw_semantic_value_dict"
                + clause
                + " ORDER BY value_norm,value_id LIMIT ? OFFSET ?",
                (*args, size, (page - 1) * size),
            )
        finally:
            conn.close()
        return {
            **common,
            "field": field,
            "status": "recorded",
            "items": rows,
            "total": total,
            "page": page,
            "page_size": size,
            "mappings": [item for item in mappings if str(item["code"]) in {row["value_text"] for row in rows}],
        }
    raise ValueError("不支持的浏览视图")
