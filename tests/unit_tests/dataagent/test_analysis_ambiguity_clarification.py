# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""歧义澄清端到端用例（M1 先红）：P1-E1 / P1-E2 / P1-E3 / P2-E1。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §2.2（用例清单）、
§3.4（M4：clarify 选项 + 两轴分类）、§3.2（M2：term_view 投影与检索 scope）。

期望行为按文档提前写死，现状应红（P1-E2 为现状回归，预期为绿）：

- **P1-E1**（mapping 轴）：``ambiguous_questions.yaml`` amb-001 的两个合法解释
  （``orders.status`` / ``approvals.status``）进入 ``packs.glossary`` 后，
  ``_collect_ambiguities`` 应产出**一条** ``kind='term_caliber'`` 的歧义，
  带 ``ambiguous_kind='mapping'`` 与 ``options``（每项含 ``term_id`` /
  ``qualified_name`` / ``name`` / ``source``），而不是每个术语各报一条空条目。
- **P1-E3**（reasoning 轴）：amb-002 的商品交易总额 / 净交易总额是同一业务
  对象的不同口径，``ambiguous_kind`` 应为 ``reasoning``，选项限定名指向同表
  不同列（``orders.amount`` / ``orders.net_amount``）。
- **P1-E2**（误澄清防护）：``control_questions.yaml`` ctl-002 是多诉求问题
  （GMV 和退款金额），不是歧义——``rerank.mark_ambiguity`` 的「同片段」条件
  保证不标 ambiguous，``_collect_ambiguities`` 应为空（现状行为保持）。
- **P2-E1**（域内消歧）：amb-003 是 AmbiQT 克隆表构造（``db_a.orders`` 与
  ``db_clone.order_hdr`` 同名列）；``glossary.recall.resolve(scope=...)``
  在 db_a 域内应只返回 db_a 术语，不出现 db_clone 同名术语。

装配说明（单元级，遵循本仓 ``test_analysis_ambiguity.py`` 的构造惯例）：

- P1-E1/E3：从 fixture 的问句条目直接构造 ``RecallHit``（词法 like 档 0.9、
  共享 ``matched_token`` → ``mark_ambiguity`` 按真实判定标 ambiguous），经
  ``shortcut.term_view`` 生成 ``packs.glossary``；并按该条目
  ``expected_options`` 预置 ``qualified_name`` / ``source``——这两个字段是
  M2 的 term_view 投影契约（§3.2；投影本身由 P2-U3 单测），本文件只验证
  M4 的 ``_collect_ambiguities`` payload，故按契约装配、不重复测投影。
- P1-E2：用 ctl-002 的两个不同提及（GMV / 退款金额）构造别名档命中。
- P2-E1：patch ``glossary.db.list_terms`` 返回 amb-003 的两条同名词条（带
  M2 的 ``scope_json`` 域信息）→ 直接验证 ``resolve(scope=...)`` 的过滤行为，
  不依赖尚未落库的元库 schema。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from dataswarm.knowledge.engine.analysis.model import RecallHit, RoadResult
from dataswarm.knowledge.engine.analysis.rerank import mark_ambiguity
from dataswarm.knowledge.engine.analysis.service import _collect_ambiguities
from dataswarm.knowledge.engine.analysis.shortcut import term_view
from dataswarm.knowledge.engine.glossary import recall as glossary_recall
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    load_ambiguous_questions,
    load_control_questions,
)


def _ambiguous_question(question_id: str) -> dict[str, Any]:
    """按 id 取歧义问题集条目（fixture 缺失即报断言失败，不静默跳过）。"""
    for question in load_ambiguous_questions():
        if question.get("id") == question_id:
            return question
    raise AssertionError(f"ambiguous_questions.yaml 缺少 {question_id}")


def _control_question(question_id: str) -> dict[str, Any]:
    """按 id 取对照组条目。"""
    for question in load_control_questions():
        if question.get("id") == question_id:
            return question
    raise AssertionError(f"control_questions.yaml 缺少 {question_id}")


def _option_term_id(option: dict[str, Any]) -> str:
    """expected_options 条目 → 确定性 term_id（限定名派生，便于断言归属）。"""
    return "term_" + str(option["qualified_name"]).replace(".", "_")


def _ambiguous_context(
    question_id: str, matched_token: str
) -> tuple[dict[str, Any], dict[str, RoadResult], SimpleNamespace]:
    """构造歧义问句的 recall_results + packs（装配来源见模块 docstring）。

    Args:
        question_id: ``ambiguous_questions.yaml`` 条目 ID。
        matched_token: 两个术语共享的问句片段（真歧义的必要证据）。

    Returns:
        (问句条目, recall_results, packs)；packs.glossary 已按 M2 term_view
        契约带上 ``qualified_name`` / ``source``。
    """
    question = _ambiguous_question(question_id)
    options = list(question["expected_options"])
    option_by_term_id = {_option_term_id(option): option for option in options}
    hits = [
        RecallHit(
            kind="term",
            entity_id=_option_term_id(option),
            label=str(option["name"]),
            channels=[("lexical", 0.9)],
            matched_on=["like"],
            payload={
                "term_id": _option_term_id(option),
                "name": str(option["name"]),
                "definition": f"{option['name']}口径",
                "synonyms": [],
                "matched_token": matched_token,
            },
        )
        for option in options
    ]
    ranked = mark_ambiguity(hits)
    entries: list[dict[str, Any]] = []
    for hit in ranked:
        option = option_by_term_id[str(hit.payload["term_id"])]
        entry = term_view(hit)
        # M2 §3.2 term_view 投影字段（P2-U3 单测投影本身，这里按契约预置）
        entry["qualified_name"] = option["qualified_name"]
        entry["source"] = option["source"]
        entries.append(entry)
    recall_results = {
        "terms": RoadResult("term", tuple(ranked), "ok"),
        "values": RoadResult("value", (), "no_hit"),
    }
    return question, recall_results, SimpleNamespace(glossary=entries)


def _caliber_entry(ambiguities: list[dict[str, Any]]) -> dict[str, Any]:
    """取出唯一一条 term_caliber 歧义（M4 应把同分术语合并为一条澄清）。"""
    caliber = [item for item in ambiguities if item.get("kind") == "term_caliber"]
    assert len(caliber) == 1, f"应合并为一条 term_caliber 歧义，实际 {len(caliber)} 条: {ambiguities}"
    return caliber[0]


def test_p1_e1_mapping_axis_carries_qualified_options():
    """P1-E1：mapping 轴澄清带限定名选项（选表/列），不静默任选。"""
    question, recall_results, packs = _ambiguous_context("amb-001", "状态")
    ambiguities = _collect_ambiguities(recall_results, packs)

    entry = _caliber_entry(ambiguities)
    assert entry.get("ambiguous_kind") == "mapping", f"amb-001 应归 mapping 轴: {entry}"

    options = entry.get("options")
    assert isinstance(options, list), f"term_caliber 应带 options 列表: {entry}"
    expected = list(question["expected_options"])
    assert len(options) == len(expected), f"选项数应为 {len(expected)}: {options}"
    assert all(isinstance(option, dict) for option in options), f"选项应为对象: {options}"

    expected_sources = {option["qualified_name"]: option["source"] for option in expected}
    assert {option.get("qualified_name") for option in options} == set(expected_sources), (
        f"选项限定名不匹配: {options}"
    )
    assert {option.get("name") for option in options} == {option["name"] for option in expected}
    for option in options:
        assert option.get("term_id"), f"选项缺 term_id: {option}"
        source = option.get("source")
        assert isinstance(source, dict), f"选项缺来源 source: {option}"
        qualified_name = option.get("qualified_name")
        assert source.get("db") == expected_sources[qualified_name]["db"], (
            f"来源域与限定名不一致: {option}"
        )


def test_p1_e3_reasoning_axis_options_are_calibers():
    """P1-E3：口径级歧义归 reasoning 轴，选项指向同表不同列。"""
    question, recall_results, packs = _ambiguous_context("amb-002", "交易")
    ambiguities = _collect_ambiguities(recall_results, packs)

    entry = _caliber_entry(ambiguities)
    assert entry.get("ambiguous_kind") == "reasoning", f"amb-002 应归 reasoning 轴: {entry}"

    options = entry.get("options")
    assert isinstance(options, list), f"term_caliber 应带 options 列表: {entry}"
    expected = list(question["expected_options"])
    assert all(isinstance(option, dict) for option in options), f"选项应为对象: {options}"
    assert {option.get("qualified_name") for option in options} == {
        option["qualified_name"] for option in expected
    }
    # 口径解释：限定名同表、不同列（而非跨表映射）
    names = {str(option.get("qualified_name")) for option in options}
    assert {name.split(".", 1)[0] for name in names} == {"orders"}, f"应同表口径: {names}"
    assert {name.rsplit(".", 1)[1] for name in names} == {"amount", "net_amount"}, f"应不同列: {names}"
    assert {option.get("name") for option in options} == {option["name"] for option in expected}


def test_p1_e2_multi_intent_control_is_not_clarified():
    """P1-E2：多诉求问题（GMV 和退款金额）不触发澄清。"""
    control = _control_question("ctl-002")
    question = str(control["question"])
    assert "GMV" in question and "退款金额" in question

    hits = [
        RecallHit(
            kind="term", entity_id="term_gmv", label="商品交易总额",
            channels=[("lexical", 1.0)], matched_on=["alias"],
            payload={"term_id": "term_gmv", "name": "商品交易总额",
                     "definition": "平台所有生成订单的总金额", "synonyms": ["GMV"],
                     "matched_token": "GMV"},
        ),
        RecallHit(
            kind="term", entity_id="term_refund", label="退款金额",
            channels=[("lexical", 1.0)], matched_on=["alias"],
            payload={"term_id": "term_refund", "name": "退款金额",
                     "definition": "已退款金额合计", "synonyms": [],
                     "matched_token": "退款金额"},
        ),
    ]
    ranked = mark_ambiguity(hits)
    assert all(not hit.payload.get("ambiguous") for hit in ranked), "多诉求不应标歧义"

    packs = SimpleNamespace(glossary=[term_view(hit) for hit in ranked])
    recall_results = {
        "terms": RoadResult("term", tuple(ranked), "ok"),
        "values": RoadResult("value", (), "no_hit"),
    }
    assert _collect_ambiguities(recall_results, packs) == []


class _EmptyStore:
    """FAISSStore 读面替身：空索引（单测不触真实向量通道）。"""

    def scan_vectors(self, offset: int, limit: int) -> list[dict[str, Any]]:
        """空索引翻页（对齐 glossary/sync 的翻页契约）。"""
        return []


def _scoped_term(
    term_id: str, name: str, db_key: str, table: str, column: str
) -> dict[str, Any]:
    """构造带 M2 域投影的词条行（装配来源：amb-003 expected_options）。

    ``scope_json`` 是 §3.2 的 DDL 字段；同时给出解析后的 ``scope`` 视图，
    使用例不绑定 list_terms 与 resolve 之间「在谁那里解析 JSON」的实现细节。
    """
    scope = {
        "source_ids": [db_key],
        "table_ids": [f"{db_key}.{table}"],
        "column_ids": [f"{db_key}.{table}.{column}"],
    }
    return {
        "term_id": term_id,
        "name": name,
        "definition": f"{name}（{db_key}.{table}.{column}）",
        "synonyms": "[]",
        "synonyms_list": [],
        "status": "active",
        "scope_json": json.dumps(scope, ensure_ascii=False),
        "scope": scope,
    }


def test_p2_e1_scope_filter_excludes_clone_terms(monkeypatch):
    """P2-E1：db_a 域内消歧只返回 db_a 术语，不出现 db_clone 同名术语。"""
    question = _ambiguous_question("amb-003")
    base_option, clone_option = list(question["expected_options"])
    base = _scoped_term("term_db_a_orders_amount", base_option["name"], "db_a", "orders", "amount")
    clone = _scoped_term(
        "term_db_clone_order_hdr_amount", clone_option["name"], "db_clone", "order_hdr", "amount"
    )
    terms = [base, clone]
    monkeypatch.setattr(glossary_recall.db, "list_terms", lambda *args, **kwargs: list(terms))
    monkeypatch.setattr(
        glossary_recall.sync, "_faiss_store", lambda workspace_id, dims=None: _EmptyStore()
    )

    # 先证问句本身必然歧义（去掉 scope 时两条同名词条都被词法档召回）
    unfiltered = glossary_recall.resolve(str(question["question"]))
    unfiltered_ids = {match["term"]["term_id"] for match in unfiltered["matches"]}
    assert unfiltered_ids == {base["term_id"], clone["term_id"]}, (
        f"fixture 问句应同时命中 db_a 与 db_clone: {unfiltered_ids}"
    )

    result = glossary_recall.resolve(
        str(question["question"]), scope={"source_ids": ["db_a"], "confidence": 1.0}
    )
    matched_ids = {match["term"]["term_id"] for match in result["matches"]}
    assert base["term_id"] in matched_ids, f"db_a 术语不应被过滤掉: {matched_ids}"
    assert clone["term_id"] not in matched_ids, f"db_clone 同名术语应被 scope 过滤: {matched_ids}"
