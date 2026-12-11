# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""文档抽取思考治理——回归契约用例。

被测契约：/home/cyuuu/Documents/JiuwenSwarm/2026-11-26/knowledge-extraction/thinking-governance-design.md
（v3：取消禁思考尝试——disable 请求在自建网关上普遍被无视，改为**首请求即 capped
wire**（effort=minimal + budget_tokens，接受轻微思考）；截断不重试快速失败，断点
续传按批次 checkpoint 兜底；§5 实施记录）。

打桩沿用 test_extraction_llm.py 既有模式（client= 注入网关桩）；wire 断言对着
resolve_reasoning_plan 的真实方言映射结果（不 mock 平台映射——映射本身是回归契约面）。
"""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, Field

from dataswarm.knowledge.engine.knowledge import documents
from dataswarm.knowledge.engine.knowledge.extraction_llm import CompletionInfo, ExtractionLLMError, ExtractionLLMProvider
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import prepare_metadata_db, seed_document

# 契约 §0 的不命中任何 profile 形态（裸网关 + 通用 OpenAI + 该模型名），
# 方言映射只落 standard openai / anthropic 通用键。
_OPENAI_MODEL = "DeepSeek-V4.1-Flash-1017"
_ANTHROPIC_MODEL = "claude-sonnet-4-5"


class _Asset(BaseModel):
    title: str


class _Result(BaseModel):
    assets: list[_Asset] = Field(default_factory=list)


class _FakeOpenAI:
    """记录每次 create 调用 kwargs 并按脚本顺序返回构造响应的 openai 网关桩。"""

    def __init__(self, responses: list[SimpleNamespace]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    @property
    def chat(self) -> "_FakeOpenAI":
        return self

    @property
    def completions(self) -> "_FakeOpenAI":
        return self

    def create(self, **kwargs):
        self.calls.append(deepcopy(kwargs))
        return self._responses.pop(0)


class _FakeAnthropic:
    """记录每次 messages.create 调用 kwargs 并按脚本顺序返回构造响应的 anthropic 网关桩。"""

    def __init__(self, responses: list[SimpleNamespace]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    @property
    def messages(self) -> "_FakeAnthropic":
        return self

    def create(self, **kwargs):
        self.calls.append(deepcopy(kwargs))
        return self._responses.pop(0)


def _openai_response(content: str = "", finish_reason: str = "stop", reasoning_content: str = "") -> SimpleNamespace:
    message = SimpleNamespace(content=content, reasoning_content=reasoning_content)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)], usage=None)


def _anthropic_response(blocks: list[SimpleNamespace], stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason, usage=None)


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _thinking_block(text: str) -> SimpleNamespace:
    # 真实 SDK 形态：thinking 块的正文在 ``thinking`` 属性（thinking_chars 由它统计）。
    return SimpleNamespace(type="thinking", thinking=text)


def _ladder_env(monkeypatch):
    """梯子缺省态：思考预算走缺省 2048；L3 已移除，KNOWLEDGE_EXTRACT_MAX_TOKENS 不再被读取。"""
    monkeypatch.delenv("KNOWLEDGE_EXTRACT_THINKING_BUDGET", raising=False)


# ---------------------------------------------------------------- capped wire（首请求即降级）


def test_capped_wire_from_first_request_openai(monkeypatch):
    """首请求即 capped wire，全程无禁思考尝试。

    standard openai 方言映射（真实 resolve_reasoning_plan）：capped →
    ``reasoning_effort="minimal"``；``"none"``（禁思考 wire）在任何请求都不出现。
    """
    _ladder_env(monkeypatch)
    client = _FakeOpenAI([
        _openai_response(content='{"assets": [{"title": "a"}]}', reasoning_content="轻微思考"),
        _openai_response(content='{"assets": [{"title": "b"}]}', reasoning_content="轻微思考"),
    ])
    provider = ExtractionLLMProvider(model=_OPENAI_MODEL, api_key="k", api_base="http://gw",
                                     client=client, disable_thinking=True)
    assert provider.generate_typed("prompt with json", _Result).assets[0].title == "a"
    assert client.calls[0]["reasoning_effort"] == "minimal"  # 首请求即 capped
    assert provider.generate_typed("prompt with json", _Result).assets[0].title == "b"
    assert client.calls[1]["reasoning_effort"] == "minimal"  # 恒定 capped，无禁思考分支


def test_anthropic_capped_wire_budget_tokens(monkeypatch):
    """anthropic 方言：capped wire 映射为 thinking={"type": "enabled", "budget_tokens": 2048}。"""
    _ladder_env(monkeypatch)
    client = _FakeAnthropic([
        _anthropic_response([_thinking_block("轻" * 2000), _text_block('{"assets": [{"title": "a"}]}')]),
    ])
    provider = ExtractionLLMProvider(model=_ANTHROPIC_MODEL, api_key="k", api_base="http://gw",
                                     protocol="anthropic", client=client, disable_thinking=True)
    provider.generate_typed("prompt with json", _Result)
    assert client.calls[0]["thinking"] == {"type": "enabled", "budget_tokens": 2048}  # 思考预算上限


# ---------------------------------------------------------------- 截断快速失败 + 断点续传


def test_truncated_empty_raises_without_budget_retry(monkeypatch):
    """截断且 text==0：立即失败，不做预算放大重试（思考跑飞时堆预算只会烧钱，
    失败快速收敛交由批次 checkpoint 续传）。"""
    _ladder_env(monkeypatch)
    client = _FakeOpenAI([
        _openai_response(content="", finish_reason="length", reasoning_content="思考吃满输出预算"),
    ])
    provider = ExtractionLLMProvider(model=_OPENAI_MODEL, api_key="k", api_base="http://gw",
                                     client=client, disable_thinking=True)
    with pytest.raises(ExtractionLLMError) as excinfo:
        provider.generate_typed("prompt with json", _Result, max_retries=2)
    assert excinfo.value.truncated is True
    assert len(client.calls) == 1  # 无预算放大重试
    assert client.calls[0]["max_tokens"] == 8192
    assert client.calls[0]["reasoning_effort"] == "minimal"  # 截断请求本身也是 capped wire


def test_truncated_partial_raises_for_split(monkeypatch):
    """text>0 且截断：不放大（输出真实超长时分裂才是对症手段），维持现状立即上抛走分裂。"""
    _ladder_env(monkeypatch)
    client = _FakeOpenAI([
        _openai_response(content='{"assets": [{"tit', finish_reason="length", reasoning_content="部分思考"),
    ])
    provider = ExtractionLLMProvider(model=_OPENAI_MODEL, api_key="k", api_base="http://gw",
                                     client=client, disable_thinking=True)
    with pytest.raises(ExtractionLLMError) as excinfo:
        provider.generate_typed("prompt with json", _Result, max_retries=2)
    assert excinfo.value.truncated is True
    assert len(client.calls) == 1  # 仅 1 次调用：无放大重试、无 validation 重试


@pytest.fixture()
def metadata_env(monkeypatch, tmp_path):
    """tmp 元库 + workspace 桩（契约见 fixtures/knowledge_fixture）。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    return tmp_path


def test_failed_batch_resume_retries_only_failed_batch(metadata_env, monkeypatch):
    """断点续传语义：截断批次快速收敛落 failed → 重跑只重打失败批次、已完成批次
    零 LLM 调用吸收 → 三跑零新增调用（记账身份必须恢复 complete）。

    三跑断言：run1 批1成功/批2截断失败（单条 599 字证据不可分裂，partial）；
    run2 仅批2重打（批1 从 checkpoint 吸收、0 次调用）→ complete；run3 全部
    批次已完成 → 0 次新增调用——失败批次重试成功后若不恢复 complete 身份，
    会被反复当 pending 重打并落语义重复资产（续传记账回归点）。
    """
    _ladder_env(monkeypatch)
    segments = [f"指标口径段落{i}：" + "口" * (600 - len(f"指标口径段落{i}：")) for i in range(5)]
    tail = "尾段孤例：" + "口" * (599 - len("尾段孤例："))
    segments.append(tail)
    document = seed_document(text="".join(segments), evidence=[{"text": seg} for seg in segments])
    version_id = document["document_version_id"]

    tail_asset = [{
        "asset_type": "term", "title": "尾段孤例指标", "content": "尾段孤例口径",
        "evidence_index": 0, "evidence_quote": tail[:20], "confidence": 0.9,
        "scope": {}, "payload": {},
    }]
    script = ["empty", "truncated", "asset"]  # run1: 批1 ok / 批2 截断；run2: 批2 重试 ok
    calls = {"n": 0}

    class _Stub:
        def __init__(self) -> None:
            self.completions: list[CompletionInfo] = []

        def generate_typed(self, prompt, schema, *, temperature=0, max_retries=1):
            behavior = script[min(calls["n"], len(script) - 1)]
            calls["n"] += 1
            self.completions.append(CompletionInfo(protocol="openai"))
            if behavior == "truncated":
                raise ExtractionLLMError(
                    "openai output truncated: finish_reason=length, thinking_chars=26879, text_chars=0",
                    truncated=True)
            assets = list(tail_asset) if behavior == "asset" else []
            return SimpleNamespace(model_dump=lambda: {"assets": assets})

    result1 = documents.extract_candidates(version_id, provider=_Stub())
    assert result1["status"] == "partial"
    assert calls["n"] == 2  # 批1 成功 1 次 + 批2 截断 1 次（不可分裂，无分裂重打）
    assert len(result1["completion_meta"]) == 2

    result2 = documents.extract_candidates(version_id, provider=_Stub())
    assert result2["status"] == "complete"
    assert calls["n"] == 3  # 只重打批2；批1 从 checkpoint 吸收、0 次调用
    assert len(result2["candidates"]) == 1  # 重试成功产出候选
    assert len(result2["completion_meta"]) == 3  # 跨 run 追加：run1 的 2 条保留 + run2 的 1 条

    result3 = documents.extract_candidates(version_id, provider=_Stub())
    assert result3["status"] == "complete"
    assert calls["n"] == 3  # 全部批次已完成：0 次新增调用
    assert len(result3["completion_meta"]) == 3  # 续传零调用：历史思考遥测不再被整键覆盖抹掉
    payload = documents.get_document(version_id)
    assert all(entry["status"] == "complete" for entry in payload["extraction"]["batches"].values())
    assert len(payload["extraction"]["completion_meta"]) == 3


# ---------------------------------------------------------------- 硬条件与落档


def test_enable_thinking_channel_sends_no_reasoning_control(monkeypatch):
    """enable_thinking 通道（disable_thinking=False）：模型原生思考行为——
    全程请求不带任何 reasoning/thinking 控制键；截断立即失败（无预算放大重试）。"""
    _ladder_env(monkeypatch)
    client = _FakeOpenAI([
        _openai_response(content="", finish_reason="length", reasoning_content="用户显式要思考"),
    ])
    provider = ExtractionLLMProvider(model=_OPENAI_MODEL, api_key="k", api_base="http://gw",
                                     client=client, disable_thinking=False)
    with pytest.raises(ExtractionLLMError) as excinfo:
        provider.generate_typed("prompt with json", _Result, max_retries=2)
    assert excinfo.value.truncated is True
    assert len(client.calls) == 1  # 无预算放大重试
    control_keys = {"reasoning_effort", "reasoning", "thinking"}
    for kwargs in client.calls:
        assert not control_keys & set(kwargs)  # 不发任何 reasoning wire
        assert not control_keys & set(kwargs.get("extra_body") or {})


def test_thinking_mode_recorded(monkeypatch):
    """CompletionInfo.thinking_mode 随请求 wire 落档：恒 ``capped``（归因用，不进 prompt）。"""
    _ladder_env(monkeypatch)
    client = _FakeOpenAI([
        _openai_response(content='{"assets": [{"title": "a"}]}', reasoning_content="轻微思考"),
        _openai_response(content='{"assets": [{"title": "b"}]}', reasoning_content="轻微思考"),
    ])
    provider = ExtractionLLMProvider(model=_OPENAI_MODEL, api_key="k", api_base="http://gw",
                                     client=client, disable_thinking=True)
    provider.generate_typed("prompt with json", _Result)
    provider.generate_typed("prompt with json", _Result)
    assert [completion.thinking_mode for completion in provider.completions] == ["capped", "capped"]
