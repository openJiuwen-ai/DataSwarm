# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release 版本图装配：业务内容读 Release 分节，物理底座读当前发布快照。

口径纪律（Release 页设计拍板，2026-12-28）：

- 业务节点和边严格来自该 Release 的内容分节，禁止活表（Working Copy）兜底——
  发布之后新增的术语、实体或指标不出现在旧版本的图里；
- 物理底座读当前发布快照（引用判定只看当前发布的快照，不回退历史版本）；
  只返回 Release 引用到的表，引用对象缺失的表以 ``missing`` 幽灵条目返回，
  调用方把它画成断端而不是悄悄丢边（列级缺失不生成幽灵，只是不画连线）；
- 实体映射按当前快照计算 ``current/unbound/stale``（``binding_generation``
  对不上即 stale，漂移可见）；
- join 的人工确认状态取 Release 的 ``semantic_join_status`` 覆盖层（与
  ``semantic:joins`` 同一混合口径：快照边来自当前快照）；
- 与工作台活图的装配规则保持一致：整表绑定的术语派生实体（``_table_entity``）、
  无可见绑定的指标不进图、指标绑定命中当前映射实体的表列时画「关联实体数据」
  解释性投影；差异只在内容口径——节点与边读 Release 分节，物理底座仍读当前
  快照，手动关系在版本图里只读（``editable=False``）。
"""

from __future__ import annotations

from typing import Any

from ..common import workspace_context
from ..glossary import release_view as glossary_release_view
from ..knowledge import store as knowledge_store
from ..knowledge.selection import target_refs
from ..metrics import release_view as metrics_release_view
from ..release import reader
from ..release import service as release_service
from . import browser
from .workbench import _asset_details, _mapping_valid, _physical, _table_entity
from .workbench_actions import RELATION_TYPES, implementation_status
from .workbench_store import _decode


def _workspace_id() -> str:
    return workspace_context.current_workspace().workspace_id or "default"


def _shape(shape: dict, tables: list[dict]) -> dict:
    """Attach ``mapping_status`` (current/unbound/stale) computed against the current tables."""
    out = dict(shape)
    out["mapping_status"] = (
        "current" if _mapping_valid(out.get("mapping") or {}, tables)
        else "unbound" if not out.get("mapping") else "stale"
    )
    return out


def _edge_view(by_id: dict[str, dict], source: str, target: str, label: str, basis: str) -> dict | None:
    """One deferred business edge; dropped when either end is not part of the release content."""
    if source not in by_id or target not in by_id:
        return None
    return {
        "id": f"{source}|{label}|{target}",
        "source": source,
        "target": target,
        "label": label,
        "basis": basis,
        "editable": False,
        "consumption": "由 Release 内容产生，只读",
    }


def read_release(release_id: str) -> dict[str, Any] | None:
    """Assemble one release's graph view, or ``None`` when it does not belong to this workspace.

    Returns a WorkbenchData-shaped view (items/edges/tables/views/sources/warnings) plus release
    metadata (``release_id``/``status``/``binding_reason_detail``/``content_digest``) so the caller can
    render it with the workbench components.

    Raises:
        objects.ObjectStoreError: The release content object is missing or its digest mismatches.
    """
    workspace_id = _workspace_id()
    view = release_service.get_release(release_id)
    if view is None:
        return None
    content = reader.load(workspace_id, release_id)
    assets: dict[str, list[dict]] = content.get("assets") or {}

    # ---- 物理底座：当前发布快照（join 确认状态套 Release 覆盖层）----
    overlay_by_source: dict[str, list[dict]] = {}
    for row in assets.get("semantic_join_status") or []:
        overlay_by_source.setdefault(str(row.get("source_id") or ""), []).append(row)
    sources, snapshots, warnings = browser._catalog(join_overlays=overlay_by_source)
    tables = _physical(sources, snapshots)
    tables_by_id = {table["id"]: table for table in tables}
    # 指标绑定按表名（逻辑名或全名）引用表；_physical 只带全名，这里补上快照里的两种名字
    table_name_refs: dict[str, str] = {}
    for snap in snapshots.values():
        for table in snap.tables:
            if table.status == "active":
                table_name_refs[table.name] = table.node_id
                table_name_refs[table.fqn] = table.node_id
    column_by_ref: dict[str, str] = {}
    column_table: dict[str, str] = {}
    for table in tables:
        for column in table["columns"]:
            column_by_ref[column["id"]] = column["id"]
            column_table[column["id"]] = table["id"]
            for owner in {table["name"], table["label"]}:
                if owner:
                    column_by_ref[f"{owner}.{column['name']}"] = column["id"]

    items: list[dict] = []
    by_id: dict[str, dict] = {}
    aliases: dict[str, str] = {}

    def add(node: dict, *refs: str) -> None:
        items.append(node)
        by_id[node["id"]] = node
        for ref in (node["id"], *refs):
            aliases[ref] = node["id"]

    # ---- 术语：Release 分节（active），物理投影来自 Release 关联 + 启用状态活读 ----
    for term in glossary_release_view.terms(workspace_id, release_id, status="active"):
        tid = str(term.get("term_id"))
        add(
            browser._node(
                "term:" + tid,
                "term",
                str(term.get("name") or ""),
                str(term.get("definition") or ""),
                synonyms=term.get("synonyms_list") or [],
                scope=term.get("scope") or {},
                fingerprint=str(term.get("fingerprint") or ""),
                status="published",
                updated_at=str(term.get("updated_at") or ""),
            ),
            tid,
        )

    # 实体是术语的一种：已删除术语的残留结构不能重新生成节点。
    # 与工作台一样，优先用保存的结构，没有结构时按整表绑定派生。
    entity_shapes = {
        str(row.get("record_id")): row
        for row in assets.get("ontology_workbench") or []
        if row.get("record_kind") == "entity"
    }
    for item in items:
        entity_row = entity_shapes.get(item["id"])
        shape = _shape(_decode(entity_row), tables) if entity_row is not None else _table_entity(item, tables)
        if shape is not None:
            item["kind"] = "entity"
            item["kind_label"] = "实体"
            item["details"]["entity"] = shape

    # ---- 指标：Release 内生效的 published 口径（current_revision → published 修订）----
    bundle = metrics_release_view.bundle(workspace_id, release_id)
    deferred: list[tuple[str, str, str, str]] = []
    # 与工作台活图一致：当前无可见绑定（来源无快照或校验失败）的指标不进图
    db_refs = {str(row.get("db_ref") or ""): sid for sid, row in sources.items() if row.get("db_ref")}
    bound_metrics: list[tuple[str, list]] = []
    for key, definition in bundle.defs.items():
        revision = metrics_release_view.published_revision(bundle, key)
        if revision is None:
            continue
        bindings = [
            row for row in bundle.bindings.get(revision.revision_id) or []
            if db_refs.get(str(row.datasource_ref)) in snapshots and str(row.verify_status or "") != "failed"
        ]
        if not bindings:
            continue
        bound_metrics.append(("metric:" + key, bindings))
        identity = "metric:" + key
        add(
            browser._node(
                identity,
                "metric",
                revision.display_name or definition.name,
                definition.description,
                definition=revision.definition_payload(),
                unit=revision.unit,
                revision_id=revision.revision_id,
                revision_no=revision.revision_no,
                status="published",
            ),
            key,
        )
        deferred.extend((identity, "metric:" + str(dep), "引用指标", "已发布指标的依赖定义")
                        for dep in revision.dependencies)
        deferred.extend(
            (identity, "term:" + str(mapping.target_ref).removeprefix("term:"), "解释业务含义", "已确认的指标与术语关系")
            for mapping in bundle.concept_maps.get(revision.revision_id) or []
            if str(mapping.status or "") == "confirmed"
        )

    # ---- 知识：Release 的已发布 rule/mapping/example 资产 ----
    knowledge = [
        asset for asset in knowledge_store.release_assets(workspace_id, release_id)
        if asset.get("asset_type") in {"rule", "mapping", "example"}
    ]
    for asset in knowledge:
        identity = "knowledge:" + str(asset.get("asset_id"))
        add(
            browser._node(
                identity,
                str(asset["asset_type"]),
                str(asset.get("title") or ""),
                str(asset.get("content") or ""),
                **_asset_details(asset),
            ),
            str(asset.get("asset_id") or ""),
        )
    # 和知识目录一样，等所有别名就绪后再解析适用范围；同一目标可能有多种写法。
    scoped_knowledge: dict[str, set[str]] = {}
    for asset in knowledge:
        identity = "knowledge:" + str(asset["asset_id"])
        for ref in target_refs(asset.get("scope") or {}):
            if ref in aliases:
                deferred.append((identity, aliases[ref], "适用于", "已发布知识的适用范围"))
            elif ref in tables_by_id or ref in column_table:
                scoped_knowledge.setdefault(ref, set()).add(identity)

    # ---- 手动关系：Release 的 ontology_workbench 关系记录（只读，物理实现按当前快照复判）----
    edges: list[dict] = []
    for row in assets.get("ontology_workbench") or []:
        if row.get("record_kind") != "relation":
            continue
        relation = _decode(row)
        source = str(relation.get("source") or "")
        target = str(relation.get("target") or "")
        if source not in by_id or target not in by_id:
            continue
        relation_type = str(relation.get("relation_type") or "related")
        edges.append(
            {
                **relation,
                "editable": False,
                "basis": str(relation.get("evidence") or ""),
                "implementation_status": implementation_status(relation, by_id, tables),
                "consumption": RELATION_TYPES.get(relation_type, RELATION_TYPES["related"])["consumption"],
            }
        )
    edges.extend(edge for edge in (_edge_view(by_id, *args) for args in dict.fromkeys(deferred)) if edge is not None)

    # 工作台把命中实体表列的知识范围或指标绑定投影为业务关系，表列绑定本身不计数。
    table_columns = {table["id"]: {column["name"]: column["id"] for column in table["columns"]} for table in tables}
    context_pairs: list[tuple[str, str, str]] = []
    for item in items:
        entity = item["details"].get("entity") or {}
        if item["kind"] != "entity" or entity.get("mapping_status") != "current":
            continue
        refs = {entity.get("mapping", {}).get("table_id")}
        refs.update(str(prop.get("column_id") or "") for prop in entity.get("properties") or [])
        refs.discard("")
        refs.discard(None)
        related = {source for ref in refs for source in scoped_knowledge.get(ref, ())}
        for source in sorted(related):
            context_pairs.append((source, item["id"], "已发布知识的适用范围"))
        for identity, bindings in bound_metrics:
            hit = False
            for binding in bindings:
                bound_table = tables_by_id.get(str(binding.source_table)) or table_name_refs.get(str(binding.source_table))
                if bound_table in refs:
                    hit = True
                    break
                columns = table_columns.get(str(bound_table or "")) or {}
                if any(columns.get(str(value)) in refs for value in binding.column_map.values()):
                    hit = True
                    break
            if hit:
                context_pairs.append((identity, item["id"], "已发布指标的数据绑定"))
    edges.extend({
        "id": f"{source}|physical_context|{target}",
        "source": source,
        "target": target,
        "label": "关联实体数据",
        "basis": basis,
        "editable": False,
        "consumption": "来自已有物理绑定与实体映射的解释性关联，不生成 SQL join",
    } for source, target, basis in context_pairs)

    # ---- 底座裁剪：只保留被引用的表 + 幽灵条目（表级缺失 → 断端可视化）----
    referenced_tables: set[str] = set()
    dangling_refs: set[str] = set()

    def track_column(ref: str) -> None:
        ref = str(ref or "")
        column = column_by_ref.get(ref)
        if column is not None:
            referenced_tables.add(column_table[column])

    def track_column_list(refs: Any) -> None:
        for ref in refs or []:
            track_column(str(ref or ""))

    def track_table(ref: str) -> None:
        ref = str(ref or "")
        if not ref:
            return
        if ref in tables_by_id:
            # 引用按表编号命中：编号即被引用表的身份
            referenced_tables.add(ref)
        elif ref in table_name_refs:
            # 引用按表名（逻辑名或全名）：换成当前快照的表编号
            referenced_tables.add(table_name_refs[ref])
        else:
            dangling_refs.add(ref)

    def track_table_list(refs: Any) -> None:
        for ref in refs or []:
            track_table(str(ref or ""))

    for item in items:
        details = item["details"] if isinstance(item["details"], dict) else {}
        scope = details.get("scope") or {}
        track_column_list(scope.get("column_ids") or [])
        track_table_list(scope.get("table_ids") or [])
        payload = details.get("payload") or {}
        track_column_list(payload.get("field_refs") or [])
        shape = details.get("entity") or {}
        track_table(shape.get("mapping", {}).get("table_id") or "")
        track_column_list([str(prop.get("column_id") or "") for prop in shape.get("properties") or []])
    for bindings in bundle.bindings.values():
        for binding in bindings:
            track_table(binding.source_table)
            track_column_list(list(binding.column_map.values()))

    visible_tables = [table for table in tables if table["id"] in referenced_tables]
    ghost_tables = [
        {
            "id": ref,
            "name": ref,
            "label": f"✕ {ref}",
            "source_id": "",
            "source_name": "",
            "snapshot_id": "",
            "binding_generation": 0,
            "sql_parts": [],
            "columns": [],
            "missing": True,
        }
        for ref in sorted(dangling_refs)
        if ref not in tables_by_id
    ]
    if ghost_tables:
        warnings = list(warnings) + [f"{len(ghost_tables)} 处表引用在当前快照中缺失（断端）"]

    visible = set(by_id)
    views = [
        {
            **view,
            "members": [member for member in view.get("members") or [] if member in visible],
            "positions": {key: p for key, p in (view.get("positions") or {}).items() if key in visible},
            "unavailable_count": sum(member not in visible for member in view.get("members") or []),
        }
        for row in assets["ontology_workbench"] if row["record_kind"] == "view"
        for view in [_decode(row)]
    ]
    return browser.sanitize(
        {
            "release_id": str(view["release_id"]),
            "status": str(view["status"]),
            "binding_reason_detail": str(view.get("binding_reason_detail") or ""),
            "content_digest": str(view["content_digest"]),
            "items": items,
            "edges": edges,
            "tables": visible_tables + ghost_tables,
            "views": views,
            "sources": [{"id": sid, "name": row.get("name") or sid} for sid, row in sources.items()],
            "warnings": warnings,
            "workspace_id": workspace_id,
            "relation_types": RELATION_TYPES,
        }
    )