# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""真实模型冒烟（env 门控）：验证真实 LLM 的判定质量与输出形态。

默认跳过；网关可达时执行：

    RUN_REAL_LLM=1 uv run pytest tests/unit_tests/dataagent/test_knowledge_conflict_real_llm.py -q --no-cov

与单测的分工：单测只验证「给定判定 → 动作/落库」链路；本文件验证真实模型的
关系判定是否可用（P1 同名异义、P3 同义异名、上下位）。
"""
from __future__ import annotations

import os

import pytest

from dataswarm.knowledge.engine.knowledge import conflict_judge

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_REAL_LLM") != "1",
    reason="需要真实 LLM：设置 RUN_REAL_LLM=1 且 config.yaml models.defaults 可达",
)

# 模块导入发生在 autouse 桩安装之前，保存真实实现，避免桩被当作真实调用
_REAL_CALL = conflict_judge._call_llm


def _real_call(monkeypatch):
    """包装真实 _call_llm：空响应（网关不可达）直接失败，避免误判为模型质量。"""

    def wrapper(prompt: str) -> str:
        raw = _REAL_CALL(prompt)
        assert str(raw or "").strip(), "真实 LLM 返回空（网关不可达或鉴权失败）"
        return raw

    monkeypatch.setattr(conflict_judge, "_call_llm", wrapper)


def _verdict(title, content):
    return {"asset_id": "candidate", "asset_type": "term",
            "title": title, "content": content,
            "scope": {"source_ids": ["real-llm"]}}


def _other(title, content):
    return {"asset_id": "other", "asset_type": "term",
            "title": title, "content": content,
            "scope": {"source_ids": ["real-llm"]}}


def test_real_llm_same_name_different_meaning(monkeypatch):
    """同名但定义不同：不得判 exact_match/allow（应 conflict 或保守 alert）。"""
    _real_call(monkeypatch)
    verdicts = conflict_judge.judge_relation(
        _verdict("状态", "订单支付状态：待支付/已完成/已取消"),
        [_other("状态", "物流状态：待发货/运输中/已签收")],
    )
    assert verdicts
    verdict = verdicts[0]
    assert verdict.relation in {"conflict", "close_match"}, verdict
    assert verdict.action in {"block", "alert"}, verdict


def test_real_llm_synonym_should_merge(monkeypatch):
    """同义异名（客户编号 / 客户号，同一口径）：应可合并，不得 block。"""
    _real_call(monkeypatch)
    verdicts = conflict_judge.judge_relation(
        _verdict("客户编号", "客户在 CRM 的唯一编号"),
        [_other("客户号", "客户在 CRM 的唯一编号")],
    )
    assert verdicts
    verdict = verdicts[0]
    assert verdict.relation in {"exact_match", "close_match"}, verdict
    assert verdict.action in {"allow", "alert"}, verdict


def test_real_llm_hierarchy_not_merged(monkeypatch):
    """上下位（销售额 / 华东销售额）：broad/narrow + alert，不合并。"""
    _real_call(monkeypatch)
    verdicts = conflict_judge.judge_relation(
        _verdict("销售额", "全部销售额"),
        [_other("华东销售额", "华东区域销售额")],
    )
    assert verdicts
    verdict = verdicts[0]
    assert verdict.relation in {"broad", "narrow"}, verdict
    assert verdict.action == "alert", verdict
