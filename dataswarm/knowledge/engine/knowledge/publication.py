# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Publication checks and graph projection boundary."""

import json
from functools import lru_cache
from typing import Any

from dataswarm.knowledge.engine.common import workspace_context

# Read-side applicability keys (selection.TARGET_KEYS); duplicated here so the
# gate stays readable next to the checks that enforce it.
_APPLICABILITY_KEYS = ("metric_keys", "term_ids", "entity_ids", "column_ids", "table_ids", "dimensions", "scenarios")


def validate_publication(asset: dict) -> None:
    source = asset.get("source") or {}
    if source.get("origin") == "schema_auto":
        # Schema-derived candidates carry no document evidence; their provenance
        # is the schema element itself (table + column, kept in source.schema).
        # A table-level candidate (rule=entity) is provenanced by its table alone.
        schema_meta = source.get("schema") or {}
        table = str(schema_meta.get("table") or "").strip()
        column = str(schema_meta.get("column") or "").strip()
        if not table or (not column and schema_meta.get("rule") != "entity"):
            raise ValueError("schema-derived knowledge requires its source table and column")
    elif source.get("origin") == "manual":
        # Manually entered knowledge: the reviewer IS the provenance (approve
        # action), so no document/schema evidence is demanded. Conflicts and
        # term/metric alignment gates below still apply unchanged.
        pass
    else:
        if not source.get("evidence_id") or not source.get("document_version_id") or not source.get("evidence_quote"):
            raise ValueError("published knowledge requires a source document version and evidence quote")
        from . import documents

        document = documents.get_document(source["document_version_id"])
        if not document or document["document_id"] != source.get("document_id"):
            raise ValueError("source document version is unavailable")
        span = source.get("evidence_span") or {}
        start, end = span.get("start"), span.get("end")
        if (
            not isinstance(start, int)
            or not isinstance(end, int)
            or document["text"][start:end] != source["evidence_quote"]
        ):
            raise ValueError("knowledge evidence no longer matches its source document span")
    if asset["asset_type"] in {"term", "metric"} and not (
        source.get("alignment_ref") or source.get("alignment_decision")
    ):
        raise ValueError("term/metric proposals need an authority link or explicit reviewed alignment decision")
    if asset["asset_type"] == "metric" and not str(source.get("alignment_ref") or "").startswith("metric:"):
        raise ValueError(
            "metric candidates must be modeled and published through the existing OSSIE revision workflow first"
        )
    if asset["asset_type"] == "rule" and not any(asset["scope"].get(key) for key in _APPLICABILITY_KEYS):
        # source_ids describes provenance, not applicability — an unbound rule is
        # only publishable when the reviewer explicitly marks it workspace-wide.
        # Otherwise "forgot to bind" is silently read as "applies to everything".
        if asset["scope"].get("workspace_wide") is not True:
            raise ValueError(
                "rule requires reviewed applicability (metric/term/entity/column/table/"
                "dimension/scenario refs) or an explicit workspace_wide scope"
            )
    if asset["asset_type"] == "mapping" and not any(
        asset["scope"].get(key) for key in ("column_ids", "table_ids", "physical_associations")
    ):
        # A mapping without physical targets is untraceable text: read-side
        # expansion follows scope refs, so an unbound mapping can never bring
        # its column into context no matter how well L1 recalls it.
        raise ValueError(
            "mapping requires verified physical targets (column_ids/table_ids) "
            "so directed expansion can follow it; bind targets before publishing"
        )
    if asset["asset_type"] == "metric" and str(source.get("alignment_ref") or "").startswith("metric:"):
        key = source["alignment_ref"].removeprefix("metric:")
        from ..metrics import store

        workspace_id = workspace_context.current_workspace().workspace_id or "default"
        metric = store.get_def_by_key(workspace_id, key)
        revision = store.get_revision(metric.current_revision_id) if metric and metric.current_revision_id else None
        if revision is None or revision.status != "published":
            raise ValueError("aligned metric must have a published revision")
    if asset["asset_type"] == "mapping":
        asset = pin_physical_targets(asset)
    if asset.get("payload_version", 1) != 1:
        raise ValueError("unsupported knowledge payload version")
    if asset.get("payload"):
        validate_payload_references(asset)


def pin_physical_targets(asset: dict) -> dict:
    """Uniquely resolve reviewed mapping targets and pin their current identities."""
    from ..metrics import semantic_link

    _, snapshots = semantic_link.current_snapshots([])
    normalized = normalize_scope_refs(asset, snapshots=snapshots)
    scope = dict(normalized["scope"])
    sources = set(scope.get("source_ids") or [])
    objects = [(sid, "table", table.node_id) for sid, snapshot in snapshots.items()
               if not sources or sid in sources for table in snapshot.tables if table.status == "active"]
    objects += [(sid, "column", column.node_id) for sid, snapshot in snapshots.items()
                if not sources or sid in sources for table in snapshot.tables if table.status == "active"
                for column in table.columns if column.status == "active"]
    requested = [(kind, ref) for kind, key in (("table", "table_ids"), ("column", "column_ids"))
                 for ref in scope.get(key) or []]
    requested += [(item["target_kind"], item["target_id"]) for item in scope.get("physical_associations") or []]
    if not requested:
        raise ValueError("mapping requires verified physical table/column targets")
    pinned = []
    for kind, ref in requested:
        matches = [(sid, k, node) for sid, k, node in objects if k == kind and node == ref]
        if len(matches) != 1:
            raise ValueError(f"mapping target is unavailable or ambiguous: {ref}")
        sid, kind, node = matches[0]
        from ..semantic import repository

        source = repository.current_source(sid)
        if not source or source.get("current_snapshot_id") != snapshots[sid].snapshot_id:
            raise ValueError(f"mapping source snapshot is no longer current: {sid}")
        entry = {"source_id": sid, "target_kind": kind, "target_id": node,
                 "snapshot_id": snapshots[sid].snapshot_id, "binding_generation": int(source["binding_generation"])}
        if entry not in pinned:
            pinned.append(entry)
    for kind, key in (("table", "table_ids"), ("column", "column_ids")):
        ids = [item["target_id"] for item in pinned if item["target_kind"] == kind]
        if ids:
            scope[key] = list(dict.fromkeys(ids))
    scope["physical_associations"] = pinned
    scope["source_ids"] = sorted({item["source_id"] for item in pinned})
    return {**normalized, "scope": scope}


def rule_metric_dependencies(asset: dict) -> tuple[dict[str, str], set[str]]:
    """Resolve declared metric dependencies for the publication transaction's source locks."""
    if asset["asset_type"] != "rule":
        return {}, set()
    from ..metrics import store, semantic_link

    revisions: dict[str, str] = {}
    source_refs: set[str] = set()
    pending = list(asset["scope"].get("metric_keys") or [])
    visited: set[str] = set()
    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    while pending:
        key = pending.pop()
        if key in visited:
            continue
        visited.add(key)
        metric = store.get_def_by_key(workspace_id, key)
        revision = store.get_revision(metric.current_revision_id) if metric and metric.current_revision_id else None
        if revision is None:
            continue  # A logical applicability key is not itself a physical binding.
        if revision.status == "outdated":
            raise ValueError(f"rule metric dependency is outdated: {key}")
        revisions[key] = revision.revision_id
        source_refs.update(binding.datasource_ref for binding in store.list_bindings(revision.revision_id))
        pending.extend(revision.dependencies)
    source_map = semantic_link.resolve_source_map(workspace_id) if source_refs else {}
    return revisions, {source_map[ref] for ref in source_refs if ref in source_map}


def pin_rule_targets(asset: dict) -> dict:
    """Pin a rule's typed field to the same source/target identity as its scope."""
    payload = asset.get("payload") or {}
    if not payload.get("field"):
        return normalize_scope_refs(asset)
    from ..metrics import semantic_link

    _, snapshots = semantic_link.current_snapshots([])
    normalized = normalize_scope_refs(asset, snapshots=snapshots)
    scope = dict(normalized["scope"])
    sources = set(scope.get("source_ids") or [])
    ref = payload["field"]
    matches = [(sid, snapshot, table, column) for sid, snapshot in snapshots.items()
               if not sources or sid in sources for table in snapshot.tables if table.status == "active"
               for column in table.columns if column.status == "active"
               and ref in {column.node_id, f"{table.name}.{column.name}", f"{table.database}.{table.name}.{column.name}"}]
    if len(matches) != 1:
        raise ValueError(f"knowledge payload field is unavailable or ambiguous: {ref}")
    sid, snapshot, table, column = matches[0]
    # The payload was already checked against reviewed applicability. Add its
    # physical identity without changing logical rule applicability.
    from ..semantic import repository

    source = repository.current_source(sid)
    if not source or source.get("current_snapshot_id") != snapshot.snapshot_id:
        raise ValueError("rule physical target changed during review")
    existing = list(scope.get("physical_associations") or [])
    entry = {"source_id": sid, "target_kind": "column", "target_id": column.node_id,
             "snapshot_id": snapshot.snapshot_id, "binding_generation": int(source["binding_generation"])}
    if entry not in existing:
        existing.append(entry)
    scope["physical_associations"] = existing
    scope["source_ids"] = sorted(sources | {sid})
    return {**normalized, "scope": scope}


def align_mapping_payload(asset: dict) -> dict:
    """Resolve bare mapping fields only inside explicitly reviewed column scope."""
    if asset["asset_type"] != "mapping" or not asset.get("payload"):
        return asset.get("payload") or {}
    from ..metrics import semantic_link

    _refs, snapshots = semantic_link.current_snapshots([])
    scope = normalize_scope_refs(asset, snapshots=snapshots)["scope"]
    reviewed = set(scope.get("column_ids") or [])
    sources = set(scope.get("source_ids") or [])
    fields = [(t, c) for sid, snapshot in snapshots.items() if not sources or sid in sources
              for t in snapshot.tables if t.status == "active"
              for c in t.columns if c.status == "active" and c.node_id in reviewed]
    aligned = []
    for ref in asset["payload"].get("field_refs", []):
        matches = [(t, c) for t, c in fields if c.name == ref]
        # No broad guessing, no ambiguity suppression; unresolved refs remain
        # visible and publication will reject them with its normal checks.
        aligned.append(f"{matches[0][0].name}.{matches[0][1].name}" if len(matches) == 1 else ref)
    return {**asset["payload"], "field_refs": aligned}


def validate_payload_references(asset: dict) -> None:
    """Pin executable fields to actual source snapshots and provenance."""
    from .payload import validate
    from ..metrics import semantic_link

    payload = validate(asset["asset_type"], asset["payload"])
    _refs, snapshots = semantic_link.current_snapshots([])
    source_ids = set((asset.get("scope") or {}).get("source_ids") or [])
    fields = [(table, column) for sid, snapshot in snapshots.items() if not source_ids or sid in source_ids
              for table in snapshot.tables if table.status == "active"
              for column in table.columns if column.status == "active"]
    requested = payload.get("field_refs") or ([payload["field"]] if payload.get("field") else [])
    resolved = []
    for ref in requested:
        matches = [(t, c) for t, c in fields if ref in {c.node_id, f"{t.name}.{c.name}",
                                                       f"{t.database}.{t.name}.{c.name}"}]
        if len(matches) != 1:
            raise ValueError(f"knowledge payload field is unavailable or ambiguous: {ref}")
        resolved.append(matches[0])
    scope = normalize_scope_refs(asset, snapshots=snapshots)["scope"]
    scoped = set(scope.get("column_ids") or []) | set(scope.get("table_ids") or [])
    if not scope.get("workspace_wide") and any(t.node_id not in scoped and c.node_id not in scoped for t, c in resolved):
        raise ValueError("typed payload field is outside reviewed applicability scope")
    source = asset.get("source") or {}
    origin = source.get("origin")
    evidence = ([e["evidence_ref"] for e in payload.get("entries", [])] if "entries" in payload
                else [payload.get("evidence_ref")])
    valid = {source.get("evidence_id"), source.get("alignment_ref")}
    if origin == "schema_auto":
        valid.update(c.node_id for _, c in resolved)
        valid.update(f"{t.name}.{c.name}" for t, c in resolved)
    if origin == "manual":
        valid.add("manual_review")
    if any(not ref or ref not in valid for ref in evidence):
        raise ValueError("typed payload evidence_ref is not a verified source anchor")


@lru_cache(maxsize=2048)
def _column_identifier_parts(value: str, dialect: str) -> tuple[str, ...] | None:
    """Cache identifier parsing by dialect, without retaining schema state."""
    import sqlglot
    from sqlglot import exp

    # Structure-only sources carry parsed names, not an executable SQL dialect.
    dialects = ("postgres", "mysql", "tsql") if dialect == "ddl" else (dialect,)
    for candidate in dialects:
        try:
            parsed = sqlglot.parse_one(value, read=candidate)
        except sqlglot.errors.SqlglotError:
            continue
        if isinstance(parsed, exp.Column):
            return tuple(part.name for part in parsed.parts)
    return None


@lru_cache(maxsize=2048)
def _table_identifier_parts(value: str, source_type: str) -> tuple[str, ...] | None:
    """Cache logical table tokenization independently of snapshot contents."""
    from dataswarm.knowledge.engine.access.ref_codec import table_identifier_parts

    dialects = ("postgres", "mysql", "tsql") if source_type == "ddl" else (source_type,)
    for dialect in dialects:
        try:
            return tuple(table_identifier_parts(value, dialect))
        except ValueError:
            continue
    return None


def normalize_scope_refs(asset: dict, *, snapshots: dict | None = None) -> dict:
    """Resolve logical ``table.column`` / bare-table scope refs to snapshot node IDs.

    Distillation emits logical names (the LLM never sees node IDs); publication
    is the reviewed moment to pin them. Only unique active matches are replaced
    — ambiguous or unknown refs are left as-is and surface later as read-side
    ``dropped`` evidence instead of a silent guess.
    An explicitly supplied snapshot mapping (including empty) avoids a fetch.
    """
    scope = asset.get("scope") or {}
    if not any(scope.get(key) for key in ("column_ids", "table_ids")):
        return asset
    if snapshots is None:
        from ..metrics import semantic_link

        try:
            _refs, snapshots = semantic_link.current_snapshots([])
        except Exception:  # noqa: BLE001 — snapshots unavailable: keep logical refs, read side re-verifies
            return asset
    source_ids = set(scope.get("source_ids") or [])
    tables = [
        table
        for snapshot in snapshots.values()
        for table in snapshot.tables
        if table.status == "active" and (not source_ids or getattr(table, "source_id", "") in source_ids)
    ]
    columns = [(table, column) for table in tables for column in table.columns if column.status == "active"]
    resolved = dict(scope)

    def _column_ref(value: str) -> str:
        # 素材 node_id 方言（单冒号 col:/tbl:/view:）原样透传；col:: 绑定方言
        # 同以 col: 开头一并透传——绑定边只在 graph_expand 侧解析（E4 显式化；
        # 原 removeprefix("col::") 在所有可达路径上均为 no-op，死行移除）
        if value.startswith(("col:", "tbl:", "view:")):
            return value
        matches = []
        for table, column in columns:
            from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

            source_type = getattr(table, "source_type", "mysql")
            dialect = "ddl" if source_type == "ddl" else sqlglot_dialect(source_type)
            # Parse a column using the same quoted-identifier tokenizer as a
            # table; partition at the final unquoted dot via sqlglot.
            parts = _column_identifier_parts(value, dialect)
            if parts is None:
                continue
            if parts in ((table.name, column.name), (getattr(table, "database", ""), table.name, column.name)):
                matches.append(column.node_id)
        return matches[0] if len(matches) == 1 else value

    def _table_ref(value: str) -> str:
        if value.startswith(("col:", "tbl:", "view:")):
            return value
        matches = []
        for table in tables:
            parts = _table_identifier_parts(value, getattr(table, "source_type", "mysql"))
            if parts in ((table.name,), (getattr(table, "database", ""), table.name)):
                matches.append(table.node_id)
        return matches[0] if len(matches) == 1 else value

    # Only normalize keys the scope actually declared: writing back an empty
    # list for an absent key pollutes the published scope (and would make
    # scope_pinned true for every publish).
    if scope.get("column_ids"):
        resolved["column_ids"] = [_column_ref(str(value)) for value in scope["column_ids"]]
    if scope.get("table_ids"):
        resolved["table_ids"] = [_table_ref(str(value)) for value in scope["table_ids"]]
    if resolved == scope:
        return asset
    return {**asset, "scope": resolved}


def project_asset(asset: dict | None, *, adapter=None) -> dict:
    if not asset:
        return {"status": "skipped"}
    if asset["asset_type"] == "example":
        return {"status": "skipped", "reason": "examples are not graph nodes"}
    if asset["asset_type"] in {"metric", "term"}:
        return publish_authority_asset(asset)
    from . import store
    from ..semantic.graph import GraphNode, GraphEdge, GraphProjection
    from ..semantic.semantica import from_environment, graph_projection_enabled
    from ..metrics.graph_projection import metric_node_id

    workspace_id = store._workspace()
    namespace = f"knowledge/{workspace_id}/{asset['asset_id']}"
    node_id = f"knowledge:{workspace_id}:{asset['asset_id']}"
    # 图投影开关关：明确记 pending 原因（与语义采集的 graph_projection_disabled 同语义）。
    # 不短路的话会落进下方 except 兜底，reason 只剩异常类型名——「开关关闭（预期降级）」
    # 与「真故障」共用 "ValueError" 这种不可辩读标记，评审无从判断要不要报警。
    if adapter is None and not graph_projection_enabled():
        return {"status": "pending", "reason": "graph_projection_disabled"}
    try:
        graph = adapter or from_environment()
        graph.delete_graph_nodes(namespace)
        if asset["status"] != "published":
            return {"status": "removed"}
        source, scope = asset["source"], asset["scope"]
        evidence_id = f"evidence:{workspace_id}:{asset['asset_id']}:{source['evidence_id']}"
        node_type = {
            "rule": "BusinessRule",
            "entity": "BusinessEntity",
            "mapping": "DimensionMapping",
            "term": "TermProposalBinding",
            "metric": "MetricProposalBinding",
        }[asset["asset_type"]]
        nodes = [
            GraphNode(
                node_id,
                node_type,
                {
                    "asset_id": asset["asset_id"],
                    "title": asset["title"],
                    "revision": asset["revision"],
                    "status": asset["status"],
                },
            ),
            GraphNode(
                evidence_id,
                "Evidence",
                {"document_version_id": source["document_version_id"], "evidence_id": source["evidence_id"]},
            ),
        ]
        stage = graph.stage(
            namespace, str(asset["revision"]),
            GraphProjection(nodes, [GraphEdge(node_id, evidence_id, "supportedBy")],
                            workspace_id=workspace_id, release_id=""),
        )
        graph.validate(stage)
        graph.publish(stage)
        edges = []
        edge_scope = {"workspace_id": workspace_id, "release_id": ""}
        for key in scope.get("metric_keys") or []:
            edges.append(GraphEdge(node_id, metric_node_id(workspace_id, key), "appliesTo", dict(edge_scope)))
        for key in scope.get("term_ids") or []:
            edges.append(GraphEdge(node_id, f"term:{workspace_id}:{key}", "appliesTo", dict(edge_scope)))
        for key in scope.get("entity_ids") or []:
            edges.append(GraphEdge(node_id, f"knowledge:{workspace_id}:{key}", "appliesTo", dict(edge_scope)))
        for key in (scope.get("column_ids") or []) + (scope.get("table_ids") or []):
            edges.append(GraphEdge(node_id, key, "appliesTo", dict(edge_scope)))
        cross = graph.create_cross_edges(namespace, edges) if edges else {"created": 0, "missed": 0}
        return {"status": "published", "nodes": len(nodes), "cross_edges": cross}
    except Exception as exc:  # noqa: BLE001 — projections are reconstructible; authority is the metadata catalog
        return {"status": "pending", "reason": type(exc).__name__}


def _alignment_suggestion(verdicts: list) -> list[dict]:
    """把 alert/block 判定序列化为 ``alignment_suggestion``（M3 字段契约）。

    ``degraded`` / ``tier`` 随行透传：评审视图据此把「判定不可用」（不可对齐、
    单独文案）与「名字撞档判不同」（不渲染合并选项）区分开；存量数据缺该键
    按非降级/语义档处理。
    """
    return [
        {
            "other_id": verdict.other_id,
            "relation": verdict.relation,
            "confidence": verdict.confidence,
            "action": verdict.action,
            "reason": verdict.reason,
            "tier": verdict.tier,
            "degraded": bool(verdict.degraded),
        }
        for verdict in verdicts
        if verdict.action in {"alert", "block"}
    ]


# 存在性检查字段：刻意不含 degraded（存量 payload 无该键，纳入会整体判非法
# → 回退重新 LLM 终审，违反 R3）；degraded 经 ``get(..., False)`` 兼容读取。
_VERDICT_FIELDS = ("other_id", "tier", "relation", "confidence", "action", "reason")


def _cached_verdicts(source: dict, revision: int) -> list | None:
    """从 ``source["conflict_verdicts"]`` 重建判定结果；缺失/非法/过期返回 ``None``。

    T7 自动发布路径（``_auto_publish``）已判定的结果随候选 source 落库，
    人工发布（``transition`` → ``publish_authority_asset``）复用同一结果，
    避免同一候选重复 LLM 终审（R3：每候选 1 次判定调用）。空列表是合法缓存
    （已判定且无命中）；任一字段缺失或类型非法则回退到重新 ``evaluate``。
    缓存版本校验（设计 §4-L1「缓存与编辑失效」）：每条判定携带
    ``judged_revision``（判定执行时的候选 revision），与当前 revision 不一致
    即内容已编辑或缓存残态回填——返回 None 重跑 evaluate；缺失该键视为
    前契约缓存，同样按过期处理。校验基准是传入 asset 的当前 revision
    （publish_authority_asset 在 transition 的 revision+1 之前执行）。
    """
    raw = source.get("conflict_verdicts")
    if not isinstance(raw, list):
        return None
    from . import conflict_judge

    verdicts = []
    for item in raw:
        if not isinstance(item, dict) or any(key not in item for key in _VERDICT_FIELDS):
            return None
        if item.get("judged_revision") != revision:
            return None
        if not all(isinstance(item[key], str) for key in ("other_id", "tier", "relation", "action", "reason")):
            return None
        confidence = item["confidence"]
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            return None
        verdicts.append(
            conflict_judge.RelationVerdict(
                other_id=item["other_id"],
                tier=item["tier"],
                relation=item["relation"],
                confidence=float(confidence),
                action=item["action"],
                reason=item["reason"],
                degraded=bool(item.get("degraded", False)),
            )
        )
    return verdicts


def _record_alignment_override(asset: dict, source: dict, suggestion: list[dict], result: dict) -> None:
    """人工覆盖冲突判定后写 ``dw_knowledge_events`` 审计（payload 必含 alignment_suggestion）。

    覆盖发生在权威写入之后、目录事务之外（与 ``store.transition`` 的既有顺序一致）：
    审计事件若写失败必须上抛，不允许「覆盖成功但无审计」的静默旁路。payload 同时
    带上本次发布并入目标术语的别名清单（``merged_aliases``，设计 §4-L2「发布即收敛」）。
    """
    from . import store

    conn = store._connect()
    try:
        store._event(
            conn,
            asset["asset_id"],
            "alignment_override",
            str(asset.get("owner") or ""),
            {
                "alignment_decision": source.get("alignment_decision"),
                "alignment_ref": source.get("alignment_ref"),
                "alignment_suggestion": suggestion,
                "authority_result": result,
                "merged_aliases": result.get("merged_aliases") or [],
            },
        )
        conn.commit()
    finally:
        conn.close()


def _acceptable_alias_proposals(proposals: Any, reserved_names: list[str], *, exclude_term_id: str | None) -> list[str]:
    """按术语库唯一性过滤别名提案，返回可并入的别名（去重、保提案顺序）。

    L2「发布即收敛」的并入前校验：与 ``reserved_names``（术语自身名/既有别名/来源
    侧同义词）归一化重复的提案无信息量，跳过；与**其他**术语的名称/别名冲突的提案
    跳过、不报错——冲突提案在 L0 投影时本应路由到 ``alignment_suggestion``，此处只
    防御提案落库后至发布前新出现的撞名（同一写法挂两个概念即歧义）。glossary 只读
    （``_alias_owner_map``，与 documents._project_alias_proposals 同一判定口径），
    实际写入由调用方执行。

    Args:
        proposals: ``source.alias_proposals``（每条 ``{"alias", "evidence_quote"}``）。
        reserved_names: 归一化后不可撞名的自身名集合（术语名/既有别名/来源同义词）。
        exclude_term_id: 冲突校验排除的术语 ID（目标术语自身；新建路径无既有术语传 None）。

    Returns:
        实际可并入的别名文本列表；无提案或全部跳过返回空列表。
    """
    from ..glossary import db

    if not isinstance(proposals, list):
        return []
    reserved = {db.normalize_alias(item) for item in reserved_names}
    reserved.discard("")
    owners = None
    accepted: list[str] = []
    for proposal in proposals:
        alias = str(proposal.get("alias") or "").strip() if isinstance(proposal, dict) else ""
        normalized = db.normalize_alias(alias)
        if not normalized or normalized in reserved:
            continue
        if owners is None:
            owners = db._alias_owner_map(exclude_term_id=exclude_term_id)
        if owners.get(normalized):
            continue
        reserved.add(normalized)
        accepted.append(alias)
    return accepted


def publish_authority_asset(asset: dict) -> dict:
    """Write aligned terms through the glossary authority; metrics require a published OSSIE revision."""
    source = asset.get("source") or {}
    if asset["asset_type"] == "metric":
        return {"status": "aligned", "authority_ref": source.get("alignment_ref")}
    if asset["asset_type"] == "term":
        from ..glossary import db, sync
        from . import conflict_judge

        # 人工发布入口同样先跑冲突判定（方案 §3.3 第 4 条）：fuzzy/semantic 档
        # 撞名必须呈现给评审，显式确认才可覆盖——防止手工发布旁路语义级防线。
        # T7 自动发布已判定的结果随 source 缓存，版本一致才复用（judged_revision
        # 校验见 _cached_verdicts），可避免重复 LLM 终审。
        verdicts = _cached_verdicts(source, int(asset.get("revision") or 1))
        if verdicts is None:
            verdicts = conflict_judge.evaluate(asset)
        suggestion = _alignment_suggestion(verdicts)
        confirmed = bool(str(source.get("alignment_ref") or "")) or (
            source.get("alignment_decision") == "create_new_term"
        )
        if suggestion and not confirmed:
            raise ValueError(
                "term publication hit unresolved alignment conflicts; explicit confirmation required: "
                f"alignment_suggestion={json.dumps(suggestion, ensure_ascii=False)}"
            )
        ref = str(source.get("alignment_ref") or "")
        if ref.startswith("term:"):
            term = db.get_term(ref.removeprefix("term:"))
            if not term or term.get("status") != "active":
                raise ValueError("aligned glossary term is unavailable")
            # 来源随术语走：候选 scope 并入既有术语（来源并集）。定义/指纹不动——
            # 融合属 M6；并集后的 scope 进 authority_result，随发布审计事件落库。
            incoming_scope = asset.get("scope") or {}
            merged = db.update_term_scope(term["term_id"], incoming_scope, union=True) if incoming_scope else term
            # 别名并入（设计 §4-L2「发布即收敛」）：候选 source.alias_proposals 并入
            # 既有术语 synonyms——发布即收敛，不再停留提案态（P3-I1「仅记录」契约
            # 演进为本期生效）。冲突提案跳过（L0 已路由评审，此处防御重复），并入
            # 清单随 authority_result 进发布/覆盖审计事件。仅 publish 动作生效：
            # retire 不经本函数，不触发并入。
            accepted = _acceptable_alias_proposals(
                source.get("alias_proposals"),
                [str(term.get("name") or ""), *(term.get("synonyms_list") or [])],
                exclude_term_id=term["term_id"],
            )
            if accepted:
                db.update_term_synonyms(term["term_id"], list(term.get("synonyms_list") or []) + accepted)
            result = {
                "status": "aligned",
                "authority_ref": f"term:{term['term_id']}",
                "candidate_scope": incoming_scope,
                "scope": (merged or term).get("scope") or {},
                "merged_aliases": accepted,
            }
        else:
            if source.get("alignment_decision") != "create_new_term":
                raise ValueError("reviewer must align to a glossary term or explicitly approve a new term")
            term_id = f"term_knowledge_{asset['asset_id']}"
            term = db.get_term(term_id)
            if term is None:
                # 别名随新建词条一并生效（设计 §4-L2「发布即收敛」）：来源侧同义词 +
                # 别名提案去重并入；与其他术语撞名的提案跳过（同对齐路径的防御语义），
                # 不让过期提案挡下整个发布。来源同义词先经 parse_synonyms 归一
                # （与 create_term 写入口同一解析），提案只并入解析后的列表。
                base = db.parse_synonyms(source.get("synonyms"))
                synonyms = base + _acceptable_alias_proposals(
                    source.get("alias_proposals"),
                    [str(asset.get("title") or ""), *base],
                    exclude_term_id=None,
                )
                term = db.create_term(
                    {
                        "term_id": term_id,
                        "name": asset["title"],
                        "definition": asset["content"],
                        "synonyms": synonyms,
                        "owner": asset.get("owner") or "",
                        "source": "business_knowledge",
                        "scope": asset.get("scope") or {},
                    }
                )
            projection = sync.publish_term(term)
            result = {"status": "published", "authority_ref": f"term:{term['term_id']}", "projection": projection}
        if suggestion:
            _record_alignment_override(asset, source, suggestion, result)
        return result
    raise ValueError(f"unsupported authority asset_type: {asset['asset_type']}")


def retire_authority_asset(asset_id: str, history: list[dict]) -> dict:
    from ..glossary import db, sync

    for event in reversed(history):
        if event.get("action") != "publish":
            continue
        try:
            result = json.loads(event.get("payload_json") or "{}").get("authority_result") or {}
        except (TypeError, ValueError):
            result = {}
        if result.get("status") != "published" or not str(result.get("authority_ref") or "").startswith("term:"):
            return {"status": "retained", "reason": "aligned glossary term is shared and remains authoritative"}
        term_id = str(result["authority_ref"]).removeprefix("term:")
        term = db.delete_term(term_id)
        if not term:
            return {"status": "retained", "reason": "glossary term was already removed"}
        return {"status": "deprecated", "projection": sync.publish_term(term, deleted=True)}
    return {"status": "retained", "reason": "no created glossary authority was linked"}
