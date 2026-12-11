# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""P2 检索 scope 过滤（I1/I2/I4）。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §2.2（P2 用例清单）、
§3.2 第 4-7 条（检索 scope 过滤、手工术语全局可见、低置信路由守卫）。

契约：
- ``resolve(scope={"source_ids": [...], "confidence": float})`` 在命中域内术语
  的同时排除其他域的术语；
- ``confidence`` 缺失或低于阈值（默认 0.5）时**不过滤**（全量召回），且命中项
  必带 ``qualified_name``；
- 无域归属的手工术语（scope 为空）始终放行，不做额外标记。
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.analysis import full_context
from dataswarm.knowledge.engine.glossary import recall
from dataswarm.knowledge.engine.glossary import sync as glossary_sync
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db, seed_terms


@pytest.fixture()
def metadata_env(monkeypatch, tmp_path):
    """tmp 元库 + glossary 缓存复位；向量读面固定为空（conftest 已关嵌入通道）。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    monkeypatch.setattr(glossary_sync, "_faiss_store", lambda *args, **kwargs: None)
    return tmp_path


def _seed_domain_terms() -> list[dict]:
    """两条同名片段术语，分属 db_a / db_b 两个数据源域。"""
    return seed_terms(
        [
            {
                "name": "订单状态",
                "definition": "订单在交易流程中的状态（待支付/已完成）",
                "scope": {
                    "source_ids": ["db_a"],
                    "table_ids": ["orders"],
                    "column_ids": ["orders.status"],
                },
            },
            {
                "name": "物流状态",
                "definition": "订单包裹在履约流程中的状态（待发货/已签收）",
                "scope": {
                    "source_ids": ["db_b"],
                    "table_ids": ["orders"],
                    "column_ids": ["orders.status"],
                },
            },
        ]
    )


def _names(result: dict) -> list[str]:
    return [match["term"]["name"] for match in result["matches"]]


def _payload(match: dict) -> dict:
    """归一化命中投影：字段可能落在 match 顶层或其 term 子投影（M2 契约形态）。"""
    return {**match, **(match.get("term") or {})}


def test_p2_i1_scope_filter_excludes_other_source_terms(metadata_env):
    """P2-I1：domain=db_a 时 resolve 不返回 db_b 域的同名术语。"""
    _seed_domain_terms()

    result = recall.resolve("状态", scope={"source_ids": ["db_a"], "confidence": 0.9})

    names = _names(result)
    assert "订单状态" in names
    assert "物流状态" not in names


def test_p2_i2_full_context_glossary_respects_source_scope(metadata_env):
    """P2-I2：full_context.catalog 按 source_ids 只铺当前域术语。"""
    _seed_domain_terms()

    packs, trace = full_context.catalog(WORKSPACE, {}, ["db_a"])

    assert packs is not None
    assert trace["strategy"] == "full_context"
    names = [item["name"] for item in packs.glossary]
    assert "订单状态" in names
    assert "物流状态" not in names


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param({"source_ids": ["db_a"]}, id="confidence-missing"),
        pytest.param({"source_ids": ["db_a"], "confidence": 0.3}, id="confidence-low"),
    ],
)
def test_p2_i4_low_confidence_scope_does_not_filter(metadata_env, scope):
    """P2-I4：域判定置信度缺失/低于阈值时不过滤（全量召回）且带 qualified_name。"""
    _seed_domain_terms()

    result = recall.resolve("状态", scope=scope)

    names = _names(result)
    assert "订单状态" in names
    assert "物流状态" in names  # 低置信守卫：不得静默丢弃其他域术语
    for match in result["matches"]:
        assert _payload(match).get("qualified_name")


def test_human_qualified_name_strips_internal_column_id():
    """L1 内部列 ID（col:engine:source:db.table.column）展示为「表.列」。"""
    assert recall.human_qualified_name(
        "col:mysql:test:demo_ambiguity.orders.status") == "orders.status"
    assert recall.human_qualified_name("orders.status") == "orders.status"
    assert recall.human_qualified_name("status") == "status"
    assert recall.human_qualified_name("") == ""


def test_internal_column_id_projects_to_table_column(metadata_env):
    """真实派生 scope 形态下，resolve/term_view 的限定名不得暴露内部列 ID。"""
    from dataswarm.knowledge.engine.analysis.model import RecallHit
    from dataswarm.knowledge.engine.analysis.shortcut import term_view

    seed_terms([{
        "name": "发货状态",
        "definition": "发货单在履约流程中的状态",
        "scope": {
            "source_ids": ["db_a"],
            "table_ids": ["shipments"],
            "column_ids": ["col:mysql:test:demo_ambiguity.shipments.status"],
        },
    }])
    result = recall.resolve("状态", scope={"source_ids": ["db_a"], "confidence": 0.9})
    match = result["matches"][0]
    assert match["qualified_name"] == "shipments.status"
    hit = RecallHit(
        kind="term", entity_id=match["term"]["term_id"], label=match["term"]["name"],
        channels=[(match["match_type"], match["score"])],
        matched_on=list(match.get("matched_on") or []),
        payload={**match["term"], **match, "synonyms": match["term"].get("synonyms_list") or []},
    )
    assert term_view(hit)["qualified_name"] == "shipments.status"
