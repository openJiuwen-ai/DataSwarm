# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎的单次 JSON 调用（``metrics.llm.call_llm_sync``）与文档抽取共用一个客户端。

术语消歧、指标 SQL 生成、意图解析经 ``call_llm_sync`` 调模型；它和文档抽取
都由 ``extraction_llm.provider_from_config`` 从同一份模型配置建客户端，协议映射、
TLS、JSON 约束只有一份实现。这里钉住：

- 配置的 ``client_provider`` 决定网关协议，缺省按 OpenAI 协议；
- 降级契约：未配置、请求失败、截断都返回空串，永不抛异常；
- 配置里关掉 ``verify_ssl`` 时客户端不校验证书（自签内网网关）。
"""
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.knowledge import extraction_llm
from dataswarm.knowledge.engine.knowledge.extraction_llm import ExtractionLLMProvider, provider_from_config
from dataswarm.knowledge.engine.metrics import llm

_CONFIG = {"model_name": "m", "api_base": "http://gw", "api_key": "k", "verify_ssl": True}


def _openai_reply(text: str, finish_reason: str = "stop"):
    message = SimpleNamespace(content=text, reasoning_content="")
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


def _install_client(monkeypatch, config: dict, reply):
    """让 call_llm_sync 读到 config，并把两种协议的 SDK 客户端换成记录请求的假客户端。"""
    sent: list[dict] = []

    def create(**kwargs):
        sent.append(kwargs)
        if isinstance(reply, Exception):
            raise reply
        return reply

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                           messages=SimpleNamespace(create=create))
    monkeypatch.setattr(llm, "load_llm_config", lambda path=None: dict(config))
    monkeypatch.setattr(ExtractionLLMProvider, "_make_openai_client", lambda self: fake)
    monkeypatch.setattr(ExtractionLLMProvider, "_make_anthropic_client", lambda self: fake)
    return sent


def test_provider_follows_configured_client_provider():
    assert provider_from_config({**_CONFIG, "client_provider": "Anthropic"}).protocol == "anthropic"
    assert provider_from_config({**_CONFIG, "client_provider": "anthropic"}).protocol == "anthropic"
    assert provider_from_config(_CONFIG).protocol == "openai"  # 缺省按 OpenAI 协议


def test_provider_reads_max_tokens_and_tls_from_config():
    provider = provider_from_config({**_CONFIG, "max_tokens": "4096", "verify_ssl": "false"}, timeout_s=30)
    assert (provider.output_budget, provider.verify_ssl, provider.timeout_s) == (4096, False, 30)
    assert provider_from_config({**_CONFIG, "max_tokens": "bad"}).output_budget == 8192
    assert provider_from_config({**_CONFIG, "verify_ssl": None}).verify_ssl is True


def test_provider_requires_model_triple():
    with pytest.raises(ValueError):
        provider_from_config({**_CONFIG, "api_key": ""})


def test_call_llm_sync_sends_system_and_user_on_openai(monkeypatch):
    sent = _install_client(monkeypatch, _CONFIG, _openai_reply('{"ok": true}'))
    assert llm.call_llm_sync("只输出 JSON", "问题", temperature=0.0) == '{"ok": true}'
    assert sent[0]["messages"] == [{"role": "system", "content": "只输出 JSON"},
                                   {"role": "user", "content": "问题"}]
    assert sent[0]["temperature"] == 0.0
    assert sent[0]["response_format"] == {"type": "json_object"}


def test_call_llm_sync_lifts_system_prompt_on_anthropic(monkeypatch):
    reply = SimpleNamespace(content=[SimpleNamespace(type="text", text='{"ok": true}')], stop_reason="end_turn")
    sent = _install_client(monkeypatch, {**_CONFIG, "client_provider": "Anthropic"}, reply)
    assert llm.call_llm_sync("只输出 JSON", "问题") == '{"ok": true}'
    assert sent[0]["system"] == "只输出 JSON"
    assert sent[0]["messages"] == [{"role": "user", "content": "问题"}]


def test_call_llm_sync_adds_json_keyword_when_prompts_lack_it(monkeypatch):
    sent = _install_client(monkeypatch, _CONFIG, _openai_reply("{}"))
    llm.call_llm_sync("判定关系", "候选")
    assert "json" in sent[0]["messages"][-1]["content"].lower()


@pytest.mark.parametrize("config, reply", [
    ({**_CONFIG, "api_key": ""}, _openai_reply("{}")),               # 未配置：不发请求
    (_CONFIG, RuntimeError("gateway down")),                          # 请求失败
    (_CONFIG, _openai_reply('{"cut', finish_reason="length")),        # 输出被截断
])
def test_call_llm_sync_degrades_to_empty_string(monkeypatch, config, reply):
    sent = _install_client(monkeypatch, config, reply)
    assert llm.call_llm_sync("只输出 JSON", "问题") == ""
    if not config["api_key"]:
        assert sent == []


def test_call_llm_sync_passes_timeout_to_client(monkeypatch):
    seen = {}
    monkeypatch.setattr(llm, "load_llm_config", lambda path=None: dict(_CONFIG))

    def fake_make(self):
        seen["timeout_s"] = self.timeout_s
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **kw: _openai_reply("{}"))))

    monkeypatch.setattr(ExtractionLLMProvider, "_make_openai_client", fake_make)
    llm.call_llm_sync("只输出 JSON", "问题", timeout_s=42)
    assert seen["timeout_s"] == 42


def test_call_llm_sync_keeps_one_sdk_retry_extraction_keeps_none(monkeypatch):
    """单次调用没有自己的重试，SDK 层对连接中断/429/5xx 重试 1 次；
    文档抽取由 schema_enrichment 的退避重试负责，SDK 层不重试。"""
    seen = {}
    monkeypatch.setattr(llm, "load_llm_config", lambda path=None: dict(_CONFIG))

    def fake_make(self):
        seen["sdk_retries"] = self.sdk_retries
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **kw: _openai_reply("{}"))))

    monkeypatch.setattr(ExtractionLLMProvider, "_make_openai_client", fake_make)
    llm.call_llm_sync("只输出 JSON", "问题")
    assert seen["sdk_retries"] == 1
    monkeypatch.setattr(extraction_llm, "_dedicated_channel", lambda: {})
    assert extraction_llm.build_default_provider().sdk_retries == 0


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_sdk_client_receives_retry_count(monkeypatch, protocol):
    import anthropic
    import openai

    seen = {}
    sdk = openai if protocol == "openai" else anthropic
    monkeypatch.setattr(sdk, "OpenAI" if protocol == "openai" else "Anthropic",
                        lambda **kw: seen.setdefault("client", kw))
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw", protocol=protocol, sdk_retries=1)
    getattr(provider, f"_make_{protocol}_client")()
    assert seen["client"]["max_retries"] == 1


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_verify_ssl_off_builds_client_without_certificate_check(monkeypatch, protocol):
    import anthropic
    import openai

    seen = {}
    sdk = openai if protocol == "openai" else anthropic

    def http_client(**kwargs):
        seen["http"] = kwargs
        return "http-client"

    monkeypatch.setattr(sdk, "DefaultHttpxClient", http_client)
    monkeypatch.setattr(sdk, "OpenAI" if protocol == "openai" else "Anthropic",
                        lambda **kw: seen.setdefault("client", kw))
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw", protocol=protocol,
                                     verify_ssl=False)
    getattr(provider, f"_make_{protocol}_client")()
    assert seen["http"] == {"verify": False}
    assert seen["client"]["http_client"] == "http-client"


def test_verify_ssl_on_keeps_sdk_default_http_client(monkeypatch):
    import openai

    seen = {}
    monkeypatch.setattr(openai, "OpenAI", lambda **kw: seen.setdefault("client", kw))
    ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw")._make_openai_client()
    assert "http_client" not in seen["client"]


def test_dedicated_extraction_channel_does_not_inherit_default_tls(monkeypatch):
    """专用抽取通道是另一个网关，默认模型条目的 verify_ssl 不跟过去。"""
    monkeypatch.setattr(llm, "load_llm_config", lambda path=None: {**_CONFIG, "verify_ssl": False})
    monkeypatch.setattr(extraction_llm, "_dedicated_channel",
                        lambda: {"model_name": "x", "api_key": "k2", "api_base": "https://other"})
    assert extraction_llm.build_default_provider().verify_ssl is True
    monkeypatch.setattr(extraction_llm, "_dedicated_channel", lambda: {})
    assert extraction_llm.build_default_provider().verify_ssl is False
