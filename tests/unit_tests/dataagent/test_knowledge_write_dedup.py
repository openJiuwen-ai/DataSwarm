# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""P3 同义异名：写入查重、别名召回与手动发布门禁。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §2.2（P3-I1/I2/I3/I6、P3-U3）
与 §3.3 第 4 条（自动 ``_auto_publish`` 与人工 ``publish_authority_asset`` 双路径接入）。

契约：

- 自动发布路径 ``schema_enrichment._auto_publish`` 消费
  ``conflict_judge.evaluate`` 的 ``RelationVerdict`` 动作分流：
  ``allow`` 对齐既有词条并把候选别名并入来源记录；发布时候选 ``alias_proposals``
  并入既有术语 synonyms（契约演进：设计 §4-L2「发布即收敛」与 L0 别名提案机制
  落地——原 P3-I1「仅记录、M6 才生效」翻转为本期生效）；
  ``alert`` 留候选并写 ``alignment_suggestion``；``block`` 不发布不合并。
- 人工发布路径 ``publication.publish_authority_asset`` 同法先判定：
  fuzzy/semantic 撞名必须把 ``alignment_suggestion`` 呈现给评审，显式确认
  （``source.alignment_decision == "create_new_term"``）才可覆盖，且覆盖记审计事件。
"""

from __future__ import annotations

import json

import pytest

from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.glossary import recall as glossary_recall
from dataswarm.knowledge.engine.glossary import sync as glossary_sync
from dataswarm.knowledge.engine.knowledge import conflict_judge, publication, schema_enrichment, store
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    prepare_metadata_db,
    seed_candidate,
    seed_terms,
)


@pytest.fixture()
def knowledge_env(monkeypatch, tmp_path):
    """tmp 元库 + 打桩 workspace；glossary 图/向量投影与 faiss 读面全部 stub。

    单测不碰 Neo4j / embedding / faiss（对齐 ``tests/unit_tests/dataagent/conftest.py``
    的红线），只验证元库与判定分流行为。
    """
    prepare_metadata_db(monkeypatch, tmp_path)
    monkeypatch.setattr(
        glossary_sync,
        "publish_term",
        lambda term, deleted=False: {
            "graph": {"status": "skipped", "reason": "unit-test"},
            "vector": {"status": "skipped", "reason": "unit-test"},
        },
    )
    # 召回层②向量通道：空索引 → 只走层①别名 / 层③词法，绝不 import 真实 faiss
    monkeypatch.setattr(glossary_sync, "_faiss_store", lambda *args, **kwargs: None)
    return tmp_path


def _verdict(other_id: str, *, relation: str, action: str, confidence: float = 0.9):
    """构造 conflict_judge.evaluate 的确定性返回值（M3 打桩点）。"""
    return [
        conflict_judge.RelationVerdict(
            other_id=other_id,
            tier="semantic",
            relation=relation,
            confidence=confidence,
            action=action,
            reason=f"unit-test verdict: {relation}",
        )
    ]


def _seed_existing_customer_term() -> dict:
    [term] = seed_terms(
        [
            {
                "term_id": "term_customer_no",
                "name": "客户编号",
                "definition": "客户在客户主数据中的唯一编号",
                "synonyms": ["客户ID"],
            }
        ]
    )
    return term


def _seed_customer_candidate(
    asset_id: str, title: str, content: str, alias_proposals: list[dict] | None = None
) -> dict:
    """schema_auto 的候选术语：来源是 crm.customer_no 列，标题为同义异名。

    ``alias_proposals`` 模拟文档通道 L0 投影进候选 source 的别名提案
    （每条 ``{"alias", "evidence_quote"}``）；schema_auto 候选本身不产提案，
    由用例按需注入以驱动发布并入路径。
    """
    return seed_candidate(
        {
            "asset_type": "term",
            "asset_id": asset_id,
            "title": title,
            "content": content,
            "scope": {"source_ids": ["src-crm"], "column_ids": ["crm.customer_no"]},
            "source": {
                "origin": "schema_auto",
                "schema": {"table": "crm", "column": "customer_no", "column_type": "TEXT"},
                **({"alias_proposals": alias_proposals} if alias_proposals else {}),
            },
        }
    )


def _term_ids() -> list[str]:
    return [term["term_id"] for term in glossary_db.list_terms()]


# ==========================================================================
# P3-I1 写入查重 allow（自动发布路径）
# ==========================================================================

def test_p3_i1_auto_publish_aligns_synonym_candidate_without_new_term(knowledge_env, monkeypatch):
    """exact_match + allow：不新建第二条词条，对齐既有 term，别名提案随发布并入其 synonyms。

    契约演进（原断言「仅记录 source.synonyms、不写入既有词条」有意翻转）：设计
    ``knowledge-document-upload-ambiguity-design.md`` §4-L2「发布即收敛」本期交付 +
    L0 别名提案机制落地（``source.alias_proposals``，抽取通道投影）——发布语义为
    「scope 并集 + 别名并入」，候选别名不再停留提案态。候选仍须携带
    ``alias_proposals``（文档通道 L0 的提案契约），自动发布合并来源侧 ``synonyms``
    的既有行为不变。
    """
    existing = _seed_existing_customer_term()
    candidate = _seed_customer_candidate(
        "bk_p3_i1",
        "customer_no",
        "客户唯一编号，跨订单引用同一客户实体",
        alias_proposals=[{"alias": "customer_no", "evidence_quote": "客户唯一编号，跨订单引用同一客户实体"}],
    )
    monkeypatch.setattr(
        conflict_judge,
        "evaluate",
        lambda asset: _verdict(existing["term_id"], relation="exact_match", action="allow", confidence=0.96),
    )

    schema_enrichment._auto_publish([candidate["asset_id"]])

    assert _term_ids() == [existing["term_id"]], "allow 对齐不得新建第二条词条"
    published = store.get_asset(candidate["asset_id"])
    assert published["status"] == "published"
    assert published["source"].get("alignment_ref") == f"term:{existing['term_id']}"
    recorded_aliases = {
        *(published["source"].get("aliases") or []),
        *(published["source"].get("synonyms") or []),
    }
    assert "customer_no" in recorded_aliases, "候选别名仍随来源记录（自动发布合并语义不变）"
    aligned = glossary_db.get_term(existing["term_id"])
    assert "customer_no" in aligned["synonyms_list"], (
        "对齐发布后别名提案并入目标术语 synonyms（设计 §4-L2「发布即收敛」，"
        "P3-I1 契约演进：M3 仅记录、本期生效）"
    )


# ==========================================================================
# P3-I2 / P3-I3 写入查重 alert / block（自动发布路径）
# ==========================================================================

def test_p3_i2_auto_publish_alert_leaves_candidate_with_suggestion(knowledge_env, monkeypatch):
    """close_match + alert：不自动发布，候选 source 写 alignment_suggestion 留评审。"""
    existing = _seed_existing_customer_term()
    candidate = _seed_customer_candidate("bk_p3_i2", "客户号", "客户主数据唯一编号")
    monkeypatch.setattr(
        conflict_judge,
        "evaluate",
        lambda asset: _verdict(existing["term_id"], relation="close_match", action="alert", confidence=0.62),
    )

    schema_enrichment._auto_publish([candidate["asset_id"]])

    current = store.get_asset(candidate["asset_id"])
    assert current["status"] == "candidate", "alert 不得自动发布"
    suggestion = current["source"].get("alignment_suggestion")
    assert suggestion, "alert 须在候选 source 写入 alignment_suggestion"
    assert existing["term_id"] in json.dumps(suggestion, ensure_ascii=False)
    assert _term_ids() == [existing["term_id"]], "alert 不得新建词条"
    publish_events = [event for event in store.events(candidate["asset_id"]) if event["action"] == "publish"]
    assert not publish_events, "alert 不应留下 publish 审计事件"


def test_p3_i3_auto_publish_block_never_merges_or_publishes(knowledge_env, monkeypatch):
    """conflict + block：不合并、不静默，候选留评审（防过度合并）。"""
    existing = _seed_existing_customer_term()
    candidate = _seed_customer_candidate("bk_p3_i3", "客户号", "同名但口径矛盾：按手机号归并客户")
    monkeypatch.setattr(
        conflict_judge,
        "evaluate",
        lambda asset: _verdict(existing["term_id"], relation="conflict", action="block", confidence=0.93),
    )

    schema_enrichment._auto_publish([candidate["asset_id"]])

    current = store.get_asset(candidate["asset_id"])
    assert current["status"] == "candidate", "block 不得发布"
    assert _term_ids() == [existing["term_id"]], "block 不得新建词条"
    publish_events = [event for event in store.events(candidate["asset_id"]) if event["action"] == "publish"]
    assert not publish_events, "block 不应留下 publish 审计事件"


# ==========================================================================
# P3-I6 手动发布路径（评审入口同样先判定，覆盖需显式确认）
# ==========================================================================

def test_p3_i6_manual_publish_blocks_unconfirmed_conflict(knowledge_env, monkeypatch):
    """P3-I6（第一半）：人工发布撞名候选，未显式确认时不得静默建词条，且呈现对齐建议。"""
    existing = _seed_existing_customer_term()
    candidate = seed_candidate(
        {
            "asset_type": "term",
            "asset_id": "bk_p3_i6a",
            "title": "客户号",
            "content": "客户主数据唯一编号",
            "owner": "reviewer",
            "scope": {"source_ids": ["src-crm"]},
            "source": {"origin": "manual"},
        }
    )
    monkeypatch.setattr(
        conflict_judge,
        "evaluate",
        lambda asset: _verdict(existing["term_id"], relation="close_match", action="alert", confidence=0.66),
    )

    try:
        blocked_result = publication.publish_authority_asset(candidate)
    except ValueError as blocked:
        assert "alignment_suggestion" in str(blocked)
    else:
        assert "alignment_suggestion" in json.dumps(blocked_result, ensure_ascii=False)
        assert blocked_result.get("status") in {"blocked", "conflict", "needs_confirmation"}


def test_p3_i6_manual_publish_confirmed_override_records_audit(knowledge_env, monkeypatch):
    """P3-I6（第二半）：显式确认后可覆盖发布，但不改既有词条别名，且必须记审计事件。"""
    existing = _seed_existing_customer_term()
    candidate = seed_candidate(
        {
            "asset_type": "term",
            "asset_id": "bk_p3_i6b",
            "title": "客户号",
            "content": "客户主数据唯一编号",
            "owner": "reviewer",
            "scope": {"source_ids": ["src-crm"]},
            "source": {"origin": "manual"},
        }
    )
    monkeypatch.setattr(
        conflict_judge,
        "evaluate",
        lambda asset: _verdict(existing["term_id"], relation="close_match", action="alert", confidence=0.66),
    )

    confirmed = {**candidate, "source": {**candidate["source"], "alignment_decision": "create_new_term"}}
    result = publication.publish_authority_asset(confirmed)
    assert result["status"] == "published"
    unchanged = glossary_db.get_term(existing["term_id"])
    assert "客户号" not in unchanged["synonyms_list"], "人工覆盖只建新词条，不改既有词条别名"
    payloads = "\n".join(event.get("payload_json") or "" for event in store.events(candidate["asset_id"]))
    assert "alignment_suggestion" in payloads, "覆盖必须记审计事件（含对齐建议）"


# ==========================================================================
# P3-U3 别名生成与召回（回归型，当前应绿）
# ==========================================================================

def test_p3_u3_alias_recall_normalizes_to_canonical(knowledge_env):
    """术语 synonyms 命中可召回，并归一到 canonical term（全角/大小写经归一）。"""
    [term] = seed_terms(
        [
            {
                "term_id": "term_gmv",
                "name": "商品交易总额",
                "definition": "特定周期内平台所有生成订单的总金额",
                "synonyms": ["GMV", "平台成交额"],
            }
        ]
    )

    result = glossary_recall.resolve("计算ＧＭＶ总额")

    assert result["matches"], "别名应可召回"
    top = result["matches"][0]
    assert top["term"]["term_id"] == term["term_id"]
    assert top["term"]["name"] == "商品交易总额"
    assert top["match_type"] == "alias"


def test_p3_u3_bare_alias_conflict_still_blocked(knowledge_env):
    """非法裸别名（跨术语撞名）仍被 glossary/db.py 唯一性校验拦截。"""
    seed_terms(
        [
            {
                "term_id": "term_customer_no",
                "name": "客户编号",
                "definition": "客户在客户主数据中的唯一编号",
                "synonyms": ["客户ID"],
            }
        ]
    )

    with pytest.raises(ValueError, match="已是术语"):
        glossary_db.create_term(
            {"name": "客户主键", "definition": "另一个术语", "synonyms": ["客户编号"]}
        )
    with pytest.raises(ValueError, match="已是术语"):
        glossary_db.create_term({"name": "客户编号", "definition": "同名重复词条"})
