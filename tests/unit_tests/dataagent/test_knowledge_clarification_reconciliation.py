# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""判定双向调和（读时补偿）：同一对词条双向各判一次、互不知晓的保守阻塞豁免。

背景：判定按候选逐条跑，A/B 双向各判一次；两侧 prose 结论一致（并列口径变体
都判 independent、不应合并）时，单侧置信低于阈值会把不该澄清的一条卡在待澄清
且无决策选项。调和规则（``store._verdict_reconciled``）：对方
``conflict_verdicts`` 中存在指向本候选（other_id 兼容 asset_id 与
``term_knowledge_<asset_id>`` 两形态）的反向 verdict，relation 一致、
action=allow、置信严格大于正向 → 已调和，不阻塞待澄清与发布；其余情形维持
保守阻塞，conflict(block) 永不降级。

两处口径（``review_projection.is_resolution_pending`` 待澄清分区、
``store._unresolved_clarification`` 发布守卫）共用单条收敛点
``store._verdict_blocks``，每个用例同时断言两处，锁死结论一致。
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.knowledge import review_projection, store
from tests.unit_tests.dataagent.test_knowledge_binding_regressions import (
    candidate,
)
from tests.unit_tests.dataagent.test_knowledge_binding_regressions import (
    isolated as _isolated,
)


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    return _isolated.__wrapped__(monkeypatch, tmp_path)


def _verdict(other_id: str, *, relation: str, action: str, confidence: float) -> dict:
    """构造 ``source.conflict_verdicts`` 缓存条目（判定缓存契约形态）。"""
    return {
        "other_id": other_id,
        "tier": "fuzzy",
        "relation": relation,
        "confidence": confidence,
        "action": action,
        "reason": "判定依据",
        "degraded": False,
        "judged_revision": 1,
    }


def _pair(alert_rel: str, reverse_rel: str, *, reverse_action: str, reverse_confidence: float):
    """构造互指的双候选：A 对 B alert 0.72，B 对 A 按参数反向判定。"""
    first = candidate(title="库存周转天数（财务）", content="财务口径的库存周转天数")
    second = candidate(title="库存周转天数（供应链）", content="供应链口径的库存周转天数")
    store.update_candidate(first["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(second["asset_id"], relation=alert_rel, action="alert", confidence=0.72),
    ]}})
    store.update_candidate(second["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(first["asset_id"], relation=reverse_rel, action=reverse_action,
                 confidence=reverse_confidence),
    ]}})
    return first, second


def _pending(asset: dict) -> tuple[bool, bool]:
    """两处口径的待澄清结论（分区标记 / 发布守卫，必须恒一致）。"""
    row = store.get_asset(asset["asset_id"])
    return review_projection.is_resolution_pending(row), store._unresolved_clarification(row)


def test_reverse_higher_confidence_allow_reconciles_both_gates_and_publish(isolated):
    """双向同 relation、反向 allow 置信严格更高 → 两处口径均不 pending，发布放行。

    实证场景：并列口径变体两侧都判 independent（prose 结论一致），供应链侧
    0.72 < 0.8 卡待澄清、财务侧 0.96 allow——调和后供应链侧不再孤立待澄清。
    """
    first, second = _pair("independent", "independent", reverse_action="allow", reverse_confidence=0.96)
    assert _pending(first) == (False, False)
    assert _pending(second) == (False, False)
    published = store.transition(first["asset_id"], "publish")
    assert published["status"] == "published"


def test_reverse_projection_form_other_id_reconciles(isolated):
    """反向 verdict 的 other_id 为 ``term_knowledge_<asset_id>`` 投影形态同样调和。"""
    first = candidate(title="库存周转天数（财务）", content="财务口径的库存周转天数")
    second = candidate(title="库存周转天数（供应链）", content="供应链口径的库存周转天数")
    store.update_candidate(first["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(second["asset_id"], relation="independent", action="alert", confidence=0.72),
    ]}})
    store.update_candidate(second["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(f"term_knowledge_{first['asset_id']}", relation="independent",
                 action="allow", confidence=0.96),
    ]}})
    assert _pending(first) == (False, False)


def test_relation_mismatch_stays_pending(isolated):
    """反向 relation 与正向不一致 → 维持保守阻塞（两处口径一致）。"""
    first, _second = _pair("independent", "exact_match", reverse_action="allow", reverse_confidence=0.96)
    assert _pending(first) == (True, True)


def test_both_alert_stays_pending(isolated):
    """双向均 alert（无 allow 侧）→ 维持阻塞。"""
    first, _second = _pair("independent", "independent", reverse_action="alert", reverse_confidence=0.96)
    assert _pending(first) == (True, True)


def test_no_reverse_verdict_stays_pending(isolated):
    """对方无指向本候选的反向 verdict → 维持阻塞。"""
    first, second = candidate(title="客户籍贯", content="客户的户籍所在地"), candidate(title="客户城市", content="客户所在的城市")
    store.update_candidate(first["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(second["asset_id"], relation="independent", action="alert", confidence=0.72),
    ]}})
    assert _pending(first) == (True, True)


def test_equal_confidence_not_reconciled(isolated):
    """置信严格大于才调和：反向置信与正向相等 → 维持阻塞。"""
    first, _second = _pair("independent", "independent", reverse_action="allow", reverse_confidence=0.72)
    assert _pending(first) == (True, True)


def test_conflict_block_never_downgrades(isolated):
    """conflict(block) 永不降级：即使反向 verdict 同 relation、allow、置信更高也不调和。"""
    first, _second = _pair("conflict", "conflict", reverse_action="allow", reverse_confidence=1.0)
    assert _pending(first) == (True, True)


def test_gates_agree_on_unreconciled_and_reconciled_mix(isolated):
    """同一候选多条判定并存：未调和的任一条维持 pending，调和结论逐条生效。"""
    first, second = (
        candidate(title="客户籍贯", content="客户的户籍所在地"),
        candidate(title="客户城市", content="客户所在的城市"),
    )
    third = candidate(title="客户地址", content="客户的邮寄地址")
    store.update_candidate(first["asset_id"], {"source": {"conflict_verdicts": [
        # 未调和：third 无反向
        _verdict(third["asset_id"], relation="independent", action="alert", confidence=0.72),
        # 已调和：second 反向 allow 0.96
        _verdict(second["asset_id"], relation="independent", action="alert", confidence=0.72),
    ]}})
    store.update_candidate(second["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(first["asset_id"], relation="independent", action="allow", confidence=0.96),
    ]}})
    assert _pending(first) == (True, True)
    # 未调和条退役后（对方不活跃），剩余判定全部调和 → 出列
    store.transition(third["asset_id"], "retire")
    assert _pending(first) == (False, False)
