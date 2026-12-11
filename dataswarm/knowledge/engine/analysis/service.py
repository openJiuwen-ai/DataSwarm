# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis/service.py —— L1+L2 服务编排（context 构建）与计划校验入口。

无跨请求状态：check/execute/plan 每次回源重建允许集（防客户端篡改扩权），
上下文包经响应体交给编排层（主 Agent），状态由服务端任务账本保存。

context 构建是**三级串行漏斗**（设计 docs/archive/delivered/data-analysis-flow-shortcut-design.md）：
第〇级 scale gate（小授权目录全量直读）；第一级只跑术语路 + 定向图补全 →
够格直接出短路包（跳过指标候选甄别）；不够格补跑其余三路走完整召回
（术语路结果复用，不重跑）；完整召回指标候选仍为空时标
``no_metric_candidate``，由编排层落第三级 schema 探索。

结构约束（测试 patch 锚点，重排时不可破坏）：``workspace_context`` /
``semantic_link`` / ``store`` / ``build_context``
以模块全局被单测 patch——所有回源调用必须留在本模块函数体内；纯序列化
视图在 views.py（无回源可外移）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from dataswarm.knowledge.engine.common import workspace_context

from ..metrics import semantic_link, store
from . import graph_expand, recall, shortcut
from .context_pack import build_packs, build_shortcut_packs, scope_of
from .model import CHANNEL_NO_HIT, CHANNEL_OK, CHANNEL_SKIPPED, VALUES_LIMIT, RecallHit, RoadResult
from .views import expansion_view, material_views, packs_view, road_view

logger = logging.getLogger(__name__)

MODE_INITIAL = "initial"
MODE_RECALL_MORE = "recall_more"


def build_context(
    question: str,
    *,
    mode: str = MODE_INITIAL,
    source_ids: list[str] | None = None,
) -> dict[str, Any]:
    """上下文构建入口，统一附加字段画像和受控值信息。

    Args:
        question: 问题原句（initial）或 component 文本（recall_more）。
        mode: ``initial`` | ``recall_more``。
        source_ids: 限定数据源；None 全部源。

    Returns:
        召回材料、版本、通道状态及字段补充资料。
    """
    result = _build_context(question, mode=mode, source_ids=source_ids)
    from .field_context import attach

    from ..semantic.eligibility import recheck_packs

    rejected = recheck_packs(workspace_context.current_workspace().workspace_id or "default",
                             result.get("packs", {}), source_ids=source_ids)
    result.setdefault("warnings", []).extend(f"eligibility_rejected:{item['kind']}:{item['id']}:{item['reason']}" for item in rejected)
    result["materials"] = material_views(result.get("packs", {}))
    attach(result)
    from .contracts import MaterialPack

    return MaterialPack.model_validate(result).model_dump(exclude_unset=True)


def _attach_execution_identities(result: dict, snapshots: dict | None = None) -> None:
    """Project executable names from the same snapshot mapping used for probes."""
    from ..semantic import repository
    from .explore import _table_sql
    from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

    cache = dict(snapshots or {})
    for table in result.get("packs", {}).get("schema_tables", []):
        source_id = table.get("source_id")
        if source_id not in cache:
            cache[source_id] = repository.latest_published_snapshot(source_id)
        snapshot = cache[source_id]
        if snapshot is None:
            continue
        physical = next((item for item in snapshot.tables if item.node_id == table.get("table_id")), None)
        if physical is None:
            matches = [item for item in snapshot.tables if item.name == table.get("table")]
            physical = matches[0] if len(matches) == 1 else None
        if physical is None:
            continue
        kind = physical.source_type
        if kind == "ddl":
            table["queryable"] = False
            continue
        dialect = sqlglot_dialect(kind)
        table["sql_identifier"] = _table_sql(snapshot, physical, dialect)
        table["sql_dialect"] = dialect
        table["dataset"] = physical.name
        table["queryable"] = True


def _build_context(
    question: str,
    *,
    mode: str = MODE_INITIAL,
    source_ids: list[str] | None = None,
) -> dict[str, Any]:
    """L1 召回 + L2①–③（图补全/去重精排/上下文组装），按三级漏斗编排。

    Args:
        question: 问题原句（initial）或 component 文本（recall_more）。
        mode: ``initial``（走短路判定）| ``recall_more``（补召回，**永远
            四路全跑**——它的目的就是补全信息，短路会适得其反）。
        source_ids: 限定数据源；None 全部源。

    Returns:
        ``{"route", "route_reasons", "shortcut"?, "recall", "expansion",
        "packs", "scope", "ambiguities", "gap_terms", "semantic_versions",
        "warnings"}``。``route`` ∈ ``term_shortcut`` | ``full_recall``；
        短路路径下未跑的召回路以 ``channel_status=skipped`` 原样列出。
    """
    question = str(question or "").strip()
    if not question:
        raise ValueError("question 不能为空")
    workspace_id = workspace_context.current_workspace().workspace_id or "default"

    warnings: list[str] = []
    refs, snapshots = semantic_link.current_snapshots(warnings)
    if source_ids:
        snapshots = {sid: snapshot for sid, snapshot in snapshots.items() if sid in source_ids}
        refs = [ref for ref in refs if ref.source_id in source_ids]

    # ---- 第〇级：scale gate——小授权目录全量直读，跳过一切召回 ----
    # Only authorized, published workspace assets enter the full read; both
    # limits must pass. 门未过/目录不可用时带回 hybrid_recall trace 走漏斗。
    scale_trace: dict[str, Any] = {"strategy": "hybrid_recall", "reason": MODE_RECALL_MORE}
    if mode != MODE_RECALL_MORE:
        full_response, scale_trace = _full_context_gate(question, mode, workspace_id, snapshots, source_ids, warnings)
        if full_response is not None:
            _attach_execution_identities(full_response, snapshots)
            return full_response

    # ---- Knowledge discovery runs before either shortcut or full L2 expansion. ----
    retrieved, knowledge_roads, versions = _knowledge_roads(question, workspace_id, snapshots, source_ids, warnings)

    # ---- 第一级：术语和知识共同作为图入口，不能短路丢掉新知识关联 ----
    term_road: RoadResult | None = None
    verdict: shortcut.ShortcutVerdict | None = None
    if mode != MODE_RECALL_MORE:
        term_road = recall.recall_all(question, workspace_id, roads=("terms",))["terms"]
        term_expansion = graph_expand.expand(
            {"terms": term_road, **knowledge_roads},
            workspace_id,
            snapshots,
            knowledge_versions=versions,
            source_ids=source_ids,
        )
        _merge(warnings, term_road.warnings, term_expansion.warnings)
        verdict = shortcut.term_shortcut_verdict(term_road, term_expansion)
        extra_metrics = {hit.entity_id for hit in term_expansion.metrics}
        expanded_term_ids = {str(term.get("term_id")) for term in term_expansion.terms}
        knowledge_safe = (
            retrieved["channel_status"] != "unavailable"
            and term_expansion.knowledge_trace.get("path") != "unavailable"
            and (not verdict.term or expanded_term_ids <= {str(verdict.term.get("term_id"))})
            and (not verdict.metric_hit or extra_metrics <= {verdict.metric_hit.entity_id})
        )
        if verdict.eligible and knowledge_safe and verdict.metric_hit is not None and verdict.term is not None:
            response = _shortcut_context(
                ShortcutInput(
                    question=question,
                    mode=mode,
                    term=verdict.term,
                    metric_hit=verdict.metric_hit,
                    reasons=list(verdict.reasons),
                    term_road=term_road,
                    workspace_id=workspace_id,
                    snapshots=snapshots,
                    refs=refs,
                    source_ids=source_ids,
                    warnings=warnings,
                    scale_trace=scale_trace,
                    retrieved=retrieved,
                    knowledge_roads=knowledge_roads,
                    versions=versions,
                )
            )
            _attach_execution_identities(response, snapshots)
            return response

    # ---- 第二级：完整四路（第一级已跑的术语路复用，不重跑）----
    if term_road is None:
        # 补召回轮不做短路判定，但术语路仍先跑——扩展词要注入 schema 路
        term_road = recall.recall_all(question, workspace_id, roads=("terms",))["terms"]
        _merge(warnings, term_road.warnings)
    recall_results = {
        "terms": term_road,
        **knowledge_roads,
        **recall.recall_all(
            question,
            workspace_id,
            source_ids=source_ids,
            roads=("metrics", "schema", "values"),
            glossary_terms=recall.glossary_words(term_road),
        ),
    }
    for road in recall_results.values():
        _merge(warnings, road.warnings)

    expansion = graph_expand.expand(
        recall_results, workspace_id, snapshots, knowledge_versions=versions, source_ids=source_ids
    )
    _merge(warnings, expansion.warnings)

    packs = build_packs(recall_results, expansion, workspace_id, snapshots, refs, warnings=warnings,
                        source_ids=set(source_ids) if source_ids else None)
    _complete_knowledge(packs, expansion, source_ids, warnings)
    scope = scope_of(packs, source_id=(source_ids or [""])[0])
    ambiguities = _collect_ambiguities(recall_results, packs)

    route_reasons = list(verdict.reasons) if verdict is not None else [shortcut.REASON_RECALL_MORE]
    if verdict is not None and verdict.eligible:
        route_reasons.append("knowledge_requires_full_recall")
    if not packs.metrics_candidates:
        # 指标零候选 → 编排层落第三级 schema 探索（出口分流的程序化落点）
        route_reasons.append(shortcut.REASON_NO_METRIC_CANDIDATE)

    response = _assemble_context(
        mode=mode,
        question=question,
        route=shortcut.ROUTE_FULL_RECALL,
        route_tier=shortcut.route_tier(verdict),
        route_reasons=route_reasons,
        scale_gate=scale_trace,
        recall_payload={
            "terms": road_view(recall_results["terms"]),
            "metrics": road_view(recall_results["metrics"]),
            "schema": road_view(recall_results["schema"]),
            "values": road_view(recall_results["values"]),
            **{name: road_view(road) for name, road in knowledge_roads.items()},
        },
        expansion=expansion_view(expansion),
        packs=packs_view(packs),
        knowledge_retrieval=retrieved,
        scope=scope,
        ambiguities=ambiguities,
        gap_terms=shortcut.gap_terms(recall_results["terms"], expansion),
        semantic_versions=packs.semantic_versions,
        warnings=warnings,
    )

    _attach_execution_identities(response, snapshots)
    return response


def _full_context_gate(
    question: str,
    mode: str,
    workspace_id: str,
    snapshots: dict[str, Any],
    source_ids: list[str] | None,
    warnings: list[str],
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Scale gate：目录在字符/token 双预算内 → 全量直读响应；否则 None 走混合召回。

    Returns:
        (全量直读响应 | None, scale trace)。trace 两种走法都要用：
        直读成功记录门通过，未过/不可用记录回落原因。
    """
    from .full_context import catalog as full_catalog

    try:
        full_packs, scale_trace = full_catalog(workspace_id, snapshots, source_ids)
    except Exception as exc:  # noqa: BLE001 — unavailable catalog falls back to existing recall
        return None, {"strategy": "hybrid_recall", "reason": f"catalog_unavailable:{type(exc).__name__}"}
    if full_packs is None:
        return None, scale_trace
    from .graph_expand import Expansion

    expansion = Expansion(graph_status="ok", graph_path="full_context")
    scope = scope_of(full_packs, source_id=(source_ids or [""])[0])
    skipped = road_view(RoadResult("", (), CHANNEL_SKIPPED))
    values_road = _full_context_values(question, list(source_ids or snapshots), full_packs, warnings)
    recall_payload = dict.fromkeys(("terms", "metrics", "schema", "mappings", "rules"), skipped)
    recall_payload["values"] = road_view(values_road)
    response = _assemble_context(
        mode=mode,
        question=question,
        route="full_context",
        route_tier="full_context",
        route_reasons=["catalog_within_both_budgets"],
        scale_gate=scale_trace,
        recall_payload=recall_payload,
        expansion=expansion_view(expansion),
        packs=packs_view(full_packs),
        knowledge_retrieval={
            "strategy": "full_context",
            "stage": "scope_gate",
            "channel_status": ("ok" if full_packs.knowledge_assets or full_packs.knowledge_rules else "no_hit"),
            "hits": full_packs.knowledge_assets + full_packs.knowledge_rules,
            "warnings": [],
            "embedding_called": False,
        },
        scope=scope,
        ambiguities=_collect_ambiguities({"values": values_road}, full_packs),
        gap_terms=[],
        semantic_versions=full_packs.semantic_versions,
        warnings=warnings,
    )
    return response, scale_trace


def _full_context_values(question: str, source_ids: list[str], packs, warnings: list[str]) -> RoadResult:
    """Match question literals against the value dictionary for a full catalog read.

    The full read lists every column but none of their values, so without this a
    literal such as a place name present in two columns reaches planning with no
    hint of which column it filters. Only the dictionary is consulted, keeping
    the full-read promise of zero embedding calls.
    """
    from .context_pack import _value_candidates_by_column

    road_warnings: list[str] = []
    hits = sorted(recall.lexical_value_hits(question, source_ids, road_warnings),
                  key=lambda hit: (hit.channels[0][0] != "lexical:exact", hit.entity_id))
    _merge(warnings, road_warnings)
    road = RoadResult("value", tuple(hits[:VALUES_LIMIT]), CHANNEL_OK if hits else CHANNEL_NO_HIT,
                      tuple(road_warnings), raw_count=len(hits))
    candidates = _value_candidates_by_column(road)
    for table in packs.schema_tables:
        for column in table.columns:
            column["value_candidates"] = candidates.get(column.get("node_id") or "", [])
    return road


def _knowledge_roads(
    question: str,
    workspace_id: str,
    snapshots: dict[str, Any],
    source_ids: list[str] | None,
    warnings: list[str],
) -> tuple[dict[str, Any], dict[str, RoadResult], dict[str, Any]]:
    """知识发现（漏斗之前）：检索 + 转召回路；失败整路降级为 unavailable。"""
    from ..knowledge.retrieval import retrieve, as_roads

    active_release = store.get_active_release(workspace_id)
    versions = {
        "release_id": active_release.release_id if active_release else None,
        "snapshots": [{"source_id": sid, "snapshot_id": snapshot.snapshot_id} for sid, snapshot in snapshots.items()],
    }
    try:
        retrieved = retrieve(question, workspace_id, source_ids=source_ids, versions=versions)
    except Exception as exc:  # noqa: BLE001 — explicit discovery degradation; final rule verification fails closed
        retrieved = {
            "strategy": "lexical+embedding",
            "stage": "L1",
            "channel_status": "unavailable",
            "hits": [],
            "warnings": [f"knowledge_retrieval_failed:{type(exc).__name__}"],
        }
    knowledge_roads = as_roads(retrieved)
    _merge(warnings, retrieved["warnings"])
    return retrieved, knowledge_roads, versions


def _assemble_context(
    *,
    mode: str,
    question: str,
    route: str,
    route_tier: str,
    route_reasons: list[str],
    scale_gate: dict[str, Any],
    recall_payload: dict[str, Any],
    expansion: dict[str, Any],
    packs: dict[str, Any],
    knowledge_retrieval: dict[str, Any],
    scope: dict[str, Any],
    ambiguities: list[dict[str, Any]],
    gap_terms: list[dict[str, Any]],
    semantic_versions: dict[str, Any],
    warnings: list[str],
    shortcut_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """context 响应统一信封：三条路径（直读/短路/完整召回）共用同一份字段清单。

    ``materials`` 由 packs 投影（三条路径口径一致）。
    """
    payload: dict[str, Any] = {
        "mode": mode,
        "question": question,
        "route": route,
        "route_tier": route_tier,
        "route_reasons": route_reasons,
        "scale_gate": scale_gate,
        "recall": recall_payload,
        "expansion": expansion,
        "packs": packs,
        "materials": material_views(packs),
        "knowledge_retrieval": knowledge_retrieval,
        "scope": scope,
        "ambiguities": ambiguities,
        "gap_terms": gap_terms,
        "semantic_versions": semantic_versions,
        "warnings": warnings,
    }
    if shortcut_payload is not None:
        payload["shortcut"] = shortcut_payload
    return payload


@dataclass(frozen=True)
class ShortcutInput:
    """术语短路响应的组装输入（`_shortcut_context` 的具名收拢）。

    term / metric_hit 由调用点判定非 None 后传入；warnings / scale_trace
    等收集器随组装过程就地更新。
    """

    question: str
    mode: str
    term: dict[str, Any]
    metric_hit: RecallHit
    reasons: list[str]
    term_road: RoadResult
    workspace_id: str
    snapshots: dict[str, Any]
    refs: list[Any]
    source_ids: list[str] | None
    warnings: list[str]
    scale_trace: dict[str, Any]
    retrieved: dict[str, Any]
    knowledge_roads: dict[str, RoadResult]
    versions: dict[str, Any]


def _shortcut_context(inp: ShortcutInput) -> dict[str, Any]:
    """短路响应：以链指标为入口补全 scope（绑定表列 + join），组装窄包。

    链指标的绑定表列要第二跳才拿得到（第一跳是术语 → 指标）；
    ``seed_bound_columns=True`` 让绑定列参与横向扩展，否则短路包没有
    join 边，多表口径写不出 SQL。
    """
    metric_road = RoadResult("metric", (inp.metric_hit,), CHANNEL_OK)
    expansion = graph_expand.expand(
        {"metrics": metric_road, **inp.knowledge_roads},
        inp.workspace_id,
        inp.snapshots,
        seed_bound_columns=True,
        knowledge_versions=inp.versions,
        source_ids=inp.source_ids,
    )
    _merge(inp.warnings, expansion.warnings)

    packs = build_shortcut_packs(
        inp.term, inp.metric_hit.entity_id, expansion, inp.workspace_id, inp.snapshots, inp.refs
    )
    _complete_knowledge(packs, expansion, inp.source_ids, inp.warnings)
    scope = scope_of(packs, source_id=(inp.source_ids or [""])[0])
    skipped = road_view(RoadResult("", (), CHANNEL_SKIPPED))
    # 短路前置条件含「无歧义」——歧义恒空（有歧义不会走到这里）
    return _assemble_context(
        mode=inp.mode,
        question=inp.question,
        route=shortcut.ROUTE_TERM_SHORTCUT,
        route_tier=shortcut.TIER_A_SHORTCUT,
        route_reasons=inp.reasons,
        scale_gate=inp.scale_trace,
        recall_payload={
            "terms": road_view(inp.term_road),
            "metrics": skipped,
            "schema": skipped,
            "values": skipped,
            **{name: road_view(road) for name, road in inp.knowledge_roads.items()},
        },
        expansion=expansion_view(expansion),
        packs=packs_view(packs),
        knowledge_retrieval=inp.retrieved,
        scope=scope,
        ambiguities=[],
        gap_terms=[],
        semantic_versions=packs.semantic_versions,
        warnings=inp.warnings,
        shortcut_payload={
            "term_id": inp.term.get("term_id"),
            "term_name": inp.term.get("name"),
            "metric_key": inp.metric_hit.entity_id,
            "via": list(inp.metric_hit.matched_on),
        },
    )


def _merge(warnings: list[str], *groups) -> None:
    """告警去重合并（多路/多阶段同类告警只留一条）。"""
    for group in groups:
        for warning in group:
            if warning not in warnings:
                warnings.append(warning)


def _complete_knowledge(packs, expansion, source_ids, warnings) -> None:
    """L2 rule closure before QueryPlan, including rules with no lexical match."""
    from ..knowledge.selection import rules_for_context, asset_view

    packs.knowledge_assets = [asset_view(asset) for asset in expansion.knowledge_assets]
    refs = {item["asset_id"] for item in packs.knowledge_assets}
    refs.update(str(term["term_id"]) for term in packs.glossary)
    refs.update(str(metric["metric_key"]) for metric in packs.metrics_candidates + packs.metrics_selected)
    for table in packs.schema_tables:
        refs.add(table.table_id)
        refs.update(column["node_id"] for column in table.columns)
    try:
        result = rules_for_context(refs, source_ids=source_ids, versions=packs.semantic_versions)
        packs.knowledge_rules = result["rules"]
        packs.knowledge_rule_trace = result["trace"]
    except Exception as exc:  # noqa: BLE001 — visible partial state; validate_plan must reverify
        packs.knowledge_rule_trace = {
            "stage": "pre_plan",
            "rule_policy": "all_applicable",
            "status": "unavailable",
            "reason": type(exc).__name__,
        }
        _merge(warnings, [f"knowledge_rules_unavailable:{type(exc).__name__}"])


def _collect_ambiguities(recall_results: dict[str, RoadResult], packs) -> list[dict[str, Any]]:
    """歧义候选收集：同分多口径术语 + 维值多义（同值命中多列）。

    ``term_caliber`` 的形态（M4 §3.4）：被 ``mark_ambiguity`` 标 ambiguous 的
    术语按**命中片段**收敛为一条澄清，带 ``options``（每项 ``term_id`` /
    ``qualified_name`` / ``name`` / ``source``）与 ``ambiguous_kind`` 两轴分类：

    - ``mapping``：候选来自不同表/物理列（选哪张表、哪一列）；
    - ``reasoning``：同一业务对象的不同口径（同表不同列 / 同列不同定义）。

    逐术语各报一条空条目会让前端无法回填选择，也让用户面对多条重复澄清。
    """
    ambiguities: list[dict[str, Any]] = []
    groups = _ambiguous_term_groups(recall_results, packs)
    for token, terms in groups.items():
        options = [_term_caliber_option(term) for term in terms]
        ambiguous_kind = _ambiguity_axis(options)
        names = [str(option["name"]) for option in options if option.get("name")]
        ambiguities.append(
            {
                "kind": "term_caliber",
                "name": "、".join(dict.fromkeys(names)) or token,
                "detail": (
                    "同一业务对象存在多种口径，请指明口径定义"
                    if ambiguous_kind == "reasoning"
                    else "问题表述同分命中不同表/列口径，请指明目标"
                ),
                "ambiguous_kind": ambiguous_kind,
                "options": options,
            }
        )
    # 维值多义：同值命中不同列（「SP」是州还是城市）。
    # 只认词法命中——值在用户文本中字面出现才构成「指定过滤值」的证据；
    # 向量通道是跨语言联想（「卖得最好」↔ Sales Representative、「取消」↔
    # canceled），联想值参与判定会把分析性表述（「含取消订单在内」）误拦成
    # 过滤歧义，clarify gate 阻塞整条链路（F-053）。
    by_value: dict[str, list[str]] = {}
    for hit in recall_results.get("values", RoadResult("value", (), "unavailable")).hits:
        if not any(name.startswith("lexical") for name, _ in hit.channels):
            continue
        column_id = str(hit.payload.get("column_id") or "")
        if column_id:
            by_value.setdefault(hit.label, []).append(column_id)
    for value, column_ids in by_value.items():
        if len(set(column_ids)) > 1:
            ambiguities.append(
                {
                    "kind": "value_polysemy",
                    "value": value,
                    "columns": sorted(set(column_ids)),
                    "detail": f"取值 {value!r} 命中多列，请指明过滤目标",
                }
            )
    return ambiguities


def _ambiguous_term_groups(
    recall_results: dict[str, RoadResult], packs
) -> dict[str, list[dict[str, Any]]]:
    """被标 ambiguous 的术语按命中片段分组（同片段 → 同一歧义，收敛为一条）。

    ``mark_ambiguity`` 的判定要求「同通道同原始分且同问句片段」，因此同片段
    的同分术语就是同一个歧义的多解；片段不可得（向量档退化判定）时归入空键
    组，保持单条澄清。
    """
    tokens = _matched_token_by_term_id(recall_results)
    groups: dict[str, list[dict[str, Any]]] = {}
    for term in packs.glossary:
        if not term.get("ambiguous"):
            continue
        term_id = str(term.get("term_id") or "")
        groups.setdefault(tokens.get(term_id, ""), []).append(term)
    return groups


def _matched_token_by_term_id(recall_results: dict[str, RoadResult]) -> dict[str, str]:
    """术语路命中 → {term_id: matched_token}（term_view 不投影片段，按 id 关联）。"""
    tokens: dict[str, str] = {}
    road = recall_results.get("terms")
    hits = getattr(road, "hits", ()) if road is not None else ()
    for hit in hits:
        payload = hit.payload or {}
        term_id = str(payload.get("term_id") or hit.entity_id or "")
        if term_id:
            tokens[term_id] = str(payload.get("matched_token") or "")
    return tokens


def _term_caliber_option(term: dict[str, Any]) -> dict[str, Any]:
    """术语子包条目 → 澄清选项（缺投影字段时按来源域合理兜底）。"""
    source = term.get("source")
    source = dict(source) if isinstance(source, dict) else {}
    qualified_name = term.get("qualified_name") or _qualified_name_from_source(source)
    name = str(term.get("name") or term.get("label") or "")
    term_id = term.get("term_id") or qualified_name or name or None
    return {
        "term_id": term_id,
        "qualified_name": qualified_name,
        "name": name,
        "source": source,
    }


def _qualified_name_from_source(source: dict[str, Any]) -> str | None:
    """来源域 → 限定名兜底：列 ID 优先，其次表 ID，最后 db+table 拼接。"""
    for column in source.get("column_ids") or ():
        text = str(column or "").strip()
        if text:
            return text
    for table in source.get("table_ids") or ():
        text = str(table or "").strip()
        if text:
            return text
    table = source.get("table")
    if table:
        db = source.get("db")
        return f"{db}.{table}" if db else str(table)
    return None


def _ambiguity_axis(options: list[dict[str, Any]]) -> str:
    """澄清选项两轴分类：跨表/跨域 → ``mapping``；同表口径差异 → ``reasoning``。"""
    if len(options) < 2:
        return "mapping"
    identities = [_option_table_identity(option) for option in options]
    if any(table is None for _, table in identities):
        return "mapping"
    if len({table for _, table in identities}) > 1:
        return "mapping"
    if len({db for db, _ in identities if db}) > 1:
        return "mapping"
    return "reasoning"


def _option_table_identity(option: dict[str, Any]) -> tuple[str | None, str | None]:
    """选项 → (来源域, 表)：从限定名解析，缺失时回到 source 投影字段。"""
    source = option.get("source")
    source = source if isinstance(source, dict) else {}
    qualified = str(option.get("qualified_name") or "").strip()
    parts = [part for part in qualified.split(".") if part]
    db: str | None = None
    table: str | None = None
    if len(parts) >= 2:
        table = parts[-2]
        if len(parts) >= 3:
            db = parts[-3]
    if table is None:
        table_ids = [str(item) for item in source.get("table_ids") or () if str(item or "").strip()]
        if table_ids:
            table_parts = [part for part in table_ids[0].split(".") if part]
            table = table_parts[-1] if table_parts else None
            if db is None and len(table_parts) >= 2:
                db = table_parts[-2]
        elif source.get("table"):
            table = str(source["table"])
    if db is None:
        source_ids = [str(item) for item in source.get("source_ids") or () if str(item or "").strip()]
        if source_ids:
            db = source_ids[0]
        elif source.get("db"):
            db = str(source["db"])
    return db, table
