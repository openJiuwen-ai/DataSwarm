# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""M3 冲突判定阶梯用例（M1 先红）：三档匹配 × 六类关系 × 三档动作。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §2.2（P3-U1a/U1b/U2/I4）
与 §3.3（三档匹配、六类关系、动作映射、上下位不合并）。

覆盖：
- P3-U1a：``match_tier`` 的 exact / fuzzy / None 三态；
  **繁简（销售/銷售）与缩写（uid/user_id）必须落 None**（difflib 数学上不可达，
  归 semantic 档，方案 §3.3）；
- P3-U1b：``judge_relation`` 消费 ``semantic_matches`` 的语义候选
  （单元打桩；真实 embedding 冒烟用 ``RUN_REAL_EMBED=1`` 门控，默认 skip）；
- P3-U2：``relation_action`` 六类关系 → 三档动作，含低置信与非法关系降级；
- P3-I4：``load_pairs()`` 全部上下位对判 broad/narrow 且 action=alert，不合并；
- 附加：用标注集全量计算 P3 precision/recall/误合并率（Gate 2 指标）。

**M1 状态**：判定器实现属 M3，本文件当前应红（``NotImplementedError``）。
离线指标用例把 LLM 标注结论注入 ``_call_llm`` 以保证确定性——它验证的是
「判定 → 动作 → 指标聚合」链路，LLM 自身质量由门控冒烟与 Gate 0 基线测量。
"""
from __future__ import annotations

import json
import os

import pytest

from dataswarm.knowledge.engine.knowledge import conflict_judge
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import load_pairs

#: 上下位标注对（load_pairs 中 kind=hierarchy）
HIERARCHY_PAIRS = [pair for pair in load_pairs() if pair.get("kind") == "hierarchy"]

#: 标注集中「应合并」与「不得合并」的类别
MERGE_KINDS = {"synonym", "synonym_mirror"}
NEGATIVE_KINDS = {"distinct", "conflict"}


# ==========================================================================
# P3-U1a 三档匹配：fuzzy 档只覆盖 difflib 可达的变体
# ==========================================================================

@pytest.mark.parametrize(
    ("name_a", "name_b"),
    [
        ("Amount", "amount"),             # casefold
        ("ＡＭＯＵＮＴ", "amount"),         # 全角字母 → NFKC 后与半角相等（exact 优先于 fuzzy）
        ("订单金额 ", "订单金额"),          # 首尾空白被折叠
        ("订单金额", "订单金额"),           # 归一化后同名
    ],
)
def test_match_tier_exact(name_a, name_b):
    """归一化（NFKC + casefold + 空白折叠）后相等 → exact。"""
    assert conflict_judge.match_tier(name_a, name_b) == "exact"


def test_match_tier_exact_via_alias():
    """名称与对方别名归一化后相等也属 exact（签名含 aliases_a/aliases_b）。"""
    assert conflict_judge.match_tier(
        "商品交易总额", "成交总额", aliases_b=("商品交易总额",)) == "exact"


@pytest.mark.parametrize(
    ("name_a", "name_b", "reason"),
    [
        ("amout", "amount", "typo 近形"),
        ("订单 金额", "订单金额", "半角空格差异"),
        ("订单　金额", "订单金额", "全角空格（NFKC → 空格）差异"),
        ("商品订单成交金额（元）", "商品订单成交金额", "全角括号差异"),
        ("amount", "(amount)", "半角括号差异"),
    ],
)
def test_match_tier_fuzzy(name_a, name_b, reason):
    """difflib 可达的近形变体 → fuzzy（方案 §3.3 第 1 条档 2）。"""
    assert conflict_judge.match_tier(name_a, name_b) == "fuzzy", reason


@pytest.mark.parametrize(
    ("name_a", "name_b", "reason"),
    [
        ("销售", "銷售", "繁简差异 difflib 无足够公共字符，归 semantic 档"),
        ("uid", "user_id", "缩写对 difflib 数学上不可达，归 semantic 档"),
        ("销售额", "库存数量", "语义无关"),
    ],
)
def test_match_tier_returns_none_for_semantic_only(name_a, name_b, reason):
    """繁简/缩写不得误落 fuzzy 档（否则会跳过 embedding 终审）。"""
    assert conflict_judge.match_tier(name_a, name_b) is None, reason


# ==========================================================================
# P3-U1b semantic 档：judge_relation 消费 semantic_matches 候选
# ==========================================================================

def test_judge_relation_consumes_semantic_candidates(monkeypatch):
    """繁简异名经 monkeypatch 的语义档命中，judge_relation 采纳语义候选。"""
    candidate = {"id": "cand-1", "name": "销售", "definition": "销售额"}
    others = [{"id": "term-1", "name": "銷售", "definition": "营业额"}]
    calls: list[tuple[dict, list[dict]]] = []

    def fake_semantic_matches(cand, other_list, *, threshold=0.8):
        calls.append((cand, other_list))
        return [{"other_id": "term-1", "score": 0.9}]

    monkeypatch.setattr(conflict_judge, "semantic_matches", fake_semantic_matches)
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: json.dumps({"relation": "exact_match", "confidence": 0.9}))

    verdicts = conflict_judge.judge_relation(candidate, others)

    assert calls, "judge_relation 未走到语义档（match_tier 对繁简应返回 None）"
    assert len(verdicts) == 1
    verdict = verdicts[0]
    assert verdict.other_id == "term-1"
    assert verdict.tier == "semantic"
    assert verdict.relation == "exact_match"
    assert verdict.action == "allow"


@pytest.mark.skipif(
    os.environ.get("RUN_REAL_EMBED") != "1",
    reason="真实 embedding 冒烟测试需 RUN_REAL_EMBED=1（默认不进常规门禁）",
)
def test_real_embedding_semantic_zh_variant(monkeypatch):
    """繁简异名的真实 embedding 冒烟：cosine ≥ 0.8 命中 semantic 档。"""
    monkeypatch.setenv("DATASWARM_METRICS_EMB_ENABLED", "true")
    from dataswarm.knowledge.engine.glossary import sync as glossary_sync

    monkeypatch.setattr(glossary_sync, "_embedding_configured", lambda: True)

    matches = conflict_judge.semantic_matches(
        {"name": "销售", "definition": "销售额"},
        [{"id": "term-1", "name": "銷售", "definition": "营业额"}],
    )

    assert matches, "真实 embedding 未召回繁简异名候选"
    assert matches[0]["other_id"] == "term-1"
    assert matches[0]["score"] >= 0.8


# ==========================================================================
# P3-U2 六类关系 → 三档动作
# ==========================================================================

@pytest.mark.parametrize(
    ("relation", "confidence", "expected_action"),
    [
        ("exact_match", 0.95, "allow"),   # 高置信对齐/合并
        ("exact_match", 0.8, "allow"),    # 阈值边界为 >=
        ("exact_match", 0.79, "alert"),   # 低置信宁保守
        ("close_match", 0.95, "alert"),   # 相关但口径不同，留评审
        ("broad", 0.95, "alert"),         # 上位不合并
        ("narrow", 0.95, "alert"),        # 下位不合并
        ("conflict", 0.99, "block"),      # 矛盾永不自动合并
        ("independent", 0.95, "allow"),   # 无关 → 新建
        ("totally_unknown", 0.95, "alert"),  # 非法关系降级
        ("", 0.95, "alert"),              # 空关系降级
    ],
)
def test_relation_action_mapping(relation, confidence, expected_action):
    """六类关系 × 置信度 → allow/alert/block（方案 §3.3 第 2 条）。"""
    assert conflict_judge.relation_action(relation, confidence) == expected_action


# ==========================================================================
# P3-I4 上下位不合并
# ==========================================================================

@pytest.mark.parametrize(
    "pair",
    HIERARCHY_PAIRS,
    ids=[pair["id"] for pair in HIERARCHY_PAIRS],
)
def test_hierarchy_pair_not_merged(pair, monkeypatch):
    """上下位对判 broad/narrow 且 action=alert，绝不 allow 合并。"""
    other_id = f"{pair['id']}-right"
    monkeypatch.setattr(
        conflict_judge, "semantic_matches",
        lambda cand, other_list, *, threshold=0.8: [{"other_id": other_id, "score": 0.9}])
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: json.dumps({"relation": "narrow", "confidence": 0.9}))

    verdicts = conflict_judge.judge_relation(
        dict(pair["left"]), [dict(pair["right"], id=other_id)])

    assert len(verdicts) == 1
    verdict = verdicts[0]
    assert verdict.other_id == other_id
    assert verdict.relation in {"broad", "narrow"}, pair["id"]
    assert verdict.action == "alert", pair["id"]


# ==========================================================================
# 附加：标注集 P3 指标（Gate 2）
# ==========================================================================

def _expected_relation(pair: dict) -> str:
    """取标注结论中注入 LLM 的关系（缺省按类别给保守值）。"""
    expected = pair.get("expected") or {}
    kind = pair.get("kind")
    if kind in MERGE_KINDS:
        return expected.get("relation", "exact_match")
    if kind == "hierarchy":
        return (expected.get("relation_any") or ["narrow"])[0]
    return expected.get("relation", "independent")


def test_p3_annotation_metrics(monkeypatch):
    """全量标注集：precision ≥90%、recall ≥80%、误合并率 ≤2%。

    离线确定性口径：语义候选由打桩提供，LLM 结论注入标注集结论，
    验证判定输出到指标的聚合链路；LLM/embedding 真实质量另由门控冒烟测量。
    """
    verdict_relations: dict[str, str] = {}
    for pair in load_pairs():
        other_id = f"{pair['id']}-right"
        injected_relation = _expected_relation(pair)
        monkeypatch.setattr(
            conflict_judge, "semantic_matches",
            lambda cand, other_list, *, threshold=0.8: [{"other_id": other_id, "score": 0.9}])
        monkeypatch.setattr(
            conflict_judge, "_call_llm",
            lambda prompt, relation=injected_relation: json.dumps(
                {"relation": relation, "confidence": 0.9}))

        verdicts = conflict_judge.judge_relation(
            dict(pair["left"]), [dict(pair["right"], id=other_id)])
        matched = next((v for v in verdicts if v.other_id == other_id), None)
        assert matched is not None, f"{pair['id']} 未产出判定"
        verdict_relations[pair["id"]] = matched.relation

    merge_ids = {p["id"] for p in load_pairs() if p.get("kind") in MERGE_KINDS}
    negative_ids = {p["id"] for p in load_pairs() if p.get("kind") in NEGATIVE_KINDS}
    predicted_merge = {pid for pid, relation in verdict_relations.items() if relation == "exact_match"}
    true_merge = predicted_merge & merge_ids
    wrong_merge = predicted_merge & negative_ids

    precision = len(true_merge) / len(predicted_merge) if predicted_merge else 0.0
    recall = len(true_merge) / len(merge_ids) if merge_ids else 0.0
    false_merge_rate = len(wrong_merge) / len(negative_ids) if negative_ids else 0.0

    assert precision >= 0.90, f"P3 precision={precision:.2%} < 90%"
    assert recall >= 0.80, f"P3 recall={recall:.2%} < 80%"
    assert false_merge_rate <= 0.02, f"误合并率={false_merge_rate:.2%} > 2%"


# ==========================================================================
# 真实模型输出形态鲁棒性（代码块/前后说明/中文关系标签）
# ==========================================================================

_LLM_CANDIDATE = {
    "asset_id": "candidate", "asset_type": "term", "title": "订单状态",
    "content": "订单支付状态", "scope": {"source_ids": ["src-a"]},
}
_LLM_OTHER = {
    "asset_id": "other", "asset_type": "term", "title": "订单状态",
    "content": "物流状态", "scope": {"source_ids": ["src-a"]},
}


@pytest.mark.parametrize(
    "raw",
    [
        '```json\n{"verdicts":[{"other_id":"other","relation":"exact_match","confidence":0.9}]}\n```',
        '判定如下：```\n{"verdicts":[{"other_id":"other","relation":"exact_match","confidence":0.9}]}\n``` 请复核',
        '结果：{"verdicts":[{"other_id":"other","relation":"exact_match","confidence":0.9}]} 以上',
        '{"verdicts":[{"other_id":"other","relation":"相同","confidence":0.9}]}',
    ],
)
def test_llm_fenced_or_prose_output_is_parsed(monkeypatch, raw):
    """真实模型常见的 ```json 包裹/前后说明/中文标签不得导致整批降级 alert。"""
    monkeypatch.setattr(conflict_judge, "semantic_matches", lambda *args, **kwargs: [])
    monkeypatch.setattr(conflict_judge, "_call_llm", lambda prompt: raw)
    verdicts = conflict_judge.judge_relation(_LLM_CANDIDATE, [_LLM_OTHER])
    assert [(v.other_id, v.relation, v.action) for v in verdicts] == [
        ("other", "exact_match", "allow")
    ]


def test_unparseable_llm_output_degrades_to_alert(monkeypatch):
    """完全非 JSON 的响应仍按契约降级 alert（宁保守）。"""
    monkeypatch.setattr(conflict_judge, "semantic_matches", lambda *args, **kwargs: [])
    monkeypatch.setattr(conflict_judge, "_call_llm", lambda prompt: "抱歉，我无法判断")
    verdicts = conflict_judge.judge_relation(_LLM_CANDIDATE, [_LLM_OTHER])
    assert verdicts and all(v.action == "alert" for v in verdicts)


# ==========================================================================
# 动作分层：判「不同」是否需要人拍板由名字是否撞档决定，不是由相似度决定
# ==========================================================================

@pytest.mark.parametrize(
    ("tier", "confidence", "expected_action"),
    [
        ("semantic", 0.5, "allow"),   # 名字未撞，判不同=结论，低置信也放行留档
        ("semantic", 0.95, "allow"),  # 高置信判不同
        ("exact", 0.5, "alert"),      # 同名 + 语义拿不准 = 真歧义，留审
        ("fuzzy", 0.5, "alert"),      # 同上
        ("exact", 0.95, "allow"),     # 高置信判不同放行；「新建」入口由 decide_create 按档收口
    ],
)
def test_verdict_action_layered_by_name_collision(tier, confidence, expected_action):
    """语义档判「不同」→ allow 留档不拦评审；名字撞档低置信 → alert 留审。"""
    verdict = conflict_judge._verdict_from_relation(
        "other", tier,
        relation="independent", confidence=confidence, reason="判定依据", evidence="uncertain",
    )
    assert verdict.action == expected_action


@pytest.mark.parametrize(
    ("tier", "confidence", "expected"),
    [
        ("exact", 0.95, "BLOCKED"),   # 名字撞档判不同：409 面板而非裸 400（S2 收口在决策入口）
        ("fuzzy", 0.5, "BLOCKED"),    # 同上，低置信
        ("semantic", 0.5, "CREATED"), # 名字未撞判不同 = 结论
    ],
)
def test_decide_create_gates_name_collision_independent(tier, confidence, expected):
    """「新建」入口对名字撞档的判不同无论置信 BLOCKED；语义档放行。"""
    verdict = conflict_judge._verdict_from_relation(
        "other", tier,
        relation="independent", confidence=confidence, reason="判定依据", evidence="uncertain",
    )
    decision = conflict_judge.decide_create([verdict], "auto")
    assert decision.name == expected


def test_semantic_distinct_verdict_not_in_alignment_suggestion(monkeypatch):
    """语义档判「不同」的候选不产出对齐建议（不再强迫人盖章），判定随 conflict_verdicts 留档。

    场景取自评审实例：候选「供应商商务电话」vs 既有「供应商联系人手机号」——
    名字未撞（语义档命中），判定器结论是不同主体不同列。
    """
    from dataswarm.knowledge.engine.knowledge import schema_enrichment

    candidate = {
        "asset_id": "candidate", "asset_type": "term", "title": "供应商商务电话",
        "content": "供应商的商务联系电话号码", "scope": {"source_ids": ["src-a"]},
    }
    other = {
        "asset_id": "other", "asset_type": "term", "title": "供应商联系人手机号",
        "content": "供应商联系人的手机号", "scope": {"source_ids": ["src-a"]},
    }
    monkeypatch.setattr(
        conflict_judge, "semantic_matches",
        lambda *args, **kwargs: [{"other_id": "other"}],
    )
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: '{"verdicts":[{"other_id":"other","relation":"independent","confidence":0.5,'
                       '"reason":"候选是商务电话，对方是手机号，不同主体不同列"}]}',
    )
    verdicts = conflict_judge.judge_relation(candidate, [other])
    assert [(v.relation, v.action) for v in verdicts] == [("independent", "allow")]
    assert schema_enrichment._alignment_suggestion(verdicts) == []
    # _verdicts_payload 增加 asset 入参（judged_revision=判定时资产 revision，设计 §4-L1）
    assert [item["degraded"] for item in schema_enrichment._verdicts_payload(candidate, verdicts)] == [False]


def test_instance_evidence_layered_by_tier(monkeypatch):
    """实例证据 different 的动作分层：exact 档真同名异义留审（拆分建议）；
    fuzzy/semantic 档名字本就不同，实例证据把「不同」钉实 → allow 留档不拦评审。

    回归背景：限定名前缀（src-x.orders.payment_date vs payment_method）的
    fuzzy 巧合命中曾被渲染成「同名异义」拦截（名字并不相同，判定文案与
    拦截动作双错）。
    """
    candidate = {
        "asset_id": "candidate", "asset_type": "term", "title": "采购订单付款日期",
        "content": "采购订单的付款日期", "scope": {"source_ids": ["src-a"]},
        "source": {"schema": {"table": "purchase_orders", "column": "payment_date", "column_type": "DATE"}},
    }
    other = {
        "asset_id": "other", "asset_type": "term", "title": "采购订单付款方式",
        "content": "采购订单的付款方式", "scope": {"source_ids": ["src-a"]},
        "source": {"schema": {"table": "purchase_orders", "column": "payment_method", "column_type": "VARCHAR"}},
    }
    monkeypatch.setattr(conflict_judge, "semantic_matches", lambda *args, **kwargs: [])
    verdicts = conflict_judge.judge_relation(candidate, [other])
    assert [(v.relation, v.action) for v in verdicts] == [("independent", "allow")]
    assert "实例证据不同" in verdicts[0].reason

    exact_other = dict(other, title="采购订单付款日期")  # 真同名：exact 档
    verdicts_exact = conflict_judge.judge_relation(candidate, [exact_other])
    assert [(v.relation, v.action) for v in verdicts_exact] == [("independent", "alert")]
    assert "同名异义" in verdicts_exact[0].reason
