# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""BM25F/IDF 术语评分单测：只验证有公开依据的打分行为。"""
from __future__ import annotations

from dataswarm.knowledge.engine.analysis.recall_scoring import Bm25fTermScorer, IdfSnapshot


def _terms():
    return [
        {"name": "货物状态", "definition": "货物运输状态"},
        {"name": "用户状态", "definition": "用户账号状态"},
        {"name": "订单金额", "definition": "订单金额合计"},
    ]


def test_idf_snapshot_penalizes_common_token():
    snapshot = IdfSnapshot.from_terms(_terms())
    assert snapshot.idf("状态") < snapshot.idf("货物")


def test_bm25f_prefers_full_term_match_over_partial_token_match():
    terms = _terms()
    scorer = Bm25fTermScorer("货物状态是什么", terms=terms)
    assert scorer.score(terms[0]) > scorer.score(terms[1])


def test_bm25f_different_head_noun_gets_lower_score():
    terms = _terms()
    scorer = Bm25fTermScorer("订单金额是多少", terms=terms)
    amount = next(term for term in terms if term["name"] == "订单金额")
    quantity = {"name": "订单数量", "definition": "订单数量合计"}
    assert scorer.score(amount) > scorer.score(quantity)


def test_bm25f_without_query_tokens_is_zero():
    terms = _terms()
    scorer = Bm25fTermScorer("", terms=terms)
    assert scorer.score(terms[0]) == 0.0
