# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""glossary/recall.py 单元测试：三级召回、融合置顶、降级与维度漂移。

向量层 stub（对齐 test_glossary_sync.py 的红线）：本机 Windows 上 faiss 链接的
OpenBLAS 多线程预分配会 hard crash，单测绝不 import 真实 faiss——FakeStore 只
实现读面（scan_vectors 翻页），查询向量注入假 EmbedOutcome；
score_against/calibrate 用真实现，假向量下分数确定（同向量余弦 1.0 → 校准
1.0 → ×0.9 = 0.9；正交 → 0）。
"""
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.glossary import recall, sync
from dataswarm.knowledge.engine.metrics import embedding
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema


class FakeStore:
    """FAISSStore 读面替身：scan_vectors 翻页返回 {id, metadata, vector}。"""

    def __init__(self, entries=None):
        entries = entries or []
        self.index = SimpleNamespace(
            vector_ids=[e["id"] for e in entries],
            metadata={e["id"]: e["metadata"] for e in entries},
        )
        self._vectors = {e["id"]: e["vector"] for e in entries}

    def scan_vectors(self, offset, limit):
        ids = self.index.vector_ids[offset:offset + limit]
        return [{"id": vid, "metadata": self.index.metadata[vid],
                 "vector": self._vectors[vid]} for vid in ids]


def _outcome(vectors, texts):
    """构造假 EmbedOutcome（texts 与 vectors 逐位对应，首向量为整句）。"""
    return embedding.EmbedOutcome(
        vectors=tuple(tuple(v) for v in vectors), texts=tuple(texts),
        model="fake", dims=len(vectors[0]) if vectors else 0)


def _entry(term_id, kind, vector, text=""):
    metadata = {"term_id": term_id, "kind": kind, "fingerprint": "fp"}
    if kind == "synonym":
        metadata["text"] = text
    return {"id": f"{term_id}:{kind}", "metadata": metadata, "vector": list(vector)}


@pytest.fixture()
def term_db(monkeypatch, tmp_path):
    db_path = tmp_path / "glossary.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    ensure_system_schema(f"sqlite://{db_path}")
    glossary_db._ensured_refs.clear()
    sync._reset_for_tests()
    return db_path


def _make_term(name, definition="业务口径说明", synonyms=()):
    return glossary_db.create_term({
        "name": name,
        "definition": definition,
        "synonyms": list(synonyms),
    })


def _patch_store(monkeypatch, store):
    monkeypatch.setattr(sync, "_faiss_store", lambda ws, dims=None: store)


def _patch_query_vectors(monkeypatch, vectors, texts):
    monkeypatch.setattr(recall.embedding, "query_vectors",
                        lambda q, **kw: _outcome(vectors, texts))


def _names(result):
    return [m["term"]["name"] for m in result["matches"]]


def _by_name(result, name):
    return next(m for m in result["matches"] if m["term"]["name"] == name)


def test_complete_business_acronym_in_definition_survives_analysis_floor(term_db, monkeypatch):
    _make_term("交易规模", "按有效交易计算的 GMV，不包括已取消交易。")
    _make_term("另一指标", "NMV 是另一项指标。")
    _patch_store(monkeypatch, FakeStore([]))
    from dataswarm.knowledge.engine.analysis.recall import _recall_terms

    road = _recall_terms("解释本季度 GMV 的变化")
    assert [hit.label for hit in road.hits] == ["交易规模"]
    assert road.hits[0].payload["definition"].startswith("按有效交易")


def test_generic_definition_words_keep_low_recall_weight():
    hit = recall._like_hits([{"term_id": "t", "name": "其他指标", "definition": "订单支付情况",
                             "synonyms_list": []}], "订单支付")
    assert hit["t"]["score"] == .25


# ==========================================================================
# 层① 精确别名
# ==========================================================================

def test_alias_hit_scores_one_and_pinned(term_db, monkeypatch):
    alias_term = _make_term("商品交易总额", "特定周期内平台所有生成订单的总金额", synonyms=["GMV"])
    other = _make_term("退货率", "退货订单占比")
    # other 只有向量命中（0.9），alias 命中必须严格置顶
    _patch_store(monkeypatch, FakeStore([
        _entry(other["term_id"], "canonical", [1.0, 0.0, 0.0])]))
    _patch_query_vectors(monkeypatch, [[1.0, 0.0, 0.0]], ["整句"])

    result = recall.resolve("计算GMV总额")

    assert _names(result) == ["商品交易总额", "退货率"]
    top = result["matches"][0]
    assert top["term"]["term_id"] == alias_term["term_id"]
    assert top["score"] == 1.0
    assert top["match_type"] == "alias"
    assert top["matched_text"] == "GMV"


def test_alias_fullwidth_nfkc_normalized(term_db, monkeypatch):
    _make_term("商品交易总额", "定义", synonyms=["GMV"])
    _patch_store(monkeypatch, FakeStore([]))  # 向量层空索引提前返回，不碰 embedding

    result = recall.resolve("计算ＧＭＶ总额")  # 全角别名，NFKC 归一后命中

    assert result["matches"][0]["match_type"] == "alias"


def test_alias_min_length_guard(term_db, monkeypatch):
    _make_term("客单价", "口径", synonyms=["销"])  # 单字别名
    _patch_store(monkeypatch, FakeStore([]))

    result = recall.resolve("月度销售额趋势")  # 「销」⊂「销售额」但长度不足

    assert _names(result) == []


# ==========================================================================
# 层② 向量
# ==========================================================================

def test_vector_hit_via_memory_cosine(term_db, monkeypatch):
    term = _make_term("商品交易总额", "特定周期内平台所有生成订单的总金额", synonyms=["GMV"])
    _patch_store(monkeypatch, FakeStore([_entry(term["term_id"], "canonical", [1.0, 0.0, 0.0])]))
    _patch_query_vectors(monkeypatch, [[1.0, 0.0, 0.0]], ["整句"])

    result = recall.resolve("各地区的成交规模如何")

    match = _by_name(result, "商品交易总额")
    assert match["match_type"] == "vector"
    assert match["score"] == pytest.approx(0.9)
    assert match["matched_text"] == "商品交易总额：特定周期内平台所有生成订单的总金额"
    assert match["emb_via"] == "整句"
    assert result["degraded"] is False


def test_vector_synonym_doc_and_multivector_attribution(term_db, monkeypatch):
    term = _make_term("商品交易总额", "定义", synonyms=["GMV"])
    _patch_store(monkeypatch, FakeStore([
        _entry(term["term_id"], "synonym", [0.0, 1.0, 0.0], text="GMV")]))
    # 首向量整句正交（0 分），短语向量胜出 → emb_via 归因到短语原文
    _patch_query_vectors(monkeypatch,
                         [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], ["整句", "GMV"])

    result = recall.resolve("平台成交表现")  # query 不含别名，纯向量通道发声

    match = _by_name(result, "商品交易总额")
    assert match["match_type"] == "vector"
    assert match["emb_via"] == "GMV"
    assert match["matched_text"] == "GMV（商品交易总额）"


def test_vector_best_across_n_plus_one_entries(term_db, monkeypatch):
    term = _make_term("商品交易总额", "定义", synonyms=["GMV"])
    # canonical 与查询向量余弦 0.8（校准 0.857），synonym 条余弦 1.0 → 取 max 后 synonym 胜出
    _patch_store(monkeypatch, FakeStore([
        _entry(term["term_id"], "canonical", [0.6, 0.8, 0.0]),
        _entry(term["term_id"], "synonym", [0.0, 1.0, 0.0], text="GMV")]))
    _patch_query_vectors(monkeypatch, [[0.0, 1.0, 0.0]], ["整句"])

    result = recall.resolve("成交表现")

    match = _by_name(result, "商品交易总额")
    assert match["score"] == pytest.approx(0.9)
    assert match["matched_text"] == "GMV（商品交易总额）"


def test_zero_vector_hits_is_not_degraded(term_db, monkeypatch):
    term = _make_term("商品交易总额", "定义")
    _patch_store(monkeypatch, FakeStore([_entry(term["term_id"], "canonical", [0.0, 1.0, 0.0])]))
    _patch_query_vectors(monkeypatch, [[1.0, 0.0, 0.0]], ["整句"])  # 正交 → 零命中

    result = recall.resolve("完全不相关的问题")

    assert result["degraded"] is False
    assert result["warnings"] == []
    assert result["query_vectors"] == ["整句"]
    assert _names(result) == []  # 零命中是合法召回结果，不是降级


def test_dims_mismatch_warning(term_db, monkeypatch):
    term = _make_term("商品交易总额", "定义")
    _patch_store(monkeypatch, FakeStore([_entry(term["term_id"], "canonical", [1.0] * 8)]))
    _patch_query_vectors(monkeypatch, [[1.0] * 4], ["整句"])  # 查询 4 维 vs 存储 8 维

    result = recall.resolve("成交规模")

    assert result["degraded"] is True
    assert recall.WARN_DIMS_MISMATCH in result["warnings"]
    assert result["query_vectors"] == ["整句"]
    assert _names(result) == []


# ==========================================================================
# 层③ LIKE 分词分档
# ==========================================================================

def test_like_channel_tiers(term_db, monkeypatch):
    _make_term("订单总额", "口径")
    _make_term("履约口径", "按订单配送完成情况统计的口径")
    _patch_store(monkeypatch, FakeStore([]))

    result = recall.resolve("看看订单 总额")  # 空格分词：订单 → name 0.9 / definition 0.25

    name_hit = _by_name(result, "订单总额")
    assert name_hit["scores"]["like"] == pytest.approx(0.9)
    assert name_hit["match_type"] == "like"
    assert name_hit["matched_text"] == "name"
    def_hit = _by_name(result, "履约口径")
    assert def_hit["scores"]["like"] == pytest.approx(0.25)
    assert def_hit["matched_text"] == "definition"


def test_tokenize_ascii_segment_kept_whole():
    # 中英混合段：GMV 整词保留，不再被 2-gram 碾碎成 GM/MV（含 '的G' 噪音 token 一并消除）
    assert recall.tokenize("最近两年的GMV") == ["最近", "近两", "两年", "年的", "GMV"]
    # 纯中文 / 纯英文行为不变
    assert recall.tokenize("客单价") == ["客单", "单价"]
    assert recall.tokenize("GMV") == ["GMV"]


def test_like_mixed_query_no_fragment_false_hit(term_db, monkeypatch):
    # 回归（实测复现）：query「最近两年的GMV」曾因碎片 MV ⊂ NMV 误命中 synonyms 档 0.7
    _make_term("净交易总额", "成功支付订单的总金额", synonyms=["NMV"])
    _make_term("商品交易总额", "平台所有生成订单的总金额", synonyms=["GMV"])
    _patch_store(monkeypatch, FakeStore([]))

    result = recall.resolve("最近两年的GMV")

    assert "净交易总额" not in _names(result)  # 碎片误召回消除
    top = result["matches"][0]
    assert top["term"]["name"] == "商品交易总额"  # alias 整词命中置顶
    assert top["score"] == 1.0
    assert top["match_type"] == "alias"
    assert top["scores"]["like"] == pytest.approx(0.7)  # GMV 整词命中 synonyms 档


# ==========================================================================
# 融合
# ==========================================================================

def test_fusion_dedup_max_and_rank(term_db, monkeypatch):
    # 「月度营收」双通道命中（vector 0.9 + like 0.9，去重单条取 max）；
    # 「订单总额」仅 like 0.9 —— 同分时 vector 通道排在 like 前
    dual = _make_term("月度营收", "全渠道收入合计")
    _make_term("订单总额", "口径")
    _patch_store(monkeypatch, FakeStore([_entry(dual["term_id"], "canonical", [1.0, 0.0])]))
    _patch_query_vectors(monkeypatch, [[1.0, 0.0]], ["整句"])

    result = recall.resolve("统计营收与订单的总额")

    assert _names(result) == ["月度营收", "订单总额"]
    top = result["matches"][0]
    assert top["score"] == pytest.approx(0.9)
    assert top["match_type"] == "vector"  # 同分（0.9 vs 0.9）按通道优先级胜出
    assert top["scores"]["like"] == pytest.approx(0.9)  # 两通道分都透出
    second = result["matches"][1]
    assert second["score"] == pytest.approx(0.9)
    assert second["match_type"] == "like"
    assert second["scores"]["vector"] == 0.0


# ==========================================================================
# 降级与过滤
# ==========================================================================

def test_degraded_when_embedding_unavailable(term_db, monkeypatch):
    _make_term("商品交易总额", "定义", synonyms=["GMV"])
    term = glossary_db.list_terms()[0]
    _patch_store(monkeypatch, FakeStore([_entry(term["term_id"], "canonical", [1.0])]))
    # 不 patch query_vectors：conftest 默认 DATASWARM_METRICS_EMB_ENABLED=false

    result = recall.resolve("计算GMV总额")

    assert result["degraded"] is True
    assert embedding.WARN_UNAVAILABLE in result["warnings"]
    assert result["query_vectors"] == []
    match = _by_name(result, "商品交易总额")  # 别名/词法照常返回
    assert match["match_type"] == "alias"


def test_index_empty_warning(term_db, monkeypatch):
    _patch_store(monkeypatch, FakeStore([]))

    result = recall.resolve("任何问题")

    assert result["degraded"] is True
    assert recall.WARN_INDEX_EMPTY in result["warnings"]


def test_store_missing_treated_as_empty(term_db, monkeypatch):
    _patch_store(monkeypatch, None)

    result = recall.resolve("任何问题")

    assert result["degraded"] is True
    assert recall.WARN_INDEX_EMPTY in result["warnings"]


def test_deprecated_and_orphan_vectors_excluded(term_db, monkeypatch):
    deprecated = _make_term("滞销品", "口径", synonyms=["滞销"])
    glossary_db.delete_term(deprecated["term_id"])  # 软删：别名出现在 query 也不可见
    active = _make_term("热销榜", "口径")
    _patch_store(monkeypatch, FakeStore([
        _entry(deprecated["term_id"], "canonical", [1.0, 0.0]),   # deprecated 残留条
        _entry("ghost_term", "canonical", [1.0, 0.0]),            # 孤儿条目（不崩溃）
        _entry(active["term_id"], "canonical", [0.0, 1.0]),       # active 但与查询正交
    ]))
    _patch_query_vectors(monkeypatch, [[1.0, 0.0]], ["整句"])

    result = recall.resolve("滞销的定义是什么")

    assert _names(result) == []  # 别名/词法层只见 active；向量层 deprecated/孤儿条被跳过
    assert result["degraded"] is False  # 向量通道正常跑完（全被过滤是合法零召回）


def test_limit_clamp_and_truncation(term_db, monkeypatch):
    _make_term("甲术语", "定义")
    _make_term("乙术语", "定义")
    _make_term("丙术语", "定义")
    _patch_store(monkeypatch, FakeStore([]))

    assert len(recall.resolve("甲术语 乙术语 丙术语", limit=2)["matches"]) == 2
    assert len(recall.resolve("甲术语 乙术语 丙术语", limit=0)["matches"]) == 1  # clamp 下限


def test_empty_query_raises(term_db):
    with pytest.raises(ValueError):
        recall.resolve("")
    with pytest.raises(ValueError):
        recall.resolve("   ")
