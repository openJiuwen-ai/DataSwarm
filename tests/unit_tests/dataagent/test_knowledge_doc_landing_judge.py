# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""L1「落库即判定」机制的确定性先红用例（A11/A1b/A6/A8/A2·A3 机制面）。

设计文档：``knowledge-document-upload-ambiguity-design.md`` §4-L1（候选落库即判定
一次、判定明细与对齐建议随候选落库、缓存记录判定时的候选版本、编辑即失效重判、
原因对评审可见、发布复用缓存）、§5「文档通道的 P1 判定证据」（终审输入必须携带
定义、别名、证据引句与段落上下文）、§7 验收 A11（判定输入契约）/ A1b（保底档：
新候选被判定兜住）/ A6（终审幂等与编辑失效）/ A8（证据完整性）/ A2·A3
（评审可见与不静默合并的机制面）。

当前实现（先红原因，已核实）：判定只在发布时跑（``publication.publish_authority_asset``
→ ``conflict_judge.evaluate``），``documents.extract_candidates`` 落库不触发判定；
``conflict_judge._semantic_text`` / ``_describe_asset`` 只消费名称+定义+scope 引用+
表.列，不吃 ``evidence_quote`` / 文档上下文；``source.conflict_verdicts`` 缓存无版本
标记，``store.update_candidate`` 内容编辑时直接 pop 且无重判。因此 A11 / A1b /
A6 前两段 / A2·A3 以 AssertionError 变红；A8 与 A6 第三段今日已绿（防回归锁：
source 合并语义不吞证据字段、新鲜缓存发布复用不触发第二次终审）。

本文件钉定的契约形态（实现落地时须对齐，或与本文件同步调整）：
- 判定输入：终审 prompt 须含证据引句原文与所在证据段落的上下文（引句是文档候选
  的「实例证据等价物」，主体限定词只存在于引句中）；
- 落库即判定：``extract_candidates`` 落库的候选 ``source`` 带判定明细
  （``conflict_verdicts``）与 alert/block 评审建议（``alignment_suggestion``）；
- 缓存版本：每条判定明细携带 ``judged_revision``（判定执行时的候选 revision）；
  内容编辑保存后重判并追上新 revision；发布路径 ``_cached_verdicts`` 校验
  ``judged_revision`` 与当前 revision 一致——失配即重跑 ``conflict_judge.evaluate``，
  一致则直接复用（每个内容版本恰好一次 LLM 终审）；
- 判定语义质量（限定词是否被真实模型点名、关系档位是否正确）归评测轨道，
  本文件只锁机制链（判定发生、缓存落库、评审投影、失效重判）。
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.knowledge import (
    conflict_judge,
    documents,
    landing,
    publication,
    review_projection,
    store,
)
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    prepare_metadata_db,
    seed_candidate,
    seed_document,
    seed_terms,
)


@pytest.fixture()
def metadata_env(monkeypatch, tmp_path):
    """tmp 元库 + workspace 桩 + glossary 缓存复位（契约见 fixtures/knowledge_fixture）。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    return tmp_path


class _TypedStub:
    """``generate_typed`` 返回桩：``model_dump`` 直接给出资产清单（绕过 pydantic 校验）。"""

    def __init__(self, assets: list[dict[str, Any]]) -> None:
        self._assets = assets

    def model_dump(self) -> dict[str, Any]:
        return {"assets": self._assets}


class FakeProvider:
    """固定资产清单的抽取 provider 桩（蒸馏结果与 prompt 无关；判定桩另行注入）。"""

    def __init__(self, assets: list[dict[str, Any]]) -> None:
        self._assets = assets

    def generate_typed(self, _prompt: str, schema: object, **_kwargs: Any) -> _TypedStub:
        return _TypedStub(self._assets)


def _extracted_asset(title: str, content: str, quote: str) -> dict[str, Any]:
    """构造一条 term 资产输出（FakeProvider → ``_save_candidates`` 的输入形态）。"""
    return {
        "asset_type": "term",
        "title": title,
        "content": content,
        "scope": {},
        "payload": {},
        "evidence_index": 0,
        "evidence_quote": quote,
        "evidence_start": -1,
        "evidence_end": -1,
        "confidence": 0.9,
    }


def _echo_judge_llm(relation: str, reason: str, confidence: float = 0.9) -> tuple[list[str], Callable[[str], str]]:
    """打桩 ``conflict_judge._call_llm``：捕获 prompt，对 prompt 内全部待判条目回放同一条判定。

    回放按 prompt 的 ``others[*].other_id`` 对齐（与 ``_parse_llm_verdicts`` 的多选
    契约一致），保证确定性（零网络）且与终审的实际调用粒度无关。

    Returns:
        ``(prompts, fake)``——捕获到的 prompt 列表与可注入 monkeypatch 的桩函数。
    """
    prompts: list[str] = []

    def fake_call_llm(prompt: str) -> str:
        prompts.append(prompt)
        other_ids: list[str] = []
        try:
            payload = json.loads(prompt)
            others = payload.get("others")
            if isinstance(others, list):
                other_ids = [
                    str(item.get("other_id"))
                    for item in others
                    if isinstance(item, dict) and item.get("other_id")
                ]
        except (TypeError, ValueError):
            other_ids = []
        if other_ids:
            verdicts = [
                {"other_id": other_id, "relation": relation, "confidence": confidence, "reason": reason}
                for other_id in other_ids
            ]
            return json.dumps({"verdicts": verdicts}, ensure_ascii=False)
        # prompt 形态漂移时退单条判定（单待判条目时仍可被既有解析器消费）
        return json.dumps({"relation": relation, "confidence": confidence, "reason": reason}, ensure_ascii=False)

    return prompts, fake_call_llm


def _verdict_entry(
    other_id: str,
    *,
    reason: str,
    judged_revision: int,
    relation: str = "conflict",
    action: str = "block",
) -> dict[str, Any]:
    """构造 ``source.conflict_verdicts`` 缓存条目（L1 契约形态：七字段 + ``judged_revision``）。

    ``judged_revision`` 是缓存版本标记——判定执行时的候选 revision，发布路径据此
    识别过期缓存（设计 §4-L1「缓存与编辑失效」）。今日实现写入的缓存无该标记，
    正是 A6 先红的根源。
    """
    return {
        "other_id": other_id,
        "tier": "exact",
        "relation": relation,
        "confidence": 0.9,
        "action": action,
        "reason": reason,
        "degraded": False,
        "judged_revision": judged_revision,
    }


#: A11/A1b/A8 共用文档：引句含主体限定词「财务部」，同段落其余文本是出处上下文
_REV_TEXT = "财务部报的营收按会计准则只算实际到账，不含未回款合同金额。"
_REV_QUOTE = "财务部报的营收按会计准则只算实际到账"
_REV_CONTEXT = "不含未回款合同金额"
#: 抽取出的定义已被清洗为不含限定词（A11 失败样例的输入形态）
_REV_CONTENT = "企业在本期间内已确认的营业收入合计"


def _seed_rev_document() -> dict[str, Any]:
    """预置「财务部营收口径」文档（整段一条证据 → 单批次确定性抽取）。"""
    return seed_document(text=_REV_TEXT, evidence=[{"text": _REV_TEXT}])


def _seed_rev_term() -> dict[str, Any]:
    """预置既有术语「营收」（合同口径）——落库判定/终审的比对对象。"""
    [term] = seed_terms([{"name": "营收", "definition": "按合同签订金额合计的口径", "source": "manual"}])
    return term


def _quote_source(evidence: dict[str, Any]) -> dict[str, Any]:
    """把 seed_document 的证据契约收敛为「引句 sub-span」形态（候选 source 用）。"""
    start = _REV_TEXT.find(_REV_QUOTE)
    assert start >= 0
    return {
        **evidence,
        "evidence_span": {"start": start, "end": start + len(_REV_QUOTE)},
        "evidence_quote": _REV_QUOTE,
    }


def test_a11_judge_input_carries_evidence_quote_and_paragraph_context(metadata_env, monkeypatch):
    """A11 判定输入契约：引句含主体限定词而定义已被清洗时，终审输入仍携带引句与段落上下文。

    设计 §5「文档通道的 P1 判定证据」：引句是文档候选的「实例证据等价物」，主体
    限定词（「财务部」）只存在于引句中——不进判定输入则该信息在抽取清洗后永久
    丢失（引句不进判定输入即视为契约违约）。今日 ``_describe_asset`` /
    ``_semantic_text`` 只吃名称+定义+scope 引用+表.列，终审 prompt 里没有引句 →
    本条先红。
    """
    evidence = _seed_rev_document()
    _peer = _seed_rev_term()
    candidate = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收",
            "content": _REV_CONTENT,
            "scope": {},
            "source": _quote_source(evidence),
        }
    )
    prompts, fake_llm = _echo_judge_llm("conflict", "同名冲突：财务部引句口径与既有术语互斥")
    monkeypatch.setattr(conflict_judge, "_call_llm", fake_llm)

    conflict_judge.evaluate(candidate)

    assert prompts, "同名候选 vs 既有术语必须进入 LLM 终审（exact 档命中、实例证据 uncertain）"
    combined = "\n".join(prompts)
    assert _REV_QUOTE in combined, (
        "终审输入未携带证据引句原文（A11 判定输入契约）：判定器无法从引句还原主体归属"
    )
    assert _REV_CONTEXT in combined, "终审输入未携带证据所在段落的上下文（出处上下文）"


def test_judge_prompt_forbids_quoting_definitions(metadata_env, monkeypatch):
    """判定说明要求：终审 prompt 要求 reason 不引用/复述条目的定义原文。

    判定原因把两份定义原文都引用一遍会与评审选项重复（评审选项本就展示定义）。
    prompt 层修正：直接陈述判定关系与依据（名称/证据/范围等）。解析逻辑不动，
    以单测断言 prompt 文案包含该指令为准（离线环境不跑 real-llm 门控测试）。
    """
    _peer = _seed_rev_term()
    candidate = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收",
            "content": _REV_CONTENT,
            "scope": {},
            "source": {},
        }
    )
    prompts, fake_llm = _echo_judge_llm("conflict", "同名冲突：财务部引句口径与既有术语互斥")
    monkeypatch.setattr(conflict_judge, "_call_llm", fake_llm)

    conflict_judge.evaluate(candidate)

    assert prompts, "同名候选 vs 既有术语必须进入 LLM 终审（exact 档命中、实例证据 uncertain）"
    instruction = "不要引用或复述条目的定义原文"
    assert any(instruction in prompt for prompt in prompts), (
        "终审 prompt（output_schema 的 reason 说明）须携带「不引用/复述定义原文」指令"
    )
    assert instruction in conflict_judge._LLM_SYSTEM_PROMPT, "系统提示的 reason 要求同步同款指令"


def test_a1b_extraction_lands_verdicts_into_candidate_source(metadata_env, monkeypatch):
    """A1b 保底档：文档候选抽取落库即判定，结果随候选缓存、原因对评审可见。

    设计 §4-L1：L0 未命中的新候选被 L1 兜住——落库后立即执行一次判定（沿用
    ``conflict_judge`` 三档流水线），判定明细与对齐建议进入候选来源元数据，
    人工发布路径直接复用该缓存（每个内容版本恰好一次 LLM 终审）。今日抽取链
    只写证据契约、不触发判定 → 本条先红（抽取本身与证据锚定为既有正确行为，
    先行断言锚定链路）。
    """
    evidence = _seed_rev_document()
    peer = _seed_rev_term()
    _prompts, fake_llm = _echo_judge_llm("conflict", "同名冲突：财务部引句口径与既有术语互斥")
    monkeypatch.setattr(conflict_judge, "_call_llm", fake_llm)

    result = documents.extract_candidates(
        evidence["document_version_id"],
        provider=FakeProvider([_extracted_asset("营收", _REV_CONTENT, _REV_QUOTE)]),
    )
    # 抽取链锚定（绿）：候选落库、证据契约完整
    assert [item["title"] for item in result["candidates"]] == ["营收"]
    source = store.get_asset(result["candidates"][0]["asset_id"])["source"]
    assert source["evidence_quote"] == _REV_QUOTE
    # 落库即判定（红）：判定已跑过且随候选缓存
    verdicts = source.get("conflict_verdicts")
    assert isinstance(verdicts, list) and verdicts, (
        "落库即判定：文档候选落库后应立即执行一次判定并随 source 缓存（设计 §4-L1），"
        "当前抽取落库不触发判定"
    )
    assert verdicts[0]["other_id"] == peer["term_id"], "判定对象应含既有权威术语"
    # 评审可见原因（红）：对齐建议随 source 落库
    suggestion = source.get("alignment_suggestion")
    assert isinstance(suggestion, list) and suggestion, "判定原因应随 alignment_suggestion 落库供评审界面呈现"
    assert suggestion[0]["action"] in {"alert", "block"}
    assert "财务部" in str(suggestion[0].get("reason") or ""), "评审原因须点名引句限定词"


def test_a6_edit_invalidates_verdict_cache_and_publish_rejects_stale(metadata_env, monkeypatch):
    """A6 终审幂等与编辑失效：编辑即重判、发布拒用过期缓存、新鲜缓存直接复用。

    设计 §4-L1「缓存与编辑失效」与 §7-A6：判定缓存记录判定时的候选版本
    （``judged_revision``）；内容编辑保存后重判并追上新版本（评审原因同步刷新）；
    发布前校验缓存版本与当前版本一致——失配重跑 ``conflict_judge.evaluate``，
    一致直接复用（每个内容版本恰好一次 LLM 终审）。前两段今日红（缓存无版本
    标记、编辑直接清空且无重判、发布不校验版本）；第三段今日已绿（缓存复用
    既有路径），锁定幂等不被回归。
    """
    evidence = _seed_rev_document()
    peer = _seed_rev_term()

    # ---- 段 1（红）：内容编辑保存后重判，缓存追上编辑后 revision ----
    landed = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收",
            "content": _REV_CONTENT,
            "scope": {},
            "source": {
                **evidence,
                "conflict_verdicts": [
                    _verdict_entry(peer["term_id"], reason="落库判定：同名口径冲突", judged_revision=1)
                ],
            },
        }
    )
    _prompts, fake_llm = _echo_judge_llm("conflict", "重判：财务部引句口径与既有术语冲突")
    monkeypatch.setattr(conflict_judge, "_call_llm", fake_llm)
    store.update_candidate(landed["asset_id"], {"content": "企业在本期间内实际收到的营业收入合计"})
    edited = store.get_asset(landed["asset_id"])
    assert edited["revision"] > landed["revision"], "内容编辑须推进 revision"
    refreshed = (edited["source"] or {}).get("conflict_verdicts")
    assert isinstance(refreshed, list) and refreshed, (
        "编辑保存后应重新判定并保留缓存（设计 §4-L1「保存后重新判定，评审界面的"
        "判定原因同步刷新」），当前编辑直接清空 conflict_verdicts 且无重判"
    )
    assert all(entry.get("judged_revision") == edited["revision"] for entry in refreshed), (
        "重判后的缓存须携带 judged_revision 并追上编辑后 revision（缓存版本契约）"
    )

    # ---- 段 2（红）：发布拒用「缓存落后于内容」的残态 ----
    judged_ids: list[str] = []
    real_evaluate = conflict_judge.evaluate

    def counting_evaluate(asset: dict[str, Any]) -> list[Any]:
        judged_ids.append(str(asset.get("asset_id") or ""))
        return real_evaluate(asset)

    monkeypatch.setattr(conflict_judge, "evaluate", counting_evaluate)
    stale = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收台账口径",
            "content": "按台账记录的营收口径",
            "scope": {},
            "source": {
                **evidence,
                "conflict_verdicts": [
                    _verdict_entry(peer["term_id"], reason="落库判定：同名口径冲突", judged_revision=1)
                ],
            },
        }
    )
    # 内容前进（今日 pop 缓存；机制落地后重判刷新 judged_revision）
    store.update_candidate(stale["asset_id"], {"content": "按台账与回款记录核对的营收口径"})
    # 缓存残态：旧版本判定（judged_revision=1）回到内容已前进的候选上
    # （模拟旧机制写入/数据回填——发布门禁必须识别并拒用，而非复用）
    store.update_candidate(
        stale["asset_id"],
        {
            "source": {
                "conflict_verdicts": [
                    _verdict_entry(peer["term_id"], reason="旧版本判定：同名口径冲突", judged_revision=1)
                ],
                "alignment_decision": "create_new_term",
            }
        },
    )
    publication.publish_authority_asset(store.get_asset(stale["asset_id"]))
    assert stale["asset_id"] in judged_ids, (
        "judged_revision(1) 与当前 revision 失配的缓存不得被发布复用，应重跑 "
        "conflict_judge.evaluate 后再走发布门禁（设计 §4-L1）"
    )

    # ---- 段 3（绿，防回归锁）：新鲜缓存发布复用，不触发第二次终审 ----
    fresh = seed_candidate(
        {
            "asset_type": "term",
            "title": "毛利",
            "content": "营业收入减去营业成本的余额",
            "scope": {},
            "source": {
                **evidence,
                "alignment_decision": "create_new_term",
                "conflict_verdicts": [
                    _verdict_entry(
                        peer["term_id"],
                        reason="落库判定：语义独立",
                        relation="independent",
                        action="allow",
                        judged_revision=1,
                    )
                ],
            },
        }
    )
    publication.publish_authority_asset(store.get_asset(fresh["asset_id"]))
    assert fresh["asset_id"] not in judged_ids, (
        "judged_revision 与当前 revision 一致的缓存发布时应直接复用，"
        "不得触发第二次终审（每个内容版本恰好一次 LLM 终审）"
    )


def test_a8_verdict_write_preserves_document_evidence_contract(metadata_env):
    """A8 证据完整性：判定写回 source 不吞证据链字段（今日绿，防回归锁）。

    设计 §7-A8：判定/对齐/别名提案的每个动作不得覆盖或丢弃原始证据链（文档
    版本+引句+位置）。本条手工模拟 L1 判定写入路径（``update_candidate`` 合并
    source 写入 conflict_verdicts + alignment_suggestion）：文档候选的证据契约
    须原样保留。今日合并语义正确 → 收绿锁定：L1 落地后经同一路径写缓存，
    不得回退成整体替换（否则发布门禁才报错且不指根因）。
    """
    evidence = _seed_rev_document()
    asset = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收",
            "content": _REV_CONTENT,
            "scope": {},
            "source": _quote_source(evidence),
        }
    )
    # 证据锚定（绿锚）：span 指回原文且逐字命中（与发布门禁同款校验）
    span = asset["source"]["evidence_span"]
    assert _REV_TEXT[span["start"] : span["end"]] == asset["source"]["evidence_quote"]

    verdict = _verdict_entry("term-phantom", reason="判定：同名口径冲突", judged_revision=1)
    suggestion = {key: value for key, value in verdict.items() if key != "judged_revision"}
    updated = store.update_candidate(
        asset["asset_id"],
        {"source": {"conflict_verdicts": [verdict], "alignment_suggestion": [suggestion]}},
    )
    merged = updated["source"]
    for key in ("document_id", "document_version_id", "evidence_id"):
        assert merged[key] == evidence[key], f"判定写入后证据字段 {key} 被覆盖"
    assert merged["evidence_span"] == asset["source"]["evidence_span"], "判定写入后 evidence_span 被覆盖"
    assert merged["evidence_quote"] == asset["source"]["evidence_quote"], "判定写入后 evidence_quote 被覆盖"
    assert merged["conflict_verdicts"] == [verdict]
    assert merged["alignment_suggestion"] == [suggestion]


def test_a2a3_same_name_dual_caliber_reason_visible_in_review(metadata_env, monkeypatch):
    """A2/A3 机制面：同名不同义双口径候选落库判定后，原因经评审投影可见。

    设计 §7-A2/A3（语义质量归评测轨道，本条只锁机制链）：两份文档分别以
    「市场部」「会员中心」限定词定义同名「新用户销售额」，后落库者经 L1 判定
    产生对齐建议（alert/block 留评审、不静默合并），评审视图
    ``review_projection.alignment_view`` 投影出对方名称与原因；``store.conflicts`` 同名门禁
    （既有行为，绿）继续兜底。今日抽取落库不触发判定 → 视图为空 → 本条先红。
    """
    text_a = "市场部报的新用户销售额按首次下单并完成支付口径统计。"
    text_b = "会员中心报的新用户销售额按当日新注册用户口径统计。"
    doc_a = seed_document(text=text_a, evidence=[{"text": text_a}])
    doc_b = seed_document(text=text_b, evidence=[{"text": text_b}])
    _prompts, fake_llm = _echo_judge_llm(
        "conflict", "同名不同义：引句限定词分别为市场部与会员中心，口径互斥"
    )
    monkeypatch.setattr(conflict_judge, "_call_llm", fake_llm)

    documents.extract_candidates(
        doc_a["document_version_id"],
        provider=FakeProvider([_extracted_asset("新用户销售额", "首次下单并完成支付的用户销售额", text_a)]),
    )
    second = documents.extract_candidates(
        doc_b["document_version_id"],
        provider=FakeProvider([_extracted_asset("新用户销售额", "当日新注册用户的销售额", text_b)]),
    )
    row_b = store.get_asset(second["candidates"][0]["asset_id"])

    # 同名门禁（既有行为，绿锚）：同名不同内容必须进 conflicts（不静默合并的兜底）
    assert store.conflicts(row_b), "同名不同义候选必须进同名门禁"

    # 落库判定 → 对齐建议（红：今日抽取落库不判定）
    suggestion = (row_b["source"] or {}).get("alignment_suggestion")
    assert isinstance(suggestion, list) and suggestion, (
        "落库即判定：同名不同义候选须在落库时产出对齐建议留评审（设计 §7-A2/A3），"
        "当前抽取落库不触发判定"
    )

    # 评审投影（红：无建议则视图为空）：对方名称解析、原因可读
    view = review_projection.alignment_view(row_b)
    assert view, "评审视图应投影落库判定的对齐建议"
    assert view[0]["other_name"] == "新用户销售额", "other_name 须解析为同名候选的标题"
    assert view[0]["relation"] == "conflict" and view[0]["action"] == "block"
    assert "市场部" in view[0]["reason"] and "会员中心" in view[0]["reason"], (
        "评审原因须保留判定依据（双限定词），投影不得吞掉"
    )
    assert view[0]["alignable"] is False, "对方是无权威投影的候选：可读但不可对齐"


# ==========================================================================
# 编辑重判的执行位置：判定重跑（同步 LLM）在进程锁外（update_candidate 拆层）
# ==========================================================================

def test_a6_edit_rejudge_runs_outside_process_lock(metadata_env, monkeypatch):
    """编辑重判在进程锁外执行：同步 LLM 判定不得持有全进程知识写锁。

    ``store.update_candidate`` 的进程锁（``lifecycle.serialized``）只护库写层
    （校验 + UPDATE + 事件 + commit）；判定重跑（``landing.refresh_verdicts``，
    同步 LLM 最长 180s+）若在锁内执行会阻塞全进程知识写操作。锁外的并发安全由
    既有机制收敛：判定缓存 ``judged_revision`` 版本校验（发布路径 ``_cached_verdicts``
    失配重跑）+ ``merge_candidate_source`` 的 revision CAS（并发双刷新幂等）。
    断言两件事：refresh 仍按条件触发（内容变更 + 既有缓存 + term）；refresh 执行
    期间进程锁可被其他线程获取（锁已释放）。
    """
    import threading

    from dataswarm.knowledge.engine.knowledge import lifecycle

    evidence = _seed_rev_document()
    peer = _seed_rev_term()
    landed = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收",
            "content": _REV_CONTENT,
            "scope": {},
            "source": {
                **evidence,
                "conflict_verdicts": [
                    _verdict_entry(peer["term_id"], reason="落库判定：同名口径冲突", judged_revision=1)
                ],
            },
        }
    )
    lock_free: list[bool] = []
    real_refresh = landing.refresh_verdicts

    def probing_refresh(asset: dict[str, Any]) -> dict[str, Any] | None:
        """另起线程试探进程锁：update_candidate 若仍持锁，acquire 必超时。"""

        def probe() -> None:
            acquired = lifecycle.LOCK.acquire(timeout=0.5)
            if acquired:
                lifecycle.LOCK.release()
            lock_free.append(acquired)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()
        return real_refresh(asset)

    monkeypatch.setattr(landing, "refresh_verdicts", probing_refresh)
    store.update_candidate(landed["asset_id"], {"content": "企业在本期间内实际收到的营业收入合计"})

    assert lock_free == [True], "编辑重判必须在进程锁外执行（锁内同步 LLM 阻塞全进程知识写）"
    edited = store.get_asset(landed["asset_id"])
    refreshed = (edited["source"] or {}).get("conflict_verdicts")
    assert isinstance(refreshed, list) and refreshed, (
        "锁外重判不改变既有契约：缓存写回且 judged_revision 追上编辑后 revision"
    )
    assert all(entry.get("judged_revision") == edited["revision"] for entry in refreshed)


def test_a6_rejudge_conditions_content_change_and_term_only(metadata_env, monkeypatch):
    """编辑重判的触发条件（防过度触发）：内容变更 + 既有判定缓存 + term 候选。

    仅补评审字段（clarify_done / alignment_decision 等）不重判；rule/mapping 不进
    判定管道（与落库判定 landing.judge_landed 同门）；无既有缓存不重判（发布路径
    ``_cached_verdicts`` 缓存缺失时自会重跑 evaluate）。拆层重构后条件契约不变。
    """
    evidence = _seed_rev_document()
    peer = _seed_rev_term()
    landed = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收",
            "content": _REV_CONTENT,
            "scope": {},
            "source": {
                **evidence,
                "conflict_verdicts": [
                    _verdict_entry(peer["term_id"], reason="落库判定：同名口径冲突", judged_revision=1)
                ],
            },
        }
    )
    rule = seed_candidate(
        {
            "asset_type": "rule",
            "title": "营收统计规则",
            "content": "营收按自然月汇总",
            "scope": {"workspace_wide": True},
            "source": {"conflict_verdicts": [
                _verdict_entry(peer["term_id"], reason="落库判定：同名口径冲突", judged_revision=1)
            ]},
        }
    )
    calls: list[str] = []

    def recording_refresh(asset: dict[str, Any]) -> dict[str, Any] | None:
        calls.append(str(asset.get("asset_id") or ""))
        return store.get_asset(str(asset.get("asset_id") or ""))

    monkeypatch.setattr(landing, "refresh_verdicts", recording_refresh)

    store.update_candidate(landed["asset_id"], {"source": {"clarify_done": True}})
    assert calls == [], "仅补评审字段的更新不触发重判"

    store.update_candidate(landed["asset_id"], {"content": "企业在本期间内实际收到的营业收入合计"})
    assert calls == [landed["asset_id"]], "内容变更触发恰一次重判"

    store.update_candidate(rule["asset_id"], {"content": "营收按自然周汇总"})
    assert calls == [landed["asset_id"]], "rule/mapping 候选不进判定管道（不重判）"


# ==========================================================================
# 概念组完整性：判定关联的空缓存作废（设计 §4-L1 时序缺口）
# ==========================================================================

def test_merge_candidate_source_none_deletes_key(metadata_env):
    """store.merge_candidate_source 的 None 删除语义（空缓存作废的机制面）。

    设计依据（概念组完整性 vs 每内容版本一次终审的平衡）：作废同伴的「已判定无
    命中」空缓存需要删键写路径；删除只认 ``None``——空列表仍是合法覆盖值（合法
    缓存形态），避免调用方误清。其余键保持合并语义，证据链字段不受删除动作影响。
    """
    asset = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收口径",
            "content": "空缓存候选",
            "scope": {},
            "source": {"conflict_verdicts": [], "alignment_suggestion": [], "evidence_quote": "原文引句"},
        }
    )
    cleared = store.merge_candidate_source(
        asset["asset_id"], {"conflict_verdicts": None, "alignment_suggestion": None}
    )
    assert cleared is not None
    source = cleared["source"]
    assert "conflict_verdicts" not in source, "值为 None 的 source 键被删除（作废语义）"
    assert "alignment_suggestion" not in source, "作废清空建议键，评审卡回到无信号"
    assert source["evidence_quote"] == "原文引句", "其余键保持合并语义（证据链不丢）"

    covered = store.merge_candidate_source(asset["asset_id"], {"conflict_verdicts": []})
    assert covered is not None and covered["source"]["conflict_verdicts"] == [], (
        "空列表是合法覆盖值（「已判定无命中」缓存），不清除——删除语义只认 None"
    )


def test_landing_invalidates_peer_empty_cache_on_later_conflict(metadata_env, monkeypatch):
    """后落库候选判定命中同伴时，作废同伴的空判定缓存；真实判定与 glossary 术语 id 不动。

    设计依据（概念组完整性 vs 每内容版本一次终审的平衡）：同伴先落库判定时无同伴
    → 空列表是「已判定无命中」的合法缓存；本候选后落库判定出同义重复，结果只落在
    自己 source 上——同伴的过期空缓存会让其评审卡无信号、发布复用空缓存看不见本
    候选，须作废（回到未判定态，发布时 ``_cached_verdicts`` 缺缓存重跑 evaluate 即
    可看到同伴）。作废只针对空缓存：真实判定（非空列表）与 glossary 术语 id
    （``store.get_asset`` 不命中）永不因他人判定被删——每内容版本恰好一次 LLM
    终审的契约不被并发落库打破。

    作废只清判定缓存（``conflict_verdicts``），不删建议键：同伴身上的
    ``alignment_suggestion`` 可能携带 L0 别名冲突建议（tier=alias，只存在于此
    通道，alias_proposals 无本体）——删除后信号永久丢失、发布时静默跳过冲突
    提案。重判写回走 ``_merged_suggestions``（未被新鲜判定覆盖的既有建议保留），
    保留不会造成旧档累积。
    """
    peer_empty = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收口径",
            "content": "先落库候选：判定时无同伴",
            "scope": {},
            "source": {
                "conflict_verdicts": [],
                "alignment_suggestion": [
                    {
                        "other_id": "term-glossary-alias",
                        "tier": "alias",
                        "relation": "close_match",
                        "confidence": 1.0,
                        "action": "alert",
                        "reason": "别名提案与既有术语冲突，须人工裁决归属",
                    }
                ],
                "evidence_quote": "原文引句",
            },
        }
    )
    peer_judged = seed_candidate(
        {
            "asset_type": "term",
            "title": "毛利口径",
            "content": "已有真实判定的候选",
            "scope": {},
            "source": {
                "conflict_verdicts": [_verdict_entry("term-phantom", reason="落库判定：语义独立", judged_revision=1)],
            },
        }
    )
    [term] = seed_terms([{"name": "既有权威术语", "definition": "glossary 术语：other_id 不在知识库", "source": "manual"}])
    current = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收口径（后落库）",
            "content": "后落库候选：判定命中两个同伴与一个术语",
            "scope": {},
            "source": {},
        }
    )
    verdicts = [
        conflict_judge.RelationVerdict(
            other_id=peer_empty["asset_id"],
            tier="exact",
            relation="conflict",
            confidence=0.9,
            action="block",
            reason="同名不同义：口径互斥",
        ),
        conflict_judge.RelationVerdict(
            other_id=peer_judged["asset_id"],
            tier="semantic",
            relation="independent",
            confidence=0.8,
            action="allow",
            reason="语义独立",
        ),
        conflict_judge.RelationVerdict(
            other_id=term["term_id"],
            tier="semantic",
            relation="close_match",
            confidence=0.7,
            action="alert",
            reason="与权威术语语义相近",
        ),
    ]
    monkeypatch.setattr(conflict_judge, "evaluate", lambda asset: verdicts)

    refreshed = landing.refresh_verdicts(store.get_asset(current["asset_id"]))

    assert refreshed is not None, "判定与作废主流程正常完成"
    mine = store.get_asset(current["asset_id"])["source"]
    assert mine["conflict_verdicts"], "本候选的判定缓存已写回"
    emptied = store.get_asset(peer_empty["asset_id"])["source"]
    assert "conflict_verdicts" not in emptied, "同伴空缓存须被作废（回到未判定态）"
    assert emptied["alignment_suggestion"] == [
        {
            "other_id": "term-glossary-alias",
            "tier": "alias",
            "relation": "close_match",
            "confidence": 1.0,
            "action": "alert",
            "reason": "别名提案与既有术语冲突，须人工裁决归属",
        }
    ], "作废只清判定缓存：L0 别名冲突建议保留（发布并入依赖此信号）"
    assert emptied["evidence_quote"] == "原文引句", "作废只删缓存键，其余 source 键不丢"
    judged = store.get_asset(peer_judged["asset_id"])["source"]
    assert judged["conflict_verdicts"] == [_verdict_entry("term-phantom", reason="落库判定：语义独立", judged_revision=1)], (
        "真实判定（非空列表）永不因他人判定被删（每内容版本一次终审）"
    )
    untouched = glossary_db.get_term(term["term_id"])
    assert untouched is not None and untouched["synonyms_list"] == [], "glossary 术语 id 不在知识库：不动"


def test_landing_peer_cache_invalidation_failure_does_not_break_main_flow(metadata_env, monkeypatch):
    """作废失败（CAS 失配 / 异常）静默跳过，不影响本候选的判定写回主流程。"""
    peer = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收口径",
            "content": "同伴候选：作废动作将失败",
            "scope": {},
            "source": {"conflict_verdicts": []},
        }
    )
    current = seed_candidate(
        {
            "asset_type": "term",
            "title": "营收口径（并发落库）",
            "content": "后落库候选",
            "scope": {},
            "source": {},
        }
    )
    real_merge = store.merge_candidate_source

    def failing_merge_for_peer(asset_id, fields, *, expected_revision=None):
        if asset_id == peer["asset_id"]:
            raise RuntimeError("simulated: 作废 CAS 失败/并发冲突")
        return real_merge(asset_id, fields, expected_revision=expected_revision)

    monkeypatch.setattr(store, "merge_candidate_source", failing_merge_for_peer)
    monkeypatch.setattr(
        conflict_judge,
        "evaluate",
        lambda asset: [
            conflict_judge.RelationVerdict(
                other_id=peer["asset_id"],
                tier="exact",
                relation="conflict",
                confidence=0.9,
                action="block",
                reason="同名不同义：口径互斥",
            )
        ],
    )

    refreshed = landing.refresh_verdicts(store.get_asset(current["asset_id"]))

    assert refreshed is not None, "作废失败不得影响本候选判定写回"
    assert store.get_asset(current["asset_id"])["source"]["conflict_verdicts"], "本候选缓存已写回"
    assert store.get_asset(peer["asset_id"])["source"]["conflict_verdicts"] == [], (
        "同伴缓存原样保留（作废失败静默跳过，下次判定/发布时再收敛）"
    )


def test_a1b_later_landing_invalidates_first_landed_empty_cache(metadata_env, monkeypatch):
    """A1b 时序缺口（端到端）：后落库候选判定出同义重复时，先落库候选的空缓存被作废。

    设计依据（概念组完整性 vs 每内容版本一次终审的平衡）：候选 A 先落库时无同伴
    → 空列表是「已判定无命中」的合法缓存；候选 B 后落库判定出与 A 同义重复，结果
    只写在 B 的 source 上——A 的过期空缓存会让其评审卡无信号、发布复用空缓存看
    不到 B。作废只针对空缓存（回到未判定态，发布时重跑 evaluate 可见同伴）；
    真实判定与 glossary 术语 id 永不因此删除。
    """
    text_a = "市场部报的新用户销售额按首次下单并完成支付口径统计。"
    text_b = "会员中心报的新用户销售额按当日新注册用户口径统计。"
    doc_a = seed_document(text=text_a, evidence=[{"text": text_a}])
    doc_b = seed_document(text=text_b, evidence=[{"text": text_b}])
    _prompts, fake_llm = _echo_judge_llm("conflict", "同名不同义：引句限定词分别为市场部与会员中心，口径互斥")
    monkeypatch.setattr(conflict_judge, "_call_llm", fake_llm)

    first = documents.extract_candidates(
        doc_a["document_version_id"],
        provider=FakeProvider([_extracted_asset("新用户销售额", "首次下单并完成支付的用户销售额", text_a)]),
    )
    asset_id_a = first["candidates"][0]["asset_id"]
    landed_a = store.get_asset(asset_id_a)
    assert landed_a["source"].get("conflict_verdicts") == [], "先落库无同伴：空列表是合法的已判定无命中缓存"

    second = documents.extract_candidates(
        doc_b["document_version_id"],
        provider=FakeProvider([_extracted_asset("新用户销售额", "当日新注册用户的销售额", text_b)]),
    )
    asset_id_b = second["candidates"][0]["asset_id"]
    verdicts_b = store.get_asset(asset_id_b)["source"]["conflict_verdicts"]
    assert any(entry["other_id"] == asset_id_a for entry in verdicts_b), "B 的判定须命中同伴候选 A"

    invalidated = store.get_asset(asset_id_a)
    assert "conflict_verdicts" not in invalidated["source"], "A 的空缓存须被作废（回到未判定态）"
    assert invalidated["source"].get("alignment_suggestion") == [], "作废只清判定缓存：建议键原样保留"
    assert invalidated["source"]["document_version_id"] == doc_a["document_version_id"], (
        "作废只删缓存键，证据链字段不丢"
    )
    assert store.get_asset(asset_id_b)["source"]["conflict_verdicts"], "B 自己的判定缓存不受作废影响"
