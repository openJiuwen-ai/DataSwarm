# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""L0「抽取时对齐」机制的先红用例（A1a/A1b/A2 前置/A5/A10 + 注入体积预算）。

设计文档：``knowledge-document-upload-ambiguity-design.md`` §4-L0（抽取 prompt
注入术语库摘要、按段落相似召回选材、体积预算截断标注、保留主体限定词）、L2
「别名提案的数据契约」（``source.alias_proposals``：别名文本 + 证据引句；与既有
术语名/别名冲突的提案不自动并入、转对齐建议进评审）、§5（文档通道的 P1 判定
证据——主体限定词不进判定输入即永久丢失）、§7 验收 A1a/A1b/A5/A10。

当前实现（先红原因，已核实）：``documents.extract_candidates`` 的 ``prompt_head``
只含抽取指令与输出 schema，不携带术语库，也没有相似召回注入、体积预算截断
标注、保留主体限定词的指令；``source.alias_proposals`` 与别名唯一性评审通道
不存在（全仓 grep 无 ``alias_proposals``）。因此注入/对齐/预算/限定词/唯一性
五条以 AssertionError 变红；A1b（空术语库兜底不拦路）与 A5（上传内容指纹
幂等 + 二次抽取不重复）锁既有正确行为，当前为绿（防回归）。

本文件钉定的契约形态（实现落地时须对齐，或与本文件同步调整）：
- 术语摘要注入：prompt 须含术语名称、一句话定义、别名与术语 id（模型据此引用）；
- 相似召回：注入清单按抽取段落的相关性选材（相关术语必须在场；排序不强求）；
- 注入上限旋钮为 env ``KNOWLEDGE_EXTRACT_TERM_INJECT_LIMIT``（注入术语条数），
  发生截断时 prompt 必须含「清单可能不全」类标注（漏网概念由 L1 兜底）；
- 保留主体限定词的指令在 prompt 中须可辨识（含「限定词」或「qualifier」字样），
  限定词保留在候选标题或 content（引句逐字保留仅是兜底）；
- ``FakeProvider`` 按 prompt 内容模拟遵循 L0 指令的模型（prompt 是模型唯一信息
  源）：对齐资产携带 ``aligned_term_id`` + ``alias_proposals``，落库投影为候选
  ``source`` 中对既有术语 id 的引用（``term:<id>`` 形态或等价）与
  ``source.alias_proposals``（每条含 ``alias`` 别名文本与 ``evidence_quote``
  证据引句，引句须能在原文命中）；
- 与既有术语名/别名冲突的提案经 ``source.alignment_suggestion``（既有评审通道）
  呈现，不并入术语库；采纳/拒绝的评审事件留痕属采纳/拒绝动作，不在本文件断言。
"""
from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any

import pytest

from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.knowledge import documents, store
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    prepare_metadata_db,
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
    """捕获 prompt 的抽取 provider 桩；responder 按 prompt 内容模拟 LLM 输出。

    L0 行为假设：prompt 是模型的唯一信息源——只有 prompt 携带的指令/摘要才会
    诱导对应输出（对齐引用、别名提案、保留限定词），否则按现状产出全新候选。
    """

    model = "fake-extract-model"

    def __init__(self, responder: Callable[[str], list[dict[str, Any]]]) -> None:
        self.prompts: list[str] = []
        self._responder = responder

    def generate_typed(self, prompt: str, schema: object, *, temperature: float = 0,
                       max_retries: int = 2) -> _TypedStub:
        self.prompts.append(prompt)
        return _TypedStub(self._responder(prompt))


def _term_asset(title: str, content: str, quote: str, **extra: Any) -> dict[str, Any]:
    """构造一条 term 资产输出（FakeProvider → ``_save_candidates`` 的输入形态）。"""
    return {
        "asset_type": "term",
        "title": title,
        "content": content,
        "evidence_index": 0,
        "evidence_quote": quote,
        "confidence": 0.9,
        **extra,
    }


_EMAIL_SENTENCE = "顾客 E-mail 指客户在会员注册时登记的电子邮箱，用于接收订单确认与电子账单。"
_EMAIL_TEXT = f"# 会员联系规范\n{_EMAIL_SENTENCE}"


def _seed_email_document() -> dict[str, Any]:
    """预置用「顾客 E-mail」写法描述邮箱概念的文档（单一证据段落 → 单批次确定性抽取）。"""
    return seed_document(text=_EMAIL_TEXT, evidence=[{"text": _EMAIL_SENTENCE}])


def _seed_email_term() -> dict[str, Any]:
    """预置术语「客户电子邮箱地址」（含别名）——A1a 场景的既有概念。"""
    [term] = seed_terms(
        [
            {
                "name": "客户电子邮箱地址",
                "definition": "客户在商城完成实名登记后验证通过的电子邮箱",
                "synonyms": ["客户Email", "会员电子邮箱"],
                "source": "manual",
            }
        ]
    )
    return term


def test_a1a_prompt_injection_aligns_existing_term_with_alias_proposal(metadata_env):
    """A1a 理想档：文档写法「顾客 E-mail」在抽取时对齐既有术语「客户电子邮箱地址」。

    L0 生效后：(a) prompt 携带术语摘要（名称/定义/别名/术语 id）；(b) 候选引用
    既有术语并携带别名提案（source.alias_proposals：别名文本 + 证据引句）；
    (c) 不产生同义新候选。当前 prompt 构造不携带术语库 → 本条先红。
    """
    term = _seed_email_term()
    document = _seed_email_document()
    version_id = document["document_version_id"]

    def respond(prompt: str) -> list[dict[str, Any]]:
        # 模拟遵循 L0 指令的模型：看见术语摘要才对齐（prompt 是模型唯一信息源）
        if term["name"] in prompt:
            return [
                _term_asset(
                    "客户电子邮箱地址",
                    "客户在会员注册时登记的电子邮箱",
                    _EMAIL_SENTENCE,
                    aligned_term_id=term["term_id"],
                    alias_proposals=[{"alias": "顾客 E-mail", "evidence_quote": _EMAIL_SENTENCE}],
                )
            ]
        # 现状（无注入）：抽取器不知道既有概念，直接产出同义新候选
        return [_term_asset("顾客 E-mail", "顾客 E-mail 指客户在会员注册时登记的电子邮箱", _EMAIL_SENTENCE)]

    provider = FakeProvider(respond)
    result = documents.extract_candidates(version_id, provider=provider)
    assert provider.prompts, "抽取至少发生一次 LLM 调用"
    prompt = provider.prompts[0]
    # (a) prompt 携带术语摘要：名称 / 一句话定义 / 别名 / 术语 id（模型据此引用）
    assert term["name"] in prompt, "抽取 prompt 未注入术语名称（A1a：无术语库感知）"
    assert term["definition"] in prompt, "抽取 prompt 未注入术语定义"
    assert "客户Email" in prompt and "会员电子邮箱" in prompt, "抽取 prompt 未注入术语别名"
    assert term["term_id"] in prompt, "抽取 prompt 未注入术语 id，模型无从引用既有术语"
    # (b) 候选引用既有术语并携带别名提案（source.alias_proposals：别名文本 + 证据引句）
    aligned = [c for c in result["candidates"] if (c.get("source") or {}).get("alias_proposals")]
    assert aligned, "未产出携带别名提案的候选（source.alias_proposals 缺失）"
    source = aligned[0]["source"]
    assert term["term_id"] in json.dumps(source, ensure_ascii=False), "候选未引用既有术语 id"
    matched = [p for p in source["alias_proposals"] if str(p.get("alias")) == "顾客 E-mail"]
    assert matched, "别名提案须含文档写法「顾客 E-mail」"
    assert str(matched[0].get("evidence_quote") or "") in _EMAIL_TEXT, "别名提案须携带原文证据引句"
    # (c) 不产生同义新候选：文档写法不得以无对齐信息的新术语落库
    unaligned = [
        c
        for c in result["candidates"]
        if c["asset_type"] == "term"
        and "E-mail" in c["title"]
        and not (c.get("source") or {}).get("alias_proposals")
        and term["term_id"] not in json.dumps(c.get("source") or {}, ensure_ascii=False)
    ]
    assert not unaligned, "同义写法「顾客 E-mail」以无对齐信息的新术语候选落库"


def test_a1a_similarity_recall_injects_paragraph_related_terms(metadata_env):
    """A1a 相似召回注入：多术语场景下，注入清单按抽取段落的相关性选材。

    预置「客户电子邮箱地址」与「物流配送状态」两个术语，文档只涉及邮箱概念——
    prompt 须注入语义相关的术语（相似召回选材），而非按术语库序盲选。当前无任何
    注入通道 → 本条先红。
    """
    seed_terms(
        [
            {
                "name": "客户电子邮箱地址",
                "definition": "客户在商城完成实名登记后验证通过的电子邮箱",
                "synonyms": ["客户Email"],
                "source": "manual",
            },
            {
                "name": "物流配送状态",
                "definition": "订单从仓库出库到客户签收之间的配送环节状态",
                "synonyms": ["配送状态"],
                "source": "manual",
            },
        ]
    )
    document = _seed_email_document()
    provider = FakeProvider(lambda _prompt: [])
    documents.extract_candidates(document["document_version_id"], provider=provider)
    assert provider.prompts, "抽取至少发生一次 LLM 调用"
    prompt = provider.prompts[0]
    assert "客户电子邮箱地址" in prompt, "与段落语义相关的术语未被注入抽取 prompt"
    assert "客户在商城完成实名登记后验证通过的电子邮箱" in prompt, "相关术语的一句话定义未被注入"


def test_l0_injection_budget_truncation_marks_incomplete_list(metadata_env, monkeypatch):
    """L0 注入体积预算：清单发生截断时 prompt 须注明「清单可能不全」。

    设计 §4-L0：注入清单有体积上限（具体数值由评测校准，不预设），按段落相似度
    top-k 优先、其余按术语库序截断；发生截断必须在 prompt 中注明，漏网概念由 L1
    判定兜底（A1b 保底档）。上限旋钮钉定为 env ``KNOWLEDGE_EXTRACT_TERM_INJECT_LIMIT``
    （注入术语条数）：设为 1、预置两个术语 → 注入相关术语 top-1、另一术语被截断。
    当前无注入通道 → 本条先红。
    """
    seed_terms(
        [
            {
                "name": "客户电子邮箱地址",
                "definition": "客户在商城完成实名登记后验证通过的电子邮箱",
                "synonyms": ["客户Email"],
                "source": "manual",
            },
            {
                "name": "物流配送状态",
                "definition": "订单从仓库出库到客户签收之间的配送环节状态",
                "synonyms": ["配送状态"],
                "source": "manual",
            },
        ]
    )
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_TERM_INJECT_LIMIT", "1")
    document = _seed_email_document()
    provider = FakeProvider(lambda _prompt: [])
    documents.extract_candidates(document["document_version_id"], provider=provider)
    assert provider.prompts, "抽取至少发生一次 LLM 调用"
    prompt = provider.prompts[0]
    assert "客户电子邮箱地址" in prompt, "截断口径下仍须注入 top-1 相关术语"
    assert "物流配送状态" not in prompt, "注入上限未被遵守：被截断的术语不应出现在 prompt"
    assert "清单可能不全" in prompt or "incomplete" in prompt.lower(), (
        "注入清单发生截断时，prompt 未注明「清单可能不全」（漏网概念由 L1 兜底的前提是评审知道清单不全）"
    )


def test_a10_conflicting_alias_proposal_routes_to_review_not_auto_merge(metadata_env):
    """A10 别名唯一性：与既有术语名冲突的别名提案不自动并入，转对齐建议进评审。

    术语 A「客户电子邮箱地址」的文档把「客户邮箱」用作 A 的写法，而「客户邮箱」
    已是术语 B（客服受理来信的公共邮箱）的名称：同一写法挂两个概念即歧义信号，
    须人工裁决归属——提案不得并入 A（glossary 不被写），经 source.alignment_suggestion
    （既有评审通道）呈现。采纳/拒绝的评审事件留痕属采纳/拒绝动作，不在本条断言。
    当前机制缺失（无注入 → 无提案 → 无建议）→ 本条先红。
    """
    [term_a, term_b] = seed_terms(
        [
            {
                "name": "客户电子邮箱地址",
                "definition": "客户在商城完成实名登记后验证通过的电子邮箱",
                "synonyms": ["客户Email"],
                "source": "manual",
            },
            {
                "name": "客户邮箱",
                "definition": "客服部门受理客户来信的公共邮箱",
                "synonyms": ["客服邮箱"],
                "source": "manual",
            },
        ]
    )
    sentence = "客户邮箱指客户在会员注册时登记并验证通过的电子邮箱，用于接收订单确认与电子账单。"
    document = seed_document(text=f"# 会员联系规范\n{sentence}", evidence=[{"text": sentence}])

    def respond(prompt: str) -> list[dict[str, Any]]:
        # 模拟遵循 L0 指令的模型：看见术语 A 的摘要，把文档写法「客户邮箱」登记为 A 的别名提案
        if term_a["name"] in prompt:
            return [
                _term_asset(
                    "客户电子邮箱地址",
                    "客户在会员注册时登记并验证通过的电子邮箱",
                    sentence,
                    aligned_term_id=term_a["term_id"],
                    alias_proposals=[{"alias": "客户邮箱", "evidence_quote": sentence}],
                )
            ]
        # 现状（无注入）：文档写法直接产出同义新候选
        return [_term_asset("客户邮箱", "客户在会员注册时登记并验证通过的电子邮箱", sentence)]

    provider = FakeProvider(respond)
    result = documents.extract_candidates(document["document_version_id"], provider=provider)
    # 冲突提案转为对齐建议进评审（source.alignment_suggestion 通道）
    suggested = [c for c in result["candidates"] if (c.get("source") or {}).get("alignment_suggestion")]
    assert suggested, "冲突别名提案未转为对齐建议进评审（source.alignment_suggestion）"
    suggestion_blob = json.dumps(suggested[0]["source"]["alignment_suggestion"], ensure_ascii=False)
    assert "客户邮箱" in suggestion_blob, "对齐建议须点名冲突写法「客户邮箱」"
    # 不自动并入：术语 A 不因此获得该别名，术语 B 的名称归属不被改写
    term_a_after = glossary_db.get_term(term_a["term_id"])
    assert term_a_after is not None and "客户邮箱" not in (term_a_after.get("synonyms_list") or [])
    term_b_after = glossary_db.get_term(term_b["term_id"])
    assert term_b_after is not None and term_b_after["name"] == "客户邮箱"


def test_hallucinated_aligned_term_id_dropped(metadata_env):
    """幻觉 aligned_term_id 防御：不在本次注入清单的 id 不投影权威对齐引用。

    模型可能臆造 term_id（注入清单里没有）：投影成 ``source.alignment_ref`` 后，
    发布期 ``publish_authority_asset`` 校验对齐目标存在性会直接拒绝，且评审界面
    无 UI 能清除该引用——候选卡死在发布门禁。投影前按本次注入的 active 术语清单
    校验：未知 id 静默丢弃（不投影 alignment_ref，别名提案的对齐目标同步置空，
    不得引用幻觉术语），候选回归正常判定链，不加提示词。合法 id 照常投影。
    """
    term = _seed_email_term()
    document = _seed_email_document()
    hallucinated_id = "term_knowledge_hallucinated"

    def respond(_prompt: str) -> list[dict[str, Any]]:
        return [
            _term_asset(
                "客户电子邮箱地址",
                "客户在会员注册时登记的电子邮箱",
                _EMAIL_SENTENCE,
                aligned_term_id=term["term_id"],
                alias_proposals=[{"alias": "顾客 E-mail", "evidence_quote": _EMAIL_SENTENCE}],
            ),
            _term_asset(
                "幻觉对齐候选",
                "引用不存在术语的候选",
                _EMAIL_SENTENCE,
                aligned_term_id=hallucinated_id,
                alias_proposals=[{"alias": "幻觉写法", "evidence_quote": _EMAIL_SENTENCE}],
            ),
        ]

    provider = FakeProvider(respond)
    result = documents.extract_candidates(document["document_version_id"], provider=provider)
    by_title = {c["title"]: c for c in result["candidates"]}
    # 合法 id：正常投影权威对齐引用与别名提案（既有行为不回退）
    aligned = by_title["客户电子邮箱地址"]["source"]
    assert aligned["alignment_ref"] == f"term:{term['term_id']}"
    assert "顾客 E-mail" in [str(p["alias"]) for p in aligned.get("alias_proposals") or []]
    # 幻觉 id：不投影 alignment_ref，幻觉 id 不残留在候选 source 任何位置
    bogus = by_title["幻觉对齐候选"]["source"]
    assert "alignment_ref" not in bogus, "幻觉术语 id 不得投影成权威对齐引用（发布门禁无法通过）"
    assert hallucinated_id not in json.dumps(bogus, ensure_ascii=False)
    # 别名提案的对齐目标同步置空：提案按无对齐目标投影（不与术语库冲突则保留为提案）
    assert [str(p["alias"]) for p in bogus.get("alias_proposals") or []] == ["幻觉写法"]


def test_a2_precondition_extraction_preserves_subject_qualifier(metadata_env):
    """A2 前置（抽取指令层）：引句中的主体限定词须保留在候选标题/content 中。

    设计 §4-L0「抽取指令要求保留主体限定词」与 §5「文档通道的 P1 判定证据」：
    部门/产品/系统限定是判定器还原「谁在用这个词」的证据，抽取清洗掉即在判定
    输入处永久丢失（引句逐字保留仅作兜底证据）。本桩在 prompt 携带该指令时才让
    模拟模型保留限定词，否则模拟「清洗后的定义」。当前 prompt_head 无此指令 →
    本条先红。
    """
    sentence = "会员中心的新用户销售额＝当日新注册用户的销售额。"
    document = seed_document(text=f"# 新用户口径\n{sentence}", evidence=[{"text": sentence}])

    def respond(prompt: str) -> list[dict[str, Any]]:
        if "限定词" in prompt or "qualifier" in prompt.lower():
            return [_term_asset("新用户销售额（会员中心口径）", "会员中心口径：当日新注册用户的销售额", sentence)]
        # 无指令时的典型清洗：定义丢掉「会员中心」主体限定
        return [_term_asset("新用户销售额", "当日新注册用户的销售额", sentence)]

    provider = FakeProvider(respond)
    result = documents.extract_candidates(document["document_version_id"], provider=provider)
    assert provider.prompts, "抽取至少发生一次 LLM 调用"
    assert "限定词" in provider.prompts[0] or "qualifier" in provider.prompts[0].lower(), (
        "抽取 prompt 缺少保留主体限定词的指令（设计 §4-L0 / §5：限定词不进候选即永久丢失）"
    )
    [candidate] = result["candidates"]
    assert "会员中心" in candidate["title"] or "会员中心" in candidate["content"], (
        "主体限定词「会员中心」被抽取清洗丢失，P1 判定将无法还原主体归属"
    )


def test_a1b_empty_glossary_extraction_falls_back_to_new_candidate(metadata_env):
    """A1b 保底面（抽取侧）：术语库为空、无注入命中时，抽取照常产出新候选、证据链完整。

    L0 注入是增强不是门禁：不得拦路或静默丢弃。close_match alert 判定兜底属 L1，
    不在本条断言（本文件只锁抽取侧保底）。当前行为即如此 → 本条为绿（防回归锁）。
    """
    sentence = "会员等级按近九十天累计消费金额划分，等级变更次日生效。"
    text = f"# 会员等级\n{sentence}"
    document = seed_document(text=text, evidence=[{"text": sentence}])
    version_id = document["document_version_id"]
    provider = FakeProvider(lambda _prompt: [_term_asset("会员等级", "按近九十天累计消费金额划分的会员分层", sentence)])
    result = documents.extract_candidates(version_id, provider=provider)
    assert result["status"] == "complete"
    [candidate] = result["candidates"]
    assert candidate["title"] == "会员等级"
    assert candidate["status"] == "candidate", "新候选须留待评审，不静默发布"
    source = candidate["source"]
    assert source["document_version_id"] == version_id
    assert source["evidence_quote"] == sentence
    # 证据链完整：span 指回原文且逐字命中（与发布门禁同款校验）
    span = source["evidence_span"]
    assert text[span["start"] : span["end"]] == source["evidence_quote"]


def test_a5_upload_content_fingerprint_idempotent_and_extraction_dedupes(metadata_env, monkeypatch):
    """A5 上传层幂等：同内容同 source_id 重复上传返回同一 version_id；该版本二次抽取不重复。

    幂等键是 workspace + sha256 + source_id 三元组（``_find_version_by_hash``）：
    同内容同 source_id 命中既有 version 早返回——该早返回路径在
    test_business_knowledge.py 里被 mock 掉（parse 层已覆盖），上传层幂等此前零覆盖，
    本条走真实路径补缺。两次上传文件名不同，证明幂等靠内容指纹而非路径/文件名。
    同内容换 source_id 会新建 version 是现行为（设计未决），本条不作断言。
    二次抽取不产生重复候选：既有行为按批次 checkpoint 吸收已完成批次（不再打
    LLM）+ 候选指纹兜底，按实际行为断言。当前为绿（防回归锁）。
    """
    monkeypatch.setenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", str(metadata_env))
    content = "# 会员联系规范\n会员的电子邮箱须经验证后方可用于接收账单与订单通知。".encode("utf-8")
    payload = base64.b64encode(content).decode("ascii")
    first = documents.upload_and_parse("member-email.md", payload)
    second = documents.upload_and_parse("member-email-renamed.md", payload)
    assert second["version_id"] == first["version_id"], "同内容同 source_id 重复上传须命中既有 version"

    document = documents.get_document(first["version_id"])
    assert document and document["evidence"], "上传解析须产出带证据的文档版本"
    quote = str(document["evidence"][0]["text"])
    provider = FakeProvider(lambda _prompt: [_term_asset("会员电子邮箱", "会员经验证的电子邮箱", quote)])
    first_run = documents.extract_candidates(first["version_id"], provider=provider)
    assert [c["asset_id"] for c in first_run["candidates"]], "首次抽取须产出候选"

    class NoCallProvider:
        def generate_typed(self, *args, **kwargs):
            pytest.fail("已完成批次二次抽取不得再打 LLM")

    second_run = documents.extract_candidates(first["version_id"], provider=NoCallProvider())
    assert [c["asset_id"] for c in second_run["candidates"]] == [c["asset_id"] for c in first_run["candidates"]]
    assert len(store.list_assets()) == 1, "二次抽取不得产生重复候选"
