# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""歧义术语召回回归：问题 → 真实 resolve → 选项/轴 / 对照组不误澄清。

这是确定性回归层，不联网、不调真实 embedding：
- 用 ``glossary.recall.resolve`` 的真实词法/别名通道召回术语；
- 用 ``analysis.recall._recall_terms`` → ``mark_ambiguity`` →
  ``_collect_ambiguities`` 走产品真实装配；
- 语义档（amb-004 的同义异名）只断言术语能召回，澄清判定由
  DataSwarmEvaluation 的真实 embedding 评测覆盖。

设计来源：``ambiguous_questions.yaml`` / ``control_questions.yaml``。
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from dataswarm.knowledge.engine.analysis import recall as analysis_recall
from dataswarm.knowledge.engine.analysis.model import RoadResult
from dataswarm.knowledge.engine.analysis.rerank import mark_ambiguity
from dataswarm.knowledge.engine.analysis.service import _collect_ambiguities
from dataswarm.knowledge.engine.analysis.shortcut import term_view
from dataswarm.knowledge.engine.glossary import recall as glossary_recall
from dataswarm.knowledge.engine.glossary import sync as glossary_sync
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    load_ambiguous_questions,
    load_control_questions,
    prepare_metadata_db,
    seed_terms,
)


def _scope(source: str, table: str, column: str) -> dict[str, list[str]]:
    return {
        "source_ids": [source],
        "table_ids": [f"{source}.{table}"],
        "column_ids": [f"{source}.{table}.{column}"],
    }


#: 每个问题只种该问题需要的术语，避免对照组被无关候选污染。
TERMS_BY_QUESTION: dict[str, list[dict[str, Any]]] = {
    "amb-001": [
        {"term_id": "term_amb001_orders", "name": "订单状态", "definition": "订单支付状态",
         "scope": _scope("db_a", "orders", "status")},
        {"term_id": "term_amb001_approvals", "name": "审批状态", "definition": "审批单处理状态",
         "scope": _scope("db_a", "approvals", "status")},
    ],
    "amb-002": [
        {"term_id": "term_amb002_amount", "name": "商品交易总额", "definition": "商品成交金额合计",
         "scope": _scope("db_a", "orders", "amount")},
        {"term_id": "term_amb002_net", "name": "净交易总额", "definition": "剔除退款后的交易额",
         "scope": _scope("db_a", "orders", "net_amount")},
    ],
    "amb-003": [
        {"term_id": "term_amb003_base", "name": "订单金额", "definition": "订单交易金额",
         "scope": _scope("db_a", "orders", "amount")},
        {"term_id": "term_amb003_clone", "name": "订单金额（克隆）", "definition": "克隆订单表金额",
         "scope": _scope("db_clone", "order_hdr", "amount")},
    ],
    "amb-004": [
        {"term_id": "term_amb004_customer", "name": "客户编号", "definition": "客户在 CRM 的唯一编号",
         "scope": _scope("db_a", "crm", "customer_no")},
        {"term_id": "term_amb004_user", "name": "用户ID", "definition": "用户编号标识",
         "scope": _scope("db_a", "orders", "user_id")},
    ],
    "amb-005": [
        {"term_id": "term_amb005_sales", "name": "销售额", "definition": "成交金额合计",
         "scope": _scope("db_a", "sales", "amount")},
        {"term_id": "term_amb005_region", "name": "区域销售额", "definition": "按区域统计的销售额",
         "scope": _scope("db_a", "sales", "region_amount")},
    ],
    "amb-006": [
        {"term_id": "term_amb006_orders", "name": "订单状态", "definition": "订单支付状态",
         "scope": _scope("db_a", "orders", "status")},
        {"term_id": "term_amb006_approvals", "name": "审批状态", "definition": "审批单处理状态",
         "scope": _scope("db_a", "approvals", "status")},
        {"term_id": "term_amb006_clone", "name": "订单状态（克隆）", "definition": "克隆订单表状态",
         "scope": _scope("db_clone", "order_hdr", "status")},
    ],
    "ctl-001": [
        {"term_id": "term_ctl001_orders", "name": "订单状态", "definition": "订单支付状态",
         "scope": _scope("db_a", "orders", "status")},
    ],
    "ctl-002": [
        {"term_id": "term_ctl002_gmv", "name": "商品交易总额", "definition": "平台成交金额合计",
         "synonyms": ["GMV"], "scope": _scope("db_a", "orders", "amount")},
        {"term_id": "term_ctl002_refund", "name": "退款金额", "definition": "已退款金额合计",
         "scope": _scope("db_a", "refunds", "amount")},
    ],
    "ctl-003": [
        {"term_id": "term_ctl003_sales", "name": "销售额", "definition": "成交金额合计",
         "scope": _scope("db_a", "sales", "amount")},
    ],
    "ctl-004": [
        {"term_id": "term_ctl004_sales", "name": "销售额", "definition": "成交金额合计",
         "scope": _scope("db_a", "sales", "amount")},
    ],
    "ctl-005": [
        {"term_id": "term_ctl005_orders", "name": "订单状态", "definition": "订单支付状态",
         "scope": _scope("db_a", "orders", "status")},
    ],
    "ctl-006": [
        {"term_id": "term_ctl006_amount", "name": "订单金额", "definition": "订单交易金额",
         "scope": _scope("db_a", "orders", "amount")},
    ],
}

#: 每条用例额外种可召回但低分的干扰项（synonym 命中 like 0.7，
#: 低于预期术语的 name/alias 0.9/1.0），把线上最终 top5 真正填满。
NOISE_TOKENS: dict[str, list[str]] = {
    "amb-001": ["订单", "什么", "状态"],
    "amb-002": ["交易", "多少", "总额"],
    "amb-003": ["订单", "表的", "多少"],
    "amb-004": ["用户", "什么", "编号"],
    "amb-005": ["销售", "多少", "售额"],
    "amb-006": ["状态", "什么"],
    "ctl-001": ["订单", "什么", "状态", "db_a"],
    "ctl-002": ["分别", "多少", "金额"],
    "ctl-003": ["门店", "统计", "销售", "按门"],
    "ctl-004": ["华东", "多少", "东销", "售额"],
    "ctl-005": ["订单", "按天", "统计", "状态"],
    "ctl-006": ["db_a.orders", "多少", "合计", "金额"],
}

EXPECTED_IDS: dict[str, set[str]] = {
    "amb-001": {"term_amb001_orders", "term_amb001_approvals"},
    "amb-002": {"term_amb002_amount", "term_amb002_net"},
    "amb-003": {"term_amb003_base", "term_amb003_clone"},
    "amb-004": {"term_amb004_customer", "term_amb004_user"},
    "amb-005": {"term_amb005_sales", "term_amb005_region"},
    "amb-006": {"term_amb006_orders", "term_amb006_approvals", "term_amb006_clone"},
}

CONTROL_EXPECTED_IDS: dict[str, set[str]] = {
    "ctl-001": {"term_ctl001_orders"},
    "ctl-002": {"term_ctl002_gmv", "term_ctl002_refund"},
    "ctl-003": {"term_ctl003_sales"},
    "ctl-004": {"term_ctl004_sales"},
    "ctl-005": {"term_ctl005_orders"},
    "ctl-006": {"term_ctl006_amount"},
}

EXPECTED_AXIS = {
    "amb-001": "mapping",
    "amb-002": "reasoning",
    "amb-003": "mapping",
    # amb-004 的澄清依赖语义档，确定性层只验证召回
    "amb-005": "reasoning",
    "amb-006": "mapping",
}

#: amb-001/005 的 fixture 问句包含一个完整术语名，会走 alias 1.0；
#: 另一个术语只有共享片段（like 0.9），按产品规则不构成同分歧义。
#: 澄清判定用“只提共享片段”的问法，召回仍用 fixture 原问句。
CLARIFY_QUERY = {
    "amb-001": "状态是什么",
    "amb-005": "销售情况",
}

QUESTIONS = {q["id"]: q for q in load_ambiguous_questions()}
CONTROLS = {q["id"]: q for q in load_control_questions()}


@pytest.fixture()
def metadata_env(monkeypatch, tmp_path):
    """tmp 元库 + glossary 缓存复位；向量读面固定为空（不依赖真实 embedding）。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    monkeypatch.setattr(glossary_sync, "_faiss_store", lambda *args, **kwargs: None)
    return tmp_path


def _seed(question_id: str) -> None:
    terms = [dict(term) for term in TERMS_BY_QUESTION[question_id]]
    for index, token in enumerate(NOISE_TOKENS.get(question_id, []), start=1):
        terms.append({
            "term_id": f"term_{question_id}_noise{index}",
            "name": f"{question_id} 辅助项 {index}",
            "definition": "用于填充最终 top5 的低分干扰项",
            "synonyms": [f"{token}辅助{index}"],
            "scope": _scope("noise_db", f"noise_{index}", "value"),
        })
    seed_terms(terms)


def _clarify(question: str) -> list[dict[str, Any]]:
    """走产品真实装配：术语召回 → mark_ambiguity → _collect_ambiguities。"""
    road = analysis_recall._recall_terms(question)  # noqa: SLF001 —— 测试真实装配
    ranked = mark_ambiguity(list(road.hits))
    packs = SimpleNamespace(glossary=[term_view(hit) for hit in ranked])
    recall_results = {
        "terms": RoadResult("term", tuple(ranked), "ok"),
        "values": RoadResult("value", (), "no_hit"),
    }
    return _collect_ambiguities(recall_results, packs)


@pytest.mark.parametrize("question_id", sorted(EXPECTED_IDS))
def test_ambiguous_question_recalls_expected_terms(metadata_env, question_id):
    """每条歧义问题的预期术语都必须进入线上最终 top5，而不是只看候选池 top20。"""
    _seed(question_id)
    question = str(QUESTIONS[question_id]["question"])

    # 第一层：glossary.resolve 的候选池 top20（线上实际取 20）
    pool = glossary_recall.resolve(question, limit=20)
    pool_ids = {match["term"]["term_id"] for match in pool["matches"]}
    missing_pool = EXPECTED_IDS[question_id] - pool_ids
    assert not missing_pool, f"{question_id} 候选池漏召: {missing_pool}; 实际={pool_ids}"

    # 第二层：analysis.recall._recall_terms 的 RRF 最终 top5（线上真正消费的集合）
    road = analysis_recall._recall_terms(question)  # noqa: SLF001 —— 对齐线上最终 top5
    top_ids = {hit.entity_id for hit in road.hits}
    assert len(road.hits) == 5, f"{question_id} 最终 top5 未被填满: {len(road.hits)}"
    missing_top = EXPECTED_IDS[question_id] - top_ids
    assert not missing_top, (
        f"{question_id} 最终 top5 漏召: {missing_top}; "
        f"候选池={pool_ids}; 最终={top_ids}"
    )


@pytest.mark.parametrize(
    "question_id",
    [qid for qid in sorted(EXPECTED_AXIS) if qid != "amb-004"],
)
def test_ambiguous_question_clarifies_with_expected_options(metadata_env, question_id):
    """可确定性判定的歧义问题：一条 term_caliber + 预期选项 + 正确两轴。"""
    _seed(question_id)
    question = CLARIFY_QUERY.get(question_id, str(QUESTIONS[question_id]["question"]))

    ambiguities = _clarify(question)
    calibers = [item for item in ambiguities if item.get("kind") == "term_caliber"]
    assert len(calibers) == 1, f"{question_id} 应收敛为一条 term_caliber: {ambiguities}"

    caliber = calibers[0]
    assert caliber.get("ambiguous_kind") == EXPECTED_AXIS[question_id], caliber
    options = caliber.get("options") or []
    option_ids = {str(option.get("term_id")) for option in options}
    assert option_ids == EXPECTED_IDS[question_id], f"{question_id} 选项不匹配: {options}"
    assert all(option.get("qualified_name") for option in options), f"{question_id} 缺限定名: {options}"


@pytest.mark.parametrize("control_id", sorted(CONTROLS))
def test_control_question_does_not_clarify(metadata_env, control_id):
    """对照组能正常召回，但不得触发术语歧义澄清。"""
    _seed(control_id)
    question = str(CONTROLS[control_id]["question"])

    result = glossary_recall.resolve(question, limit=20)
    assert result["matches"], f"{control_id} 应至少召回一个术语，才能证明不是空结果误判"

    road = analysis_recall._recall_terms(question)  # noqa: SLF001 —— 对齐线上最终 top5
    assert len(road.hits) == 5, f"{control_id} 最终 top5 未被填满: {len(road.hits)}"
    top_ids = {hit.entity_id for hit in road.hits}
    missing = CONTROL_EXPECTED_IDS[control_id] - top_ids
    assert not missing, f"{control_id} 最终 top5 漏召预期术语: {missing}; 实际={top_ids}"

    ambiguities = _clarify(question)
    calibers = [item for item in ambiguities if item.get("kind") == "term_caliber"]
    assert calibers == [], f"{control_id} 不应澄清: {calibers}"
