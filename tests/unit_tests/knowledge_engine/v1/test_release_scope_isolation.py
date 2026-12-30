# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""G7 存储适配第二批：Release 固定版本下的图/向量读取隔离与降级。

锁定设计 04 §1 的隔离纪律：
- 固定版本不读取 Working Copy 语义向量索引；索引未就绪按功能降级并给 warning；
- 固定版本的向量缓存作用域包含 release_id，不同版本互不混用缓存；
- 固定版本不读取跟随 Working Copy 的外部图投影，跨层边仅走元数据库推导；
- 图适配器发布标记 workspace_id/release_id，读侧按显式作用域过滤。
"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.analysis import graph_expand
from dataswarm.knowledge.engine.analysis import recall as analysis_recall
from dataswarm.knowledge.engine.knowledge import retrieval as knowledge_retrieval
from dataswarm.knowledge.engine.metrics import embedding
from dataswarm.knowledge.engine.release import context as release_context


def _outcome() -> embedding.EmbedOutcome:
    return embedding.EmbedOutcome(
        vectors=((1.0, 0.0), (0.0, 1.0)), texts=("问题", "短语"), model="fake", dims=2)


def _capture_scope(captured: list[str]):
    def load(**kwargs):
        captured.append(kwargs["scope_id"])
    return load


def test_metric_vector_cache_scope_is_release_specific(monkeypatch) -> None:
    captured: list[str] = []
    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    monkeypatch.setattr(embedding, "query_vectors", lambda question, **kw: _outcome())
    monkeypatch.setattr(embedding, "metric_docs", lambda workspace_id: [("m1", "指标文本")])
    monkeypatch.setattr(embedding, "load_or_build", _capture_scope(captured))
    monkeypatch.setattr(release_context, "current_id", lambda: "rel-abc")

    analysis_recall._metric_vector_hits("问题", "ws", [])
    monkeypatch.setattr(release_context, "current_id", lambda: "")
    analysis_recall._metric_vector_hits("问题", "ws", [])

    assert captured == ["metric-rel-abc", "metric-head"]


def test_knowledge_vector_cache_scope_is_release_specific(monkeypatch) -> None:
    captured: list[str] = []
    asset = {
        "asset_id": "k1", "asset_type": "rule", "title": "库存规则", "content": "库存口径",
        "scope": {}, "source": {}, "revision": "1", "payload": {},
    }
    monkeypatch.setattr(knowledge_retrieval, "visible_assets", lambda **kwargs: [asset])
    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    monkeypatch.setattr(embedding, "query_vectors", lambda question, **kw: _outcome())
    monkeypatch.setattr(embedding, "load_or_build", _capture_scope(captured))
    monkeypatch.setattr(release_context, "is_pinned", lambda: True)
    monkeypatch.setattr(release_context, "current_id", lambda: "rel-abc")

    knowledge_retrieval.retrieve("问题", "ws")
    monkeypatch.setattr(release_context, "is_pinned", lambda: False)
    knowledge_retrieval.retrieve("问题", "ws")

    assert captured == ["business-knowledge-rule-rel-abc", "business-knowledge-rule"]


def test_pinned_graph_expansion_skips_working_copy_graph(monkeypatch) -> None:
    monkeypatch.setattr(release_context, "current", lambda: ("ws", "rel-1"))
    monkeypatch.setattr(release_context, "is_pinned", lambda: True)
    monkeypatch.setattr(
        graph_expand, "from_environment",
        lambda: pytest.fail("pinned expansion must not read the working-copy graph"),
    )
    called: list[tuple] = []

    def metadata_fallback(workspace_id, term_ids, metric_keys, column_ids):
        called.append((workspace_id, tuple(term_ids), tuple(metric_keys), tuple(column_ids)))
        return {"column_to_metrics": [], "term_to_metrics": [], "metric_to_terms": [], "metric_to_columns": []}

    monkeypatch.setattr(graph_expand, "_cross_edges_from_metadata", metadata_fallback)
    expansion = graph_expand.Expansion()
    graph_expand._cross_edges("ws", ["term_1"], ["m1"], ["col:1"], expansion)

    assert expansion.graph_status == "not_required"
    assert expansion.graph_path == "metadata_fallback"
    assert expansion.warnings == []
    assert called == [("ws", ("term_1",), ("m1",), ("col:1",))]
