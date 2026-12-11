# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-side integration: real discovery -> directed expansion -> pre-plan rules."""
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import full_context, graph_expand, service
from dataswarm.knowledge.engine.analysis.model import RoadResult
from dataswarm.knowledge.engine.knowledge import retrieval, selection, store
from dataswarm.knowledge.engine.semantic import semantica
from tests.unit_tests.web.test_analysis_shortcut import _snapshot, _install_metric_store, _term_hit


def _asset(asset_id, kind, title, scope):
    return {"asset_id": asset_id, "asset_type": kind, "title": title, "content": title,
            "status": "published", "revision": 1, "scope": scope,
            "source": {"document_version_id": "doc-v1", "evidence_id": "ev1"}}


@pytest.fixture
def env(monkeypatch):
    from dataswarm.knowledge.engine.analysis import field_context

    monkeypatch.setattr(field_context.repository, "read_field_profiles", lambda *_: {})
    snapshot = _snapshot(with_join=True)
    _install_metric_store(monkeypatch)
    base_get_revision = service.store.get_revision
    def get_revision(rid):
        revision = base_get_revision(rid)
        if revision:
            revision.definition_payload = lambda: {}
        return revision
    monkeypatch.setattr(service.store, "get_revision", get_revision)
    monkeypatch.setattr(service.workspace_context, "current_workspace", lambda: SimpleNamespace(workspace_id="ws"))
    monkeypatch.setattr(service.semantic_link, "current_snapshots", lambda _w: (
        [SimpleNamespace(source_id="src", snapshot_id=snapshot.snapshot_id)], {"src": snapshot}))
    monkeypatch.setattr(service.store, "get_active_release",
                        lambda _ws: SimpleNamespace(release_id="rel-1", revision_ids=[]))
    monkeypatch.setattr(service.store, "list_defs", lambda _ws: [SimpleNamespace(
        metric_key="commerce.gmv", status="active", current_revision_id="rev-1", name="GMV", description="")])
    monkeypatch.setattr(service.store, "list_concept_maps", lambda *_a, **_kw: [])
    monkeypatch.setattr(service.store, "list_bindings", lambda _rid: [SimpleNamespace(
        source_table="orders", column_map={"amount": "orders.amount_cny"}, datasource_ref="source", verify_status="verified")])
    monkeypatch.setattr(service.semantic_link, "resolve_source_map", lambda _ws, **kw: {"source": "src"})
    monkeypatch.setattr(full_context.glossary_db, "list_terms", lambda **_kw: [])

    monkeypatch.setattr(retrieval.embedding, "emb_available", lambda: False)
    assets = []
    from dataswarm.knowledge.engine.semantic import eligibility
    original_resolve = eligibility.resolve

    def resolve(workspace_id, kind, asset_id, **kwargs):
        if kind in {"knowledge", "rule", "mapping"}:
            row = next((item for item in assets if item["asset_id"] == asset_id), None)
            reason = selection.scope_reason(row["scope"], {"source_ids": kwargs.get("source_ids") or [],
                "semantic_versions": kwargs.get("versions") or {}}, set()) if row else "missing"
            return eligibility.Eligibility(bool(row and row["status"] == "published" and not reason), row, reason)
        return original_resolve(workspace_id, kind, asset_id, **kwargs)
    monkeypatch.setattr(eligibility, "resolve", resolve)
    monkeypatch.setattr(store, "list_assets",
                        lambda **kw: [a for a in assets if a["status"] == kw.get("status", a["status"])])
    monkeypatch.setenv("FULL_CONTEXT_MAX_CHARS", "1")

    def no_graph():
        raise RuntimeError("graph offline")
    monkeypatch.setattr(graph_expand, "from_environment", no_graph)
    monkeypatch.setattr(semantica, "from_environment", no_graph)
    monkeypatch.setattr(service.recall, "recall_all", lambda _q, _ws, **kw: {
        name: RoadResult(name, (), "no_hit") for name in kw.get("roads", ())})
    return assets, snapshot


@pytest.mark.parametrize("kind,road", [("rule", "rules"), ("mapping", "mappings")])
@pytest.mark.parametrize("mode", ["initial", "recall_more"])
def test_knowledge_is_seed_before_metric_and_schema_expansion(env, kind, road, mode):
    assets, _snapshot = env
    assets.extend([
        _asset("entry", kind, "有效订单", {"metric_keys": ["commerce.gmv"]}),
        _asset("mandatory", "rule", "完全不同的制度名称", {"metric_keys": ["commerce.gmv"]}),
        _asset("global", "rule", "业务域总则", {"workspace_wide": True}),
        _asset("other", "rule", "不相关规则", {"metric_keys": ["other.metric"]}),
    ])
    result = service.build_context("按有效订单统计收入", mode=mode, source_ids=["src"])
    assert result["route"] == "full_recall"
    assert result["recall"][road]["hits"][0]["entity_id"] == "entry"
    assert result["knowledge_retrieval"]["stage"] == "L1"
    assert {m["metric_key"] for m in result["packs"]["metrics_candidates"]} == {"commerce.gmv"}
    assert "amount_cny" in result["scope"]["tables"]["orders"]
    rules = {r["asset_id"] for r in result["packs"]["knowledge_rules"]}
    assert {"mandatory", "global"}.issubset(rules)
    assert "other" not in rules
    assert "mandatory" not in {h["entity_id"] for h in result["recall"]["rules"]["hits"]}
    assert result["packs"]["knowledge_rule_trace"]["status"] == "ok"
    assert result["expansion"]["knowledge"]["path"] == "metadata_fallback"


def test_small_catalog_reads_rules_without_any_retrieval(env, monkeypatch):
    assets, _snapshot = env
    assets.append(_asset("rule1", "rule", "有效订单", {"workspace_wide": True}))
    monkeypatch.setenv("FULL_CONTEXT_MAX_CHARS", "30000")
    monkeypatch.setenv("FULL_CONTEXT_MAX_TOKENS", "30000")
    monkeypatch.setattr(retrieval, "retrieve",
                        lambda *_a, **_kw: pytest.fail("full read must skip knowledge retrieval"))
    monkeypatch.setattr(service.recall, "recall_all",
                        lambda *_a, **_kw: pytest.fail("full read must skip original roads"))
    result = service.build_context("有效订单")
    assert result["route"] == "full_context"
    assert result["scale_gate"]["embedding_called"] is False
    assert result["scale_gate"]["rule_count"] == 1
    assert result["knowledge_retrieval"]["hits"][0]["asset_id"] == "rule1"
    # Only the value dictionary is consulted on a full read (no embedding); other roads stay skipped.
    assert all(road["channel_status"] == "skipped" for name, road in result["recall"].items() if name != "values")
    assert result["recall"]["values"]["channel_status"] == "no_hit"
    assert "rule:rule1" in {m["material_id"] for m in result["materials"]}


def test_rule_descriptions_count_toward_scale_gate(env, monkeypatch):
    assets, snapshot = env
    monkeypatch.setenv("FULL_CONTEXT_MAX_CHARS", "10000")
    monkeypatch.setenv("FULL_CONTEXT_MAX_TOKENS", "100000")
    assert full_context.catalog("ws", {"src": snapshot}, None)[0] is not None
    rule = _asset("large", "rule", "总则", {"workspace_wide": True})
    rule["content"] = "x" * 11000
    assets.append(rule)
    packs, trace = full_context.catalog("ws", {"src": snapshot}, None)
    assert packs is None and trace["chars"] > trace["max_chars"]


def test_l1_filters_expired_retired_and_cross_source_knowledge(env):
    assets, _snapshot = env
    assets.extend([
        _asset("expired", "rule", "有效订单", {"valid_to": "2000-01-01T00:00:00Z"}),
        _asset("foreign", "mapping", "有效订单", {"source_ids": ["other"]}),
        {**_asset("retired", "entity", "有效订单", {}), "status": "retired"},
        _asset("ok", "rule", "有效订单", {"source_ids": ["src"]}),
    ])
    assert [h["asset_id"] for h in retrieval.retrieve("有效订单", "ws", source_ids=["src"])["hits"]] == ["ok"]


def test_rule_discovery_has_its_own_limit(env):
    assets, _snapshot = env
    assets.extend(_asset(f"e{i}", "mapping", "有效订单", {}) for i in range(10))
    assets.append(_asset("r1", "rule", "有效订单", {}))
    hits = retrieval.retrieve("有效订单", "ws", limit=1)["hits"]
    assert {hit["asset_type"] for hit in hits} == {"mapping", "rule"}


def test_legacy_entity_assets_are_not_recalled(env):
    """Entity 已降级为 term：存量 entity 资产不再进 L1 通道与上下文包。"""
    assets, _snapshot = env
    assets.append(_asset("legacy", "entity", "有效订单", {"metric_keys": ["commerce.gmv"]}))
    result = service.build_context("按有效订单统计收入", mode="initial", source_ids=["src"])
    assert "entities" not in result["recall"]
    assert all(hit["asset_type"] != "entity" for hit in result["knowledge_retrieval"]["hits"])
    assert all(a.get("asset_type") != "entity" for a in result["packs"]["knowledge_assets"])


def test_shortcut_keeps_knowledge_and_preplan_rules(env, monkeypatch):
    assets, _snapshot = env
    assets.extend([_asset("m1", "mapping", "东南", {"metric_keys": ["commerce.gmv"]}),
                   _asset("r1", "rule", "日期约束", {"metric_keys": ["commerce.gmv"]})])
    term = _term_hit("t_gmv", "GMV", lexical=1.0)
    monkeypatch.setattr(service.recall, "recall_all", lambda *_a, **kw: {
        name: RoadResult("term", (term,), "ok") for name in kw["roads"]})

    def relations(_ws, terms, metrics, _cols):
        return {"term_to_metrics": [("t_gmv", "commerce.gmv")] if terms else [],
                "metric_to_terms": [],
                "metric_to_columns": [("col:mysql:src:shop.orders.amount_cny", "usesColumn")] if metrics else []}
    monkeypatch.setattr(graph_expand, "_cross_edges_from_metadata", relations)
    result = service.build_context("东南 GMV")
    assert result["route"] == "term_shortcut"
    assert result["recall"]["mappings"]["hits"][0]["entity_id"] == "m1"
    assert {r["asset_id"] for r in result["packs"]["knowledge_rules"]} == {"r1"}
    assert result["packs"]["knowledge_assets"][0]["asset_id"] == "m1"


def test_selected_rule_provides_reviewed_refs_for_final_rule_recheck(env):
    assets, _snapshot = env
    assets.extend([_asset("r1", "rule", "有效订单", {"metric_keys": ["commerce.gmv"]}),
                   _asset("r2", "rule", "附加约束", {"metric_keys": ["commerce.gmv"]})])
    result = selection.resolve_for_plan({"components": [{"material_refs": ["rule:r1"]}]})
    assert {r["asset_id"] for r in result["rules"]} == {"r1", "r2"}


def test_metric_bound_column_rules_survive_final_plan_recheck(env):
    assets, snapshot = env
    assets.append(_asset("column_rule", "rule", "金额列的业务约束", {
        "column_ids": ["col:mysql:src:shop.orders.amount_cny"]}))
    plan = {"metrics_selected": [{"metric_key": "commerce.gmv", "revision_id": "rev-1"}],
            "components": [{"selected_metrics": ["commerce.gmv"]}]}
    selection.bind_plan_refs(plan, "ws", {"src": snapshot})
    result = selection.resolve_for_plan(plan)
    assert result["rules"][0]["asset_id"] == "column_rule"


def test_rule_views_carry_no_source_provenance(env):
    """LLM 面规则视图不带 source 出处（14 键审计元数据不进上下文；溯源走 store + evidence 区）。"""
    assets, _snapshot = env
    assets.append(_asset("r1", "rule", "有效订单", {"workspace_wide": True}))
    result = service.build_context("按有效订单统计收入", mode="initial", source_ids=["src"])
    assert result["packs"]["knowledge_rules"], "前提：召回闭合产出规则"
    assert all("source" not in rule for rule in result["packs"]["knowledge_rules"])
    assert all("source" not in asset for asset in result["packs"]["knowledge_assets"])
    plan_result = selection.resolve_for_plan({"components": [{"material_refs": ["rule:r1"]}]})
    assert all("source" not in rule for rule in plan_result["rules"])
    # P0-1b：全局区一份全文（含 content），每成分只挂引用（asset_id+title）
    assert all("content" in rule for rule in plan_result["rules"])
    for component in plan_result["components"].values():
        assert component["rules"], "前提：该成分适用规则非空"
        assert all(set(rule) == {"asset_id", "title"} for rule in component["rules"])
        global_ids = {rule["asset_id"] for rule in plan_result["rules"]}
        assert all(rule["asset_id"] in global_ids for rule in component["rules"])
    # 引用证据（紧凑出处）仍在 evidence 区，溯源不丢
    assert plan_result["evidence"], "resolve_for_plan 应保留 evidence 引用区"


def test_rule_and_dimension_materials_are_reference_form(env):
    """materials 中规则/映射只出引用形态（正文已在 packs 单份）；维度素材不带快照字段。"""
    assets, _snapshot = env
    assets.extend([_asset("r1", "rule", "有效订单", {"workspace_wide": True}),
                   _asset("m1", "mapping", "有效订单", {"metric_keys": ["commerce.gmv"]})])
    result = service.build_context("按有效订单统计收入", mode="initial", source_ids=["src"])
    by_id = {m["material_id"]: m for m in result["materials"]}
    for mid in ("rule:r1", "mapping:m1"):
        assert mid in by_id
        assert set(by_id[mid]) == {"material_id", "kind", "asset_id", "title"}
    dimensions = [m for m in result["materials"] if m["kind"] == "dimension"]
    assert dimensions
    assert all(set(m) == {"material_id", "kind", "name", "table"} for m in dimensions)
    # 列素材保持全字段（写 SQL 需要 name/table/comment）
    columns = [m for m in result["materials"] if m["kind"] == "column"]
    assert columns and all({"material_id", "name", "table", "source_id", "snapshot_id"} <= set(m) for m in columns)


def test_metadata_binding_ref_must_be_unique_across_sources(env):
    _assets, snapshot = env
    from copy import deepcopy
    duplicate = deepcopy(snapshot)
    expansion = graph_expand.Expansion()
    graph_expand._add_column_candidate(expansion, {"a": snapshot, "b": duplicate},
                                      "col::orders.amount_cny", "graph:usesColumn")
    assert not expansion.columns
    assert expansion.dropped[0]["reason"] == "binding_column_missing_or_ambiguous"


def test_knowledge_extra_metric_prevents_term_shortcut(env, monkeypatch):
    assets, _snapshot = env
    assets.append(_asset("m1", "mapping", "东南", {"metric_keys": ["other.metric"]}))
    term = _term_hit("t_gmv", "GMV", lexical=1.0)
    monkeypatch.setattr(service.recall, "recall_all", lambda *_a, **kw: {
        name: RoadResult("term", (term,), "ok") if name == "terms" else RoadResult(name, (), "no_hit")
        for name in kw["roads"]})
    monkeypatch.setattr(graph_expand, "_cross_edges_from_metadata", lambda _ws, terms, _metrics, _cols: {
        "term_to_metrics": [("t_gmv", "commerce.gmv")] if terms else [],
        "metric_to_terms": [], "metric_to_columns": []})
    result = service.build_context("东南 GMV")
    assert result["route"] == "full_recall"
    assert "knowledge_requires_full_recall" in result["route_reasons"]


def test_graph_edge_cannot_override_reviewed_knowledge_relation(env, monkeypatch):
    assets, _snapshot = env
    assets.append(_asset("r1", "rule", "有效订单", {"metric_keys": ["commerce.gmv"]}))
    monkeypatch.setattr(semantica, "from_environment", lambda: SimpleNamespace(read_neighbors=lambda *_a, **_kw: [
        {"source": "knowledge:ws:r1", "target": "metric:ws:invented", "type": "appliesTo"}]))
    result = service.build_context("有效订单")
    assert {m["metric_key"] for m in result["packs"]["metrics_candidates"]} == {"commerce.gmv"}
    assert result["expansion"]["knowledge"]["edges"][0]["via"] == "metadata"


def test_metric_linked_term_rules_survive_final_plan_recheck(env, monkeypatch):
    assets, snapshot = env
    assets.append(_asset("term_rule", "rule", "术语约束", {"term_ids": ["t_gmv"]}))
    from dataswarm.knowledge.engine.metrics import graph_projection
    monkeypatch.setattr(service.store, "list_concept_maps", lambda *_a, **_kw: [SimpleNamespace(
        relation_type="measuresConcept", target_ref="t_gmv")])
    monkeypatch.setattr(graph_projection, "resolve_term", lambda _ref: {"term_id": "t_gmv", "status": "active"})
    plan = {"metrics_selected": [{"metric_key": "commerce.gmv", "revision_id": "rev-1"}],
            "components": [{"selected_metrics": ["commerce.gmv"]}]}
    selection.bind_plan_refs(plan, "ws", {"src": snapshot})
    assert selection.resolve_for_plan(plan)["rules"][0]["asset_id"] == "term_rule"


# ==========================================================================
# 发布门禁：无绑定的 mapping / 无标记的 rule 不允许进入发布层
# ==========================================================================

_DOC_TEXT = "前述东南地区包括SP等州。"


def _publishable(kind, scope):
    """带完整证据链的资产（validate_publication 的前置校验要回源文档）。"""
    quote = _DOC_TEXT[2:13]
    asset = _asset("gate", kind, "东南地区州代码", scope)
    asset["source"] = {"document_id": "doc-1", "document_version_id": "dv-1", "evidence_id": "ev1",
                       "evidence_span": {"start": 2, "end": 13}, "evidence_quote": quote}
    return asset


@pytest.fixture
def doc_env(env, monkeypatch):
    from dataswarm.knowledge.engine.knowledge import documents
    monkeypatch.setattr(documents, "get_document",
                        lambda _vid: {"document_id": "doc-1", "text": _DOC_TEXT})
    from dataswarm.knowledge.engine.semantic import repository
    monkeypatch.setattr(repository, "current_source", lambda _sid: {
        "enabled": 1, "binding_generation": 1, "current_snapshot_id": env[1].snapshot_id})
    return env


def test_publication_gate_rejects_unbound_mapping(doc_env):
    from dataswarm.knowledge.engine.knowledge.publication import validate_publication
    with pytest.raises(ValueError, match="physical targets"):
        validate_publication(_publishable("mapping", {"source_ids": ["src"]}))


def test_publication_gate_rejects_unmarked_unbound_rule(doc_env):
    from dataswarm.knowledge.engine.knowledge.publication import validate_publication
    # source_ids 描述来源而非适用对象——不能替代显式 workspace_wide
    with pytest.raises(ValueError, match="workspace_wide"):
        validate_publication(_publishable("rule", {"source_ids": ["src"]}))
    # 显式全局标记可发布
    validate_publication(_publishable("rule", {"workspace_wide": True}))


def test_publication_gate_accepts_bound_mapping(doc_env):
    from dataswarm.knowledge.engine.knowledge.publication import validate_publication
    validate_publication(_publishable("mapping", {"column_ids": ["customers.region"]}))
    with pytest.raises(ValueError, match="physical targets"):
        validate_publication(_publishable("mapping", {"dimensions": ["customer_state"]}))


def test_normalize_scope_refs_pins_logical_names(doc_env):
    from dataswarm.knowledge.engine.knowledge.publication import normalize_scope_refs
    asset = _publishable("mapping", {"column_ids": ["customers.region", "no.such_column"],
                                     "table_ids": ["customers"]})
    normalized = normalize_scope_refs(asset)
    assert normalized["scope"]["column_ids"] == ["col:mysql:src:shop.customers.region", "no.such_column"]
    assert normalized["scope"]["table_ids"] == ["tbl:mysql:src:shop.customers"]


# ==========================================================================
# 读侧贯通：绑定了列的 mapping 必须把列带进 L2 扩展与上下文
# ==========================================================================

def test_mapping_bound_column_flows_into_expansion_and_context(env):
    assets, _snapshot = env
    assets.append(_asset("m1", "mapping", "东南", {
        "column_ids": ["col:mysql:src:shop.customers.region"]}))
    result = service.build_context("东南订单")
    assert result["recall"]["mappings"]["hits"][0]["entity_id"] == "m1"
    # L2 定向关系扩展：知识 → appliesTo → 列（快照回源复验通过）
    added = [c for c in result["expansion"]["columns_added"]
             if c["entity_id"] == "col:mysql:src:shop.customers.region"]
    assert added and "graph:knowledge:appliesTo" in added[0]["via"]
    # 知识带出的列参与 schema 横向扩展 → customers 全列进上下文 scope
    assert "region" in result["scope"]["tables"]["customers"]
    assert result["expansion"]["knowledge"]["unbound"] is False
    assert result["expansion"]["knowledge"]["asset_count"] == 1


def test_unbound_unmarked_rule_is_not_a_global_rule(env):
    assets, _snapshot = env
    assets.extend([
        _asset("debt", "rule", "完全不同的制度名称", {"source_ids": ["src"]}),
        _asset("marked", "rule", "业务域总则", {"workspace_wide": True}),
    ])
    result = service.build_context("按有效订单统计收入")
    rule_ids = {r["asset_id"] for r in result["packs"]["knowledge_rules"]}
    assert "debt" not in rule_ids
    assert "marked" in rule_ids
