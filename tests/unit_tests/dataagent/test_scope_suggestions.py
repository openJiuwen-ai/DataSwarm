# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""scope_suggestions —— 规则/映射候选的确定性绑定建议。"""
from __future__ import annotations

from dataswarm.knowledge.engine.knowledge.scope_suggestions import suggest_scope


def test_substring_hit_on_metric_name():
    result = suggest_scope("客服工作量统计去重规则", "统计客服工作量时按会话 ID 去重，净销售额报表同样适用。",
                           metric_names=[("net_sales", "净销售额"), ("gmv", "GMV")], term_names=[])
    assert result[0] == {"kind": "metric", "key": "net_sales", "name": "净销售额", "score": 0.9}


def test_term_synonym_participates_in_matching():
    result = suggest_scope("流水口径", "流水包含已支付订单",
                           metric_names=[], term_names=[("term_1", ["流水", "交易额"])])
    assert result[0]["kind"] == "term" and result[0]["key"] == "term_1" and result[0]["score"] == 0.9


def test_no_overlap_returns_empty():
    assert suggest_scope("完全无关的规则", "没有任何重叠内容",
                         metric_names=[("net_sales", "净销售额")], term_names=[]) == []


def test_single_char_names_are_ignored():
    assert suggest_scope("规则 A", "内容含 A", metric_names=[("x", "A")], term_names=[]) == []


def test_results_capped_and_sorted():
    result = suggest_scope("订单 净销售额 GMV 复购率 客单价规则", "内容",
                           metric_names=[("net_sales", "净销售额"), ("gmv", "GMV"),
                                         ("repurchase", "复购率"), ("aov", "客单价"), ("other", "其他指标名")],
                           term_names=[])
    assert len(result) == 3
    assert [item["score"] for item in result] == sorted((item["score"] for item in result), reverse=True)
