# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""M1「先红」用例：P2 provenance 投影（U1/U2/U3）。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §2.2（P2 用例清单）、
§3.2（M2 provenance 投影）。M1 只写期望行为，不在本文件实现业务逻辑：
当前 ``dw_ontology_terms`` 尚无 ``scope_json`` 列，发布层也未投影/并集候选来源，
``term_view`` 也还没有 ``qualified_name``/``source`` 字段——因此三条用例在
M1 阶段应以 AssertionError 变红，M2 落地后转绿。

契约（Gate 0 待评审确认）：
- 新建术语路径：候选 ``scope``（source_ids/table_ids/column_ids）投影到
  ``dw_ontology_terms.scope_json``；
- 对齐路径：候选来源**并入**既有术语的 ``scope_json``（来源并集，不融合定义/别名）；
- ``term_view`` 从命中术语携带的 ``scope`` 派生 ``qualified_name``（``表.列``）
  与 ``source`` 字段。
"""
from __future__ import annotations

import json

import pytest

from dataswarm.knowledge.engine.analysis.shortcut import term_view
from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.glossary import sync as glossary_sync
from dataswarm.knowledge.engine.knowledge import store
from dataswarm.knowledge.engine.knowledge.roads import RecallHit
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    prepare_metadata_db,
    seed_candidate,
    seed_terms,
)


@pytest.fixture()
def metadata_env(monkeypatch, tmp_path):
    """tmp 元库 + glossary 缓存复位；向量读面固定为空（conftest 已关嵌入通道）。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    # 不 import 真实 FAISS：读取面固定为空，术语发布只走表写与图投影降级。
    monkeypatch.setattr(glossary_sync, "_faiss_store", lambda *args, **kwargs: None)
    return tmp_path


def _scope_of(term: dict | None) -> dict:
    """读取术语行的 scope 投影（M2 前该列不存在 → 空 dict）。"""
    assert term is not None
    return json.loads(term.get("scope_json") or "{}")


def test_p2_u1_publish_projects_candidate_scope_onto_created_term(metadata_env):
    """P2-U1：create_new_term 发布后新词条带 scope_json（source/table/column）。"""
    asset = seed_candidate(
        {
            "asset_type": "term",
            "title": "订单状态",
            "content": "订单在交易流程中的状态（待支付/已完成）",
            "scope": {
                "source_ids": ["db_a"],
                "table_ids": ["orders"],
                "column_ids": ["orders.status"],
            },
            "source": {"origin": "manual", "alignment_decision": "create_new_term"},
        }
    )

    published = store.transition(asset["asset_id"], "publish")
    assert published["status"] == "published"

    term = glossary_db.get_term(f"term_knowledge_{asset['asset_id']}")
    scope = _scope_of(term)
    assert scope.get("source_ids") == ["db_a"]
    assert "orders" in (scope.get("table_ids") or [])
    assert "orders.status" in (scope.get("column_ids") or [])


def test_p2_u2_alignment_path_unions_candidate_sources_into_existing_term(metadata_env):
    """P2-U2：对齐既有术语时，候选来源并入既有术语 scope_json（来源并集）。"""
    [existing] = seed_terms(
        [
            {
                "name": "订单状态",
                "definition": "订单在交易流程中的状态（待支付/已完成）",
                "source": "manual",
            }
        ]
    )

    asset = seed_candidate(
        {
            "asset_type": "term",
            "title": "订单状态口径补充",
            "content": "订单状态的口径补充说明",
            "scope": {
                "source_ids": ["db_a"],
                "table_ids": ["orders"],
                "column_ids": ["orders.status"],
            },
            "source": {"origin": "manual", "alignment_ref": f"term:{existing['term_id']}"},
        }
    )

    published = store.transition(asset["asset_id"], "publish")
    assert published["status"] == "published"

    term = glossary_db.get_term(existing["term_id"])
    scope = _scope_of(term)
    assert "db_a" in (scope.get("source_ids") or [])
    assert "orders" in (scope.get("table_ids") or [])
    assert "orders.status" in (scope.get("column_ids") or [])


def test_p2_u3_term_view_carries_qualified_name_and_source():
    """P2-U3：term_view 输出含 qualified_name（表.列）与来源字段。"""
    hit = RecallHit(
        kind="term",
        entity_id="term_orders_status",
        label="订单状态",
        channels=[("lexical", 1.0)],
        matched_on=["alias"],
        payload={
            "term_id": "term_orders_status",
            "name": "订单状态",
            "definition": "订单在交易流程中的状态（待支付/已完成）",
            "synonyms": ["订单流转状态"],
            "matched_token": "订单状态",
            # M2：召回 payload 随术语带上发布时投影的 scope（来源随术语走）。
            "scope": {
                "source_ids": ["db_a"],
                "table_ids": ["orders"],
                "column_ids": ["orders.status"],
            },
        },
    )

    view = term_view(hit)
    assert view.get("qualified_name") == "orders.status"
    assert view.get("source")
    assert "db_a" in json.dumps(view["source"], ensure_ascii=False)
