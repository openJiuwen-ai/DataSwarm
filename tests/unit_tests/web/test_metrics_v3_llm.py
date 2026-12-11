# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""V3 LLM 层测试：目录收窄 → 意图解析 → 反馈闭环（ask 双通路已退场）。

LLM 一律打桩（``metrics.llm.call_llm_sync`` 返回固定 JSON）——本文件测的是
**约束与降级逻辑**，不测模型质量。不打网络。
"""
from __future__ import annotations

import json

import pytest

from dataswarm.knowledge.engine.metrics import context as metrics_context
from dataswarm.knowledge.engine.metrics import intent as metrics_intent
from dataswarm.knowledge.engine.metrics import llm as metrics_llm
from dataswarm.knowledge.engine.metrics import service, versioning
from dataswarm.knowledge.engine.metrics.context import build_catalog
from dataswarm.knowledge.engine.metrics.intent import parse_intent
from tests.unit_tests.web.conftest import OSSIE_EXAMPLE, WORKSPACE, write_published_snapshot

AOV = "commerce.aov"
GMV = "commerce.gmv"


# ==========================================================================
# 桩与工具
# ==========================================================================
class _StubLLM:
    """按序吐出预设响应的 LLM 桩。"""

    def __init__(self, *responses: str):
        self.responses = list(responses)
        self.calls: list[str] = []

    def __call__(self, system_prompt: str, user_prompt: str, **kwargs) -> str:
        self.calls.append(user_prompt)
        return self.responses.pop(0) if self.responses else ""


def _spec_json(metric: str, group_by: str = "orders.region", grain: str = "") -> str:
    time_obj = {
        "dimension": "orders.paid_at",
        "start": "2026-08-01",
        "end_exclusive": "2026-09-01",
    }
    if grain:
        time_obj["grain"] = grain
    return json.dumps({
        "spec": {"metrics": [metric], "group_by": [group_by], "time": time_obj},
        "clarifications": [],
    })


@pytest.fixture
def published(e2e):
    """导入 + 确认 + 发布好的 e2e 环境。"""
    from dataswarm.knowledge.engine.metrics import store

    versioning.import_ossie(
        OSSIE_EXAMPLE.read_text(encoding="utf-8"), WORKSPACE,
        target_db_type="sqlite",
        datasource_resolver=lambda alias: e2e["business_ref"] if alias == "biz_sales" else None)
    revision_ids = [r.revision_id for m in store.list_defs(WORKSPACE)
                    for r in store.list_revisions(m.metric_id)]
    for revision_id in revision_ids:
        for mapping in store.list_concept_maps(revision_id, status="candidate"):
            if mapping.relation_type in ("numerator", "denominator"):
                versioning.confirm_mapping(mapping.mapping_id, confirmed_by="tester")
    write_published_snapshot(e2e)
    versioning.publish_release(WORKSPACE, revision_ids, graph_adapter=e2e["graph_adapter"],
                               label="V3", published_by="tester")
    return e2e


# ==========================================================================
# 目录收窄（context.build_catalog）
# ==========================================================================
def test_catalog_scores_and_threshold(published):
    """三路合并打分：图路可用时正常命中 > 0.60；问题无关时触发澄清。"""
    catalog = build_catalog("支付客单价", WORKSPACE)
    assert not catalog.needs_clarification
    assert catalog.entries[0].metric_key == AOV
    assert catalog.entries[0].confidence >= 0.60
    assert catalog.entries[0].score > 0
    assert AOV in catalog.keys

    unrelated = build_catalog("库存周转天数怎么算", WORKSPACE)
    assert unrelated.needs_clarification
    # 无关问题走空召回分支，同样必须澄清而非猜测
    assert "没有召回" in unrelated.clarification or "置信度不足" in unrelated.clarification


def test_catalog_without_semantic_snapshot_reweights(published):
    """无语义快照（源未采集）时 schema 路权重并入词法路，并记 warning——排序不变。"""
    import sqlite3

    meta_db = published["tmp_path"] / "meta.db"
    with sqlite3.connect(str(meta_db)) as conn:
        conn.execute("DELETE FROM dw_semantic_snapshots")
    catalog = build_catalog("支付客单价", WORKSPACE)
    assert "semantic_not_collected" in catalog.warnings
    assert not catalog.needs_clarification  # 0.65/0.20 权重下精确命中仍过阈值
    assert catalog.entries[0].metric_key == AOV


def test_catalog_excludes_unpublished(published, monkeypatch):
    """未发布指标被剔除且原因进 warnings。"""
    from dataswarm.knowledge.engine.metrics import store

    # 造一个未发布的候选指标（不发布）
    store.create_def(workspace_id=WORKSPACE, metric_key="commerce.pending_metric",
                     name="待发布指标", description="支付客单价相关但未发布")
    catalog = build_catalog("待发布指标", WORKSPACE)
    assert all(e.metric_key != "commerce.pending_metric" for e in catalog.entries)
    assert any("dropped_not_published:commerce.pending_metric" in w for w in catalog.warnings)


def test_catalog_never_leaks_full_metric_list(published):
    """进 prompt 的目录必须是收窄后的子集，不是全量指标清单。"""
    from dataswarm.knowledge.engine.metrics import store
    from dataswarm.knowledge.engine.metrics.context import catalog_to_prompt_json

    catalog = build_catalog("支付客单价", WORKSPACE)
    payload = json.loads(catalog_to_prompt_json(catalog))
    assert len(payload) <= 5
    assert len(payload) <= len(store.list_defs(WORKSPACE))


# ==========================================================================
# 意图解析（intent.parse_intent）
# ==========================================================================
def test_intent_happy_path(published, monkeypatch):
    """正常解析：LLM 输出合法 spec → QuerySpec 构造成功。"""
    stub = _StubLLM(_spec_json(AOV))
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("8月各地区支付客单价", WORKSPACE)
    result = parse_intent("8月各地区支付客单价", catalog)
    assert result.spec is not None
    assert result.spec.metrics == (AOV,)
    assert result.spec.group_by == ("orders.region",)


def test_intent_rejects_out_of_catalog_metric(published, monkeypatch):
    """目录外 metric_key 判无效并回喂重试；两次都无效 → 澄清。"""
    bad = json.dumps({"spec": {"metrics": ["commerce.not_in_catalog"],
                               "group_by": [], "time": {}}, "clarifications": []})
    stub = _StubLLM(bad, bad)
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("支付客单价", WORKSPACE)
    result = parse_intent("支付客单价", catalog)
    assert result.spec is None
    assert result.needs_clarification
    assert stub.calls  # 回喂过一次
    assert "不在候选目录内" in result.clarifications[0]


def test_intent_rejects_out_of_scope_dimension(published, monkeypatch):
    """group_by 越界（不在 allowed_dimensions）判无效。"""
    stub = _StubLLM(_spec_json(AOV, group_by="orders.order_id"),
                    _spec_json(AOV, group_by="orders.order_id"))
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("按订单号看客单价", WORKSPACE)
    result = parse_intent("按订单号看客单价", catalog)
    assert result.spec is None
    assert "允许维度" in result.clarifications[0] or "不在" in result.clarifications[0]


def test_intent_rejects_out_of_scope_grain(published, monkeypatch):
    """grain 越界判无效。"""
    stub = _StubLLM(_spec_json(AOV, grain="quarter"), _spec_json(AOV, grain="quarter"))
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("按季度看客单价", WORKSPACE)
    result = parse_intent("按季度看客单价", catalog)
    assert result.spec is None
    assert "quarter" in result.clarifications[0]


def test_intent_legitimate_clarification_not_retried(published, monkeypatch):
    """LLM 主动澄清（spec=null + clarifications）→ 直接返回澄清，不重试。"""
    legit = json.dumps({"spec": None, "clarifications": ["请问时间范围是哪个月？"]})
    stub = _StubLLM(legit)
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("支付客单价", WORKSPACE)
    result = parse_intent("支付客单价", catalog)
    assert result.spec is None
    assert result.clarifications == ("请问时间范围是哪个月？",)
    assert len(stub.calls) == 1  # 合法澄清不重试


def test_intent_json_failure_retries_once_then_clarifies(published, monkeypatch):
    """JSON 解析失败 → 重试 1 次；仍失败 → 降级澄清，不猜。"""
    stub = _StubLLM("这不是JSON", "还是不是JSON")
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("支付客单价", WORKSPACE)
    result = parse_intent("支付客单价", catalog)
    assert result.spec is None
    assert len(stub.calls) == 2
    assert "JSON" in result.clarifications[0]


def test_intent_llm_empty_string_degrades(published, monkeypatch):
    """LLM 返回空串 → 澄清（LLM 不可用），不重试。"""
    stub = _StubLLM()
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("支付客单价", WORKSPACE)
    result = parse_intent("支付客单价", catalog)
    assert result.spec is None
    assert "LLM 不可用" in result.clarifications[0]
    assert len(stub.calls) == 1


# ==========================================================================
# 术语口径注入（口径增强 A/C：definition 进 prompt、同分歧义确认指令）
# ==========================================================================
def _enable_glossary(monkeypatch):
    """术语通道可用：清 glossary 缓存 + faiss 打桩 None（红线见 expansion 测试）。"""
    from dataswarm.knowledge.engine.glossary import db as glossary_db
    from dataswarm.knowledge.engine.glossary import sync

    sync._reset_for_tests()
    glossary_db._ensured_refs.clear()
    monkeypatch.setattr(sync, "_faiss_store", lambda ws, dims=None: None)
    return glossary_db


def test_intent_prompt_includes_term_caliber(published, monkeypatch):
    """A：命中术语的 definition 进 intent prompt——LLM 按口径选指标。"""
    glossary_db = _enable_glossary(monkeypatch)
    glossary_db.create_term({"name": "支付客单价",
                             "definition": "已支付订单的金额与订单数之比",
                             "synonyms": ["客单价"]})

    stub = _StubLLM(_spec_json(AOV))
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("支付客单价", WORKSPACE)
    result = parse_intent("支付客单价", catalog)

    assert result.spec is not None
    assert "业务术语" in stub.calls[0]
    assert "已支付订单的金额与订单数之比" in stub.calls[0]
    assert "不能当作 metric_key" in stub.calls[0]


def test_intent_prompt_directive_on_ambiguous_terms(published, monkeypatch):
    """C：同分歧义术语的口径确认指令进 intent prompt（裁决不了就澄清不猜）。"""
    monkeypatch.setattr(
        metrics_context, "_glossary_expand",
        lambda q, w: ([{"name": "含税销售额", "definition": "含税口径的销售额",
                        "score": 0.9, "match_type": "like", "ambiguous": True}], []))

    stub = _StubLLM(_spec_json(AOV))
    monkeypatch.setattr(metrics_llm, "call_llm_sync", stub)
    catalog = build_catalog("支付客单价", WORKSPACE)
    result = parse_intent("支付客单价", catalog)

    assert result.spec is not None
    assert "[口径歧义] 含税销售额" in stub.calls[0]
    assert "clarifications" in stub.calls[0]


# ask() 双通路/兜底用例随 V2 ask 退场删除：主 Agent 直构 QuerySpec 走 query()
# 权威通路（对齐 test_metrics_v2_api / test_metrics_v4_routing 的迁移）；
# 受控探索由 service.explore 承接。


# ==========================================================================
# 反馈闭环 → verified_sql
# ==========================================================================
def test_feedback_verified_creates_reusable_sql(published, monkeypatch):
    """verified 反馈把 compiler 成功 SQL 固化进复用池，且只对 compiler 通路生效。"""
    from dataswarm.knowledge.engine.metrics import store

    # verified 只固化执行过的查询——直构 QuerySpec 走执行通路（ask 意图解析已退场）
    from dataswarm.knowledge.engine.metrics.model import QuerySpec
    executed = service.query(QuerySpec.from_dict(json.loads(_spec_json(AOV))["spec"]), WORKSPACE,
                             source_id="biz_sales")
    query_id = executed.query_id

    outcome = service.record_feedback(query_id, "verified", confirmed_by="tester")
    assert outcome["verified_id"]
    row = store.find_verified_sql(WORKSPACE, service._spec_digest_of(store.get_query(query_id)))
    assert row is not None
    assert row["sql_text"].upper().startswith("SELECT")

    # verified 通道必须能按 metric_key 检索到该行（回归：池行钉 revision_ids，
    # 旧实现 LIKE 匹配 metric_key 对着 rev_xxx 永远不命中，通道静默死掉）
    assert store.has_verified_sql_for(WORKSPACE, [AOV]) is True
    catalog = metrics_context.build_catalog("8月各地区支付客单价", WORKSPACE)
    aov_entry = next(e for e in catalog.entries if e.metric_key == AOV)
    assert dict(aov_entry.channels)["verified"] == 1.0, "verified 通道必须进打分"

    # llm 通路与失败查询不得固化
    outcome2 = service.record_feedback(query_id, "rejected")
    assert outcome2["verified_id"] is None


# ==========================================================================
# 打分权重单元断言
# ==========================================================================
def test_weights_constant_matches_design():
    """D9 权重 0.40/0.20/0.25/0.15 与阈值 0.60 必须与增补设计一致（改动需过评审）。"""
    assert (metrics_context.W_LEXICAL, metrics_context.W_GRAPH,
            metrics_context.W_SCHEMA, metrics_context.W_VERIFIED) == (0.40, 0.20, 0.25, 0.15)
    assert metrics_context.CLARIFY_THRESHOLD == 0.60
    assert (metrics_context.LEXICAL_LIMIT, metrics_context.GRAPH_LIMIT,
            metrics_context.SCHEMA_LIMIT, metrics_context.ENRICH_LIMIT) == (20, 10, 10, 5)
    assert metrics_intent._ALLOWED_FILTER_OPS <= {
        "=", "!=", "<>", ">", ">=", "<", "<=", "IN", "NOT IN", "LIKE"}
