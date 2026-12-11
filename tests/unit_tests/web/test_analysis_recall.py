# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis/recall.py + model.rrf_fuse 单测（阶段 E：L1 四路召回）。

- rrf_fuse：双路印证压制单路（数学性质）、排名写回、channels 跨通道归并
- 术语路：glossary resolve 打桩 → 词法(alias/like 档位门槛) + 向量 RRF、
  deprecated 术语剔除、unavailable 降级
- 指标路：词法 search_defs + 向量 embedding 打桩、published 限定、门槛过滤
- schema 路：semantic_link 助手打桩、快照缺席 unavailable
- 维值路：repository.recall_value_dict 打桩、多源合并
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.analysis import recall as analysis_recall
from dataswarm.knowledge.engine.analysis.model import RecallHit, rrf_fuse


# ==========================================================================
# RRF 融合（打分契约核心）
# ==========================================================================

def test_rrf_double_channel_beats_single():
    """双路印证的候选结构性压制单路（零调参）——方案 L1 核心设计。"""
    hit_a_lex = RecallHit("term", "A", "A", channels=[("lexical", 0.9)], matched_on=["alias"])
    hit_a_vec = RecallHit("term", "A", "A", channels=[("vector", 0.71)], matched_on=["emb"])
    hit_b_vec = RecallHit("term", "B", "B", channels=[("vector", 0.68)], matched_on=["emb"])
    # A 在词法第 1 + 向量第 1（双路印证）；B 仅向量第 2
    ranked = rrf_fuse({"lexical": [hit_a_lex], "vector": [hit_a_vec, hit_b_vec]})
    assert ranked[0].entity_id == "A"
    # A = 1/61 + 1/61 ≈ 0.0328；B = 1/62 ≈ 0.0161 —— 领先翻倍
    assert ranked[0].rrf_score == pytest.approx(2 / 61, rel=1e-6)
    assert ranked[1].rrf_score == pytest.approx(1 / 62, rel=1e-6)
    assert [h.rank for h in ranked] == [1, 2]
    # 跨通道 channels 归并（原始分保留）
    assert dict(ranked[0].channels) == {"lexical": 0.9, "vector": 0.71}


def test_rrf_empty_and_unknown_floor():
    assert rrf_fuse({}) == []
    hit = RecallHit("term", "X", "X", channels=[("lexical", 1.0)], matched_on=["alias"])
    ranked = rrf_fuse({"lexical": [hit]})
    assert ranked[0].rrf_score == pytest.approx(1 / 61, rel=1e-6)


# ==========================================================================
# 术语路
# ==========================================================================

def _term(term_id: str, name: str, *, status: str = "active") -> dict:
    return {"term_id": term_id, "name": name, "definition": f"{name}的定义",
            "synonyms_list": [], "status": status, "updated_at": "2026-10-01"}


def test_terms_road_lexical_and_vector_rrf(monkeypatch):
    from dataswarm.knowledge.engine.glossary import recall as glossary_recall

    monkeypatch.setattr(glossary_recall, "resolve", lambda q, limit=10: {
        "query": q, "degraded": False, "query_vectors": [],
        "matches": [
            {"term": _term("t1", "商品交易总额"), "score": 1.0, "match_type": "alias",
             "scores": {"alias": 1.0, "vector": 0.71, "like": 0.9}},
            {"term": _term("t2", "退款金额"), "score": 0.68, "match_type": "vector",
             "scores": {"alias": 0.0, "vector": 0.68, "like": 0.0}},
            # definition 档 0.25 —— 低于词法门槛 0.7，不参与融合
            {"term": _term("t3", "长尾术语"), "score": 0.25, "match_type": "like",
             "scores": {"alias": 0.0, "vector": 0.0, "like": 0.25}},
            # deprecated 不入范围
            {"term": _term("t4", "已废弃"), "score": 1.0, "match_type": "alias",
             "scores": {"alias": 1.0, "vector": 0.0, "like": 0.0}, "term_status": "deprecated"},
        ],
        "warnings": [],
    })
    # t4 的 status 在 term dict 里——resolve 桩直接给出（status=deprecated 由 term dict 表达）
    road = analysis_recall._recall_terms("流水")
    ids = [hit.entity_id for hit in road.hits]
    assert "t1" in ids and "t2" in ids
    assert "t3" not in ids          # definition 档被门槛拦下
    assert road.hits[0].entity_id == "t1"
    assert road.channel_status == "ok"


def test_terms_road_deprecated_filtered(monkeypatch):
    from dataswarm.knowledge.engine.glossary import recall as glossary_recall

    monkeypatch.setattr(glossary_recall, "resolve", lambda q, limit=10: {
        "query": q, "degraded": False, "query_vectors": [],
        "matches": [
            {"term": {**_term("t4", "已废弃"), "status": "deprecated"},
             "score": 1.0, "match_type": "alias",
             "scores": {"alias": 1.0, "vector": 0.0, "like": 0.0}},
        ],
        "warnings": [],
    })
    road = analysis_recall._recall_terms("已废弃")
    assert road.hits == () and road.channel_status == "no_hit"


def test_terms_road_unavailable(monkeypatch):
    from dataswarm.knowledge.engine.glossary import recall as glossary_recall

    def _boom(query, limit=10):
        raise RuntimeError("db down")

    monkeypatch.setattr(glossary_recall, "resolve", _boom)
    road = analysis_recall._recall_terms("任何")
    assert road.channel_status == "unavailable"
    assert any("glossary_unavailable" in w for w in road.warnings)


# ==========================================================================
# 指标路
# ==========================================================================

class _FakeMetric:
    def __init__(self, key, revision_id, *, status="active"):
        self.metric_key = key
        self.name = key
        self.status = status
        self.current_revision_id = revision_id


class _FakeRevision:
    def __init__(self, revision_id, *, status="published", display_name=""):
        self.revision_id = revision_id
        self.status = status
        self.display_name = display_name


def test_metrics_road_published_only_and_floors(monkeypatch):
    from dataswarm.knowledge.engine.metrics import store as metric_store

    revisions = {
        "rev-ok": _FakeRevision("rev-ok", status="published", display_name="GMV"),
        "rev-draft": _FakeRevision("rev-draft", status="draft"),
    }
    monkeypatch.setattr(metric_store, "search_defs", lambda ws, q, limit=20: [
        (_FakeMetric("commerce.gmv", "rev-ok"), 0.9, "name"),
        (_FakeMetric("commerce.draft", "rev-draft"), 0.85, "name"),   # draft 剔除
        (_FakeMetric("commerce.low", "rev-ok"), 0.4, "description"),  # 低于门槛
    ])
    monkeypatch.setattr(metric_store, "get_revision",
                        lambda rid: revisions.get(rid))
    from dataswarm.knowledge.engine.metrics import embedding
    monkeypatch.setattr(embedding, "emb_available", lambda: False)

    road = analysis_recall._recall_metrics("GMV 多少", "ws")
    assert [hit.entity_id for hit in road.hits] == ["commerce.gmv"]
    assert road.channel_status == "ok"


def test_metrics_road_vector_channel(monkeypatch):
    from dataswarm.knowledge.engine.metrics import embedding
    from dataswarm.knowledge.engine.metrics import store as metric_store

    monkeypatch.setattr(metric_store, "search_defs", lambda ws, q, limit=20: [])
    monkeypatch.setattr(metric_store, "get_def_by_key",
                        lambda ws, key: _FakeMetric(key, "rev-ok"))
    monkeypatch.setattr(metric_store, "get_revision",
                        lambda rid: _FakeRevision("rev-ok", display_name="GMV"))
    monkeypatch.setattr(embedding, "emb_available", lambda: True)

    class _Outcome:
        ok = True
        vectors = ((1.0,),)
        texts = ("query",)
        dims = 1
        error = ""

    monkeypatch.setattr(embedding, "query_vectors", lambda q: _Outcome())
    monkeypatch.setattr(embedding, "metric_docs", lambda ws: [])
    monkeypatch.setattr(embedding, "load_or_build",
                        lambda workspace_id, scope_id, docs, warnings: object())
    # rank 输出：(metric_key, score, text_idx)——一个过门槛一个不过
    monkeypatch.setattr(embedding, "rank", lambda index, vectors: [
        ("commerce.gmv", 0.75, 0),
        ("commerce.noise", 0.45, 0),  # 低于 VECTOR_FLOOR
    ])
    road = analysis_recall._recall_metrics("成交规模", "ws")
    assert [hit.entity_id for hit in road.hits] == ["commerce.gmv"]
    assert dict(road.hits[0].channels)["vector"] == 0.75


# ==========================================================================
# schema 路
# ==========================================================================

def test_schema_road_not_collected(monkeypatch):
    from dataswarm.knowledge.engine.metrics import semantic_link

    monkeypatch.setattr(semantic_link, "current_snapshots",
                        lambda warnings: ([], {}))
    road = analysis_recall._recall_schema("订单金额", "ws")
    assert road.channel_status == "unavailable"
    assert "semantic_not_collected" in road.warnings


def test_schema_road_lexical_and_vector(monkeypatch):
    from dataswarm.knowledge.engine.metrics import semantic_link
    from dataswarm.knowledge.engine.metrics.semantic_link import SchemaHit

    refs = [type("Ref", (), {"source_id": "src", "snapshot_id": "snap-1"})()]
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda warnings: (refs, {"src": object()}))
    monkeypatch.setattr(semantic_link, "search_terms", lambda q, extra_terms=(): ["订单金额"])
    monkeypatch.setattr(
        semantic_link, "lexical_schema_hits",
        lambda snapshots, terms, limit=50: [
            SchemaHit("col:mysql:src:shop.orders.amount_cny", "col", "订单金额",
                      "orders.amount_cny", 0.95, ("label",)),
            SchemaHit("col:mysql:src:shop.orders.note", "col", "备注",
                      "orders.note", 0.4, ("comment",)),  # 低于门槛
        ])
    monkeypatch.setattr(
        semantic_link, "emb_schema_hits",
        lambda ws, q, snapshots: (
            {"col:mysql:src:shop.orders.region": (0.72, "整句")},
            ["emb_unavailable_x"],
        ))
    monkeypatch.setattr(semantic_link, "snapshot_index", lambda snapshots: {})
    monkeypatch.setattr(
        semantic_link, "node_attributes",
        lambda snapshots, node_id: ("shop", "orders.region", "col"))

    road = analysis_recall._recall_schema("订单金额 华东", "ws")
    ids = [hit.entity_id for hit in road.hits]
    assert "col:mysql:src:shop.orders.amount_cny" in ids
    assert "col:mysql:src:shop.orders.region" in ids
    assert "col:mysql:src:shop.orders.note" not in ids
    assert road.channel_status == "ok"


# ==========================================================================
# 维值路
# ==========================================================================

def test_values_road_exact_then_substring(monkeypatch):
    from dataswarm.knowledge.engine.semantic import repository as sem_repo

    monkeypatch.setattr(
        sem_repo, "recall_value_dict",
        lambda source_id, q, limit=5: [
            {"value_id": "v1", "column_id": "col:orders.region", "table_id": "t",
             "value_text": "华东", "snapshot_id": "s", "match_type": "exact"},
            {"value_id": "v2", "column_id": "col:orders.state", "table_id": "t",
             "value_text": "华东大区", "snapshot_id": "s", "match_type": "substring"},
        ])
    road = analysis_recall._recall_values("华东", ["src"], "ws")
    assert [hit.label for hit in road.hits] == ["华东", "华东大区"]
    assert road.hits[0].payload["column_id"] == "col:orders.region"
    assert road.channel_status == "ok"


def test_values_road_no_source_unavailable(monkeypatch):
    from dataswarm.knowledge.engine.metrics import semantic_link

    monkeypatch.setattr(semantic_link, "current_snapshots", lambda warnings: ([], {}))
    road = analysis_recall._recall_values("华东", None, "ws")
    assert road.channel_status == "unavailable"


def test_values_road_matches_by_token_not_whole_sentence(monkeypatch):
    """问句分词后逐 token 匹配字典值（整句匹配不到任何枚举值）。"""
    from dataswarm.knowledge.engine.semantic import repository as sem_repo

    captured: list[str] = []

    def _fake_recall(source_id, query, limit=5):
        captured.append(query)
        if query == "north":
            return [{"value_id": "v1", "column_id": "col:orders.region", "table_id": "t",
                     "value_text": "north", "snapshot_id": "s", "match_type": "exact"}]
        return []

    monkeypatch.setattr(sem_repo, "recall_value_dict", _fake_recall)
    from dataswarm.knowledge.engine.metrics import embedding
    monkeypatch.setattr(embedding, "emb_available", lambda: False)
    road = analysis_recall._recall_values("north region orders amount", ["src"], "ws")
    # 整句不应作为唯一查询——token 级匹配发生
    assert "north" in captured
    assert [hit.label for hit in road.hits] == ["north"]
    assert road.hits[0].payload["column_id"] == "col:orders.region"


def test_values_road_vector_channel_rrf(monkeypatch):
    """向量通道命中（跨语言/简称场景）与词法 RRF 融合。"""
    from dataswarm.knowledge.engine.metrics import embedding
    from dataswarm.knowledge.engine.semantic import repository as sem_repo

    monkeypatch.setattr(sem_repo, "recall_value_dict",
                        lambda source_id, query, limit=5: [
                            {"value_id": "v-lex", "column_id": "col:orders.region",
                             "table_id": "t", "value_text": "north",
                             "snapshot_id": "s", "match_type": "exact"}])
    monkeypatch.setattr(sem_repo, "list_value_dict_texts",
                        lambda source_id, limit=800: [("v-vec", "圣保罗")])
    monkeypatch.setattr(sem_repo, "get_value_dict_rows",
                        lambda source_ids, value_ids: [
                            {"value_id": "v-vec", "source_id": "src",
                             "column_id": "col:orders.state", "table_id": "t",
                             "value_text": "圣保罗", "snapshot_id": "s"}])
    monkeypatch.setattr(embedding, "emb_available", lambda: True)

    class _Outcome:
        ok = True
        vectors = ((1.0,),)
        texts = ("圣保罗的订单量",)
        dims = 1
        error = ""

    monkeypatch.setattr(embedding, "query_vectors", lambda q: _Outcome())
    monkeypatch.setattr(embedding, "load_or_build",
                        lambda workspace_id, scope_id, docs, warnings: object())
    monkeypatch.setattr(embedding, "rank",
                        lambda index, vectors, limit=5: [("v-vec", 0.72, 0)])

    road = analysis_recall._recall_values("圣保罗的订单量", ["src"], "ws")
    labels = [hit.label for hit in road.hits]
    assert "north" in labels and "圣保罗" in labels  # 双通道并存
    vec_hit = next(h for h in road.hits if h.label == "圣保罗")
    assert dict(vec_hit.channels)["vector"] == 0.72
    assert vec_hit.payload["column_id"] == "col:orders.state"
    assert road.channel_status == "ok"


def test_values_road_vector_unavailable_degrades(monkeypatch):
    """向量通道未部署（emb_available=False）：词法照跑不阻断，不算 stale。"""
    from dataswarm.knowledge.engine.metrics import embedding
    from dataswarm.knowledge.engine.semantic import repository as sem_repo

    monkeypatch.setattr(sem_repo, "recall_value_dict",
                        lambda source_id, query, limit=5: [
                            {"value_id": "v1", "column_id": "col:orders.region",
                             "table_id": "t", "value_text": "north",
                             "snapshot_id": "s", "match_type": "exact"}])
    monkeypatch.setattr(embedding, "emb_available", lambda: False)
    road = analysis_recall._recall_values("north", ["src"], "ws")
    assert [h.label for h in road.hits] == ["north"]
    assert embedding.WARN_UNAVAILABLE in road.warnings
    # 未部署 ≠ 退化——词法面完整工作，status 不降级
    assert road.channel_status == "ok"


def test_values_road_stale_when_index_empty(monkeypatch):
    """向量已配置但索引空（emb_index_empty）→ stale（降级检索面）。"""
    from dataswarm.knowledge.engine.metrics import embedding
    from dataswarm.knowledge.engine.semantic import repository as sem_repo

    monkeypatch.setattr(sem_repo, "recall_value_dict",
                        lambda source_id, query, limit=5: [
                            {"value_id": "v1", "column_id": "col:orders.region",
                             "table_id": "t", "value_text": "north",
                             "snapshot_id": "s", "match_type": "exact"}])
    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    # _value_vector_hits 内部会因 query_vectors 失败/索引 None 落 emb_index_empty

    class _BadOutcome:
        ok = False
        error = "emb_index_empty"
    monkeypatch.setattr(embedding, "query_vectors", lambda q: _BadOutcome())
    road = analysis_recall._recall_values("north", ["src"], "ws")
    assert [h.label for h in road.hits] == ["north"]
    assert road.channel_status == "stale"


def test_metrics_road_stale_when_index_empty(monkeypatch):
    """指标路：词法命中 + EMB 已配置但索引空 → stale（降级检索面）。"""
    from dataswarm.knowledge.engine.metrics import embedding, store

    monkeypatch.setattr(store, "search_defs", lambda ws, q, limit=20: [
        (_FakeMetric("commerce.gmv", "rev-ok"), 0.9, "name")])
    monkeypatch.setattr(store, "get_revision",
                        lambda rid: _FakeRevision("rev-ok", status="published", display_name="GMV"))
    monkeypatch.setattr(embedding, "emb_available", lambda: True)

    class _BadOutcome:
        ok = False
        error = "emb_index_empty"

    monkeypatch.setattr(embedding, "query_vectors", lambda q: _BadOutcome())
    road = analysis_recall._recall_metrics("GMV 多少", "ws")
    assert [h.entity_id for h in road.hits] == ["commerce.gmv"]
    assert road.channel_status == "stale"


def test_terms_road_stale_when_vector_degraded(monkeypatch):
    """术语路：词法命中 + 向量通道降级（resolve degraded=True）→ stale。"""
    from dataswarm.knowledge.engine.glossary import recall as glossary_recall

    monkeypatch.setattr(glossary_recall, "resolve", lambda q, limit=10: {
        "query": q, "degraded": True, "query_vectors": [],
        "matches": [
            {"term": _term("t1", "商品交易总额"), "score": 1.0, "match_type": "alias",
             "scores": {"alias": 1.0, "vector": 0.0, "like": 0.9}},
        ],
        "warnings": ["emb_index_empty"],
    })
    road = analysis_recall._recall_terms("流水")
    assert road.hits and road.hits[0].entity_id == "t1"
    assert road.channel_status == "stale"
