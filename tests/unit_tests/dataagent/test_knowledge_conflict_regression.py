# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""R1/R2/R3 回归与成本用例（M1：R1/R2 应绿，R3 先红）。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §2.2「回归与工程约束」。

覆盖：
- R1 ``store.conflicts()`` 精确同名行为不变（同 asset_type + 归一化标题 + 内容比较）；
- R2 发布/派生幂等（``schema_fingerprint``）与换源伪删除（``sync_activation``）互不干扰；
- R3 查重成本：自动发布 N 个候选的 LLM 调用次数 == N（非全库两两）。

**M1 状态**：R3 预期红——``schema_enrichment._auto_publish`` 尚未接入
``conflict_judge.evaluate``，``_call_llm`` 调用数为 0；R1/R2 断言当前行为，应绿。
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.knowledge import conflict_judge, schema_candidates, schema_enrichment, store
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import prepare_metadata_db

_REF_A = "sqlite:///A.db"
_REF_B = "sqlite:///B.db"


# ==========================================================================
# R1：现有 conflicts() 精确匹配行为不变
# ==========================================================================


def test_r1_conflicts_keeps_normalized_name_and_content_semantics(monkeypatch, tmp_path):
    """同 asset_type + 归一化标题 + 内容不同 → 冲突；内容相同或类型不同 → 不冲突。"""
    prepare_metadata_db(monkeypatch, tmp_path)

    base = store.create_candidate(
        {
            "asset_type": "rule",
            "title": "Refund Policy",
            "content": "剔除全额退款订单",
            "scope": {"workspace_wide": True},
            "source": {"origin": "manual"},
        }
    )
    # 全角字母/大小写差异经 store.normalize（NFKC + casefold + 空白折叠）后视为同名
    duplicate = store.create_candidate(
        {
            "asset_type": "rule",
            "title": "ｒｅｆｕｎｄ ｐｏｌｉｃｙ",
            "content": "按退款发生日剔除",
            "scope": {"workspace_wide": True},
            "source": {"origin": "manual"},
        }
    )
    conflicts = store.conflicts(duplicate)
    assert [item["asset_id"] for item in conflicts] == [base["asset_id"]]
    assert conflicts[0]["kind"] == "document_definition_conflict"
    assert conflicts[0]["content"] == "剔除全额退款订单"

    # 同名同内容不算冲突（信息一致）
    content_a = store.create_candidate(
        {
            "asset_type": "rule",
            "title": "日期边界",
            "content": "使用支付日期",
            "scope": {"workspace_wide": True},
            "source": {"origin": "manual"},
        }
    )
    content_b = store.create_candidate(
        {
            "asset_type": "rule",
            "title": "日期边界",
            "content": "使用支付日期",
            "scope": {"workspace_wide": True},
            "source": {"origin": "manual"},
        }
    )
    assert content_a["asset_id"] != content_b["asset_id"]
    assert store.conflicts(content_b) == []

    # 标题相同但 asset_type 不同不参与同名比较
    other_type = store.create_candidate(
        {
            "asset_type": "mapping",
            "title": "日期边界",
            "content": "完全不同的映射内容",
            "scope": {"workspace_wide": True},
            "source": {"origin": "manual"},
        }
    )
    assert store.conflicts(other_type) == []


def test_r1_conflicts_matches_existing_terms_by_name_or_synonym(monkeypatch, tmp_path):
    """术语候选撞既有术语主名/别名且定义不同 → ``existing_term_conflict``。"""
    prepare_metadata_db(monkeypatch, tmp_path)

    term = glossary_db.create_term({"name": "商品交易总额", "definition": "成交订单金额合计"})
    alias_term = glossary_db.create_term(
        {"name": "GMV", "definition": "成交订单金额合计", "synonyms": ["交易总额"]}
    )

    by_name = store.create_candidate(
        {
            "asset_type": "term",
            "title": "商品交易总额",
            "content": "含税成交金额",
            "scope": {"workspace_wide": True},
            "source": {"origin": "manual"},
        }
    )
    assert [(item["kind"], item["asset_id"]) for item in store.conflicts(by_name)] == [
        ("existing_term_conflict", term["term_id"])
    ]

    by_synonym = store.create_candidate(
        {
            "asset_type": "term",
            "title": "交易总额",
            "content": "成交订单金额合计（净额）",
            "scope": {"workspace_wide": True},
            "source": {"origin": "manual"},
        }
    )
    assert [(item["kind"], item["asset_id"]) for item in store.conflicts(by_synonym)] == [
        ("existing_term_conflict", alias_term["term_id"])
    ]


# ==========================================================================
# R2：发布/派生幂等与换源伪删除互不干扰
# ==========================================================================


def _fake_db_connector(monkeypatch, tables: dict[str, list[dict[str, Any]]]) -> None:
    """注入确定性 schema 反射（零网络），供 derive_candidates 使用。"""
    fake = SimpleNamespace(
        tables=lambda _ref: {"tables": list(tables)},
        schema=lambda _ref, table: {"table": table, "columns": tables.get(table, [])},
    )
    from dataswarm.knowledge.engine.common import db as dataagent_db

    monkeypatch.setattr(dataagent_db, "db_connector", fake)


def test_r2_schema_fingerprint_idempotency_and_source_swap_do_not_interfere(monkeypatch, tmp_path):
    """同源重派生按指纹跳过；换源只伪删除可见性，重绑回后指纹去重口径不变。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    _fake_db_connector(monkeypatch, {"orders": [{"name": "order_status", "type": "VARCHAR(32)", "pk": False}]})

    first = schema_candidates.derive_candidates(_REF_A, source_id="A")
    assert first["created_count"] == 1
    fingerprint = first["created"][0]["source"]["schema_fingerprint"]
    assert fingerprint

    # 同源重派生：指纹去重，不重复建候选
    second = schema_candidates.derive_candidates(_REF_A, source_id="A")
    assert second["created_count"] == 0
    assert second["skipped_existing"] == 1
    assert len(store.list_assets()) == 1

    # 换源 A → B：A 的派生知识伪删除（读路径不可见），但未物理删除
    assert store.sync_activation(_REF_B) == {"deactivated": 1, "reactivated": 0}
    assert store.list_assets() == []
    third = schema_candidates.derive_candidates(_REF_B, source_id="B")
    assert third["created_count"] == 1
    assert [asset["scope"]["source_ids"] for asset in store.list_assets()] == [["B"]]

    # 重绑回 A：伪删除行重新激活，指纹与来源保持原值
    assert store.sync_activation(_REF_A) == {"deactivated": 1, "reactivated": 1}
    active = store.list_assets()
    assert [asset["scope"]["source_ids"] for asset in active] == [["A"]]
    assert active[0]["source"]["schema_fingerprint"] == fingerprint

    # 换源往返后查重口径不受影响：仍有资产，重派生仍按指纹跳过
    fourth = schema_candidates.derive_candidates(_REF_A, source_id="A")
    assert fourth["created_count"] == 0
    assert fourth["skipped_existing"] == 1
    assert store.conflicts(active[0]) == []


# ==========================================================================
# R3：查重成本（LLM 调用次数 == 新增候选数）
# ==========================================================================


def test_r3_auto_publish_llm_calls_equal_candidate_count(monkeypatch, tmp_path):
    """自动发布 N 个候选只应产生 N 次 LLM 终审（非全库两两比较）。"""
    prepare_metadata_db(monkeypatch, tmp_path)

    calls: list[str] = []

    def fake_call_llm(prompt: str) -> str:
        calls.append(prompt)
        return "{}"

    monkeypatch.setattr(conflict_judge, "_call_llm", fake_call_llm)

    candidates = [
        store.create_candidate(
            {
                "asset_type": "rule",
                "title": f"自动发布口径{index}",
                "content": f"口径内容{index}",
                "scope": {"workspace_wide": True},
                "source": {"origin": "manual"},
            }
        )
        for index in range(3)
    ]

    schema_enrichment._auto_publish([candidate["asset_id"] for candidate in candidates])

    assert len(calls) == len(candidates), (
        f"查重 LLM 调用应为每候选一次（{len(candidates)} 次），实际 {len(calls)} 次"
        "——自动发布尚未接入 conflict_judge.evaluate"
    )
