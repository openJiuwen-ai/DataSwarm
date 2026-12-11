# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.knowledge.extraction_llm import ExtractionLLMError, ExtractionLLMProvider, build_default_provider
from dataswarm.knowledge.engine.knowledge import documents
from pydantic import BaseModel, Field


class _Asset(BaseModel):
    title: str


class _Result(BaseModel):
    assets: list[_Asset] = Field(default_factory=list)


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_typed_messages_keeps_repairs_in_the_next_actual_request(protocol):
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis.contracts import FetchAction

    calls, saved = [], []
    replies = ['{"action":"compute"}', '[{"action":"cannot_execute","reason":"missing"},'
               '{"action":"cannot_execute","reason":"missing"}]',
               '{"action":"cannot_execute","reason":"missing"}',
               '{"action":"cannot_execute","reason":"still missing"}']

    def create(**kwargs):
        calls.append(deepcopy(kwargs))
        raw = replies.pop(0)
        if protocol == "openai":
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=raw), finish_reason="stop")])
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=raw)], stop_reason="end_turn")

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                             messages=SimpleNamespace(create=create))
    provider = ExtractionLLMProvider(model="test", api_key="test", api_base="http://unused",
                                      protocol=protocol, client=client)
    messages = [{"role": "system", "content": "Return one JSON action"},
                {"role": "user", "content": "task"}]
    value = provider.generate_typed_messages(messages, FetchAction, max_retries=3,
                                             on_messages=lambda m: saved.append(deepcopy(m)))
    assert value.action == "cannot_execute" and len(calls) == 3
    assert len(messages) == 2  # Caller-owned inputs are immutable.
    resumed = saved[-1] + [{"role": "user", "content": "action feedback"}]
    provider.generate_typed_messages(resumed, FetchAction)
    for previous, current in zip(calls, calls[1:]):
        assert current["messages"][:len(previous["messages"])] == previous["messages"]
        assert current.get("system") == previous.get("system")
    assert sum("validation_errors" in m["content"] for m in resumed) == 2


def test_typed_messages_capacity_failure_keeps_history_and_does_not_call_sdk():
    messages = [{"role": "system", "content": "JSON"}, {"role": "user", "content": "large task" * 100}]
    provider = ExtractionLLMProvider(model="test", api_key="test", api_base="http://unused")
    provider.context_window_tokens = 10
    provider._complete = lambda *_a: pytest.fail("over-capacity request must not be sent")
    saved = []
    with pytest.raises(ExtractionLLMError) as exc:
        provider.generate_typed_messages(messages, _Result, on_messages=saved.append)
    assert exc.value.code == "context_capacity" and saved == [messages]
    assert provider._dialogue_messages is None


def test_provider_usage_includes_anthropic_cached_input_and_preserves_unknown():
    from dataswarm.knowledge.engine.knowledge.extraction_llm import _usage_counts

    usage = _usage_counts(SimpleNamespace(input_tokens=10, output_tokens=5,
        cache_read_input_tokens=80, cache_creation_input_tokens=20), "anthropic")
    assert usage == {"input_tokens": 110, "output_tokens": 5, "cache_read_tokens": 80, "cache_write_tokens": 20}
    assert _usage_counts(SimpleNamespace(input_tokens=10, output_tokens=5), "anthropic")["cache_read_tokens"] is None
    usage = _usage_counts(SimpleNamespace(prompt_tokens=100, completion_tokens=5,
        prompt_tokens_details=SimpleNamespace(cached_tokens=80)), "openai")
    assert usage["input_tokens"] == 100 and usage["cache_read_tokens"] == 80


class _FakeAnthropic:
    def __init__(self, replies: list[list[SimpleNamespace]]):
        self._replies = list(replies)
        self.calls: list[dict] = []

    @property
    def messages(self):
        return self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=self._replies.pop(0))


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _thinking(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="thinking", text=text)


def test_anthropic_protocol_filters_thinking_blocks():
    client = _FakeAnthropic([[_thinking("reasoning..."), _text_block('{"assets": [{"title": "退款口径"}]}')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    result = provider.generate_typed("prompt", _Result, temperature=0, max_retries=1)
    assert result.assets[0].title == "退款口径"
    # Anthropic 协议必填 max_tokens：缺省回退 8192（Semantica 同款约定）
    assert provider.max_tokens is None and client.calls[0]["max_tokens"] == 8192


def test_reasoning_only_truncation_is_recorded_and_not_retried():
    client = _FakeAnthropic([
        [_thinking("long hidden reasoning")],
        [_text_block('{"assets": [{"title": "支付日期"}]}')],
    ])
    # Attach the provider stop reason used by Anthropic when the completion cap
    # is consumed before a text block is emitted.
    original_create = client.create

    def create(**kwargs):
        response = original_create(**kwargs)
        response.stop_reason = "max_tokens" if len(client.calls) == 1 else "end_turn"
        return response
    client.create = create
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/",
                                     protocol="anthropic", client=client)
    with pytest.raises(ExtractionLLMError) as excinfo:
        provider.generate_typed("prompt", _Result, max_retries=2)
    assert "output truncated" in str(excinfo.value)
    assert provider.last_completion.truncated is True
    assert len(client.calls) == 1  # 截断不进重试循环；拆批重试由 _extract_batch_with_split 承担


def test_disable_thinking_opt_in_injects_and_falls_back_on_rejection():
    """显式 opt-in 才注入禁思考参数；网关 400/422 拒收时剥掉参数重发一次。"""
    client = _FakeAnthropic([[_text_block('{"assets": [{"title": "支付日期"}]}')],
                             [_text_block('{"assets": [{"title": "回退"}]}')]])
    original_create = client.create

    def create(**kwargs):
        response = original_create(**kwargs)
        response.stop_reason = "end_turn"
        return response
    client.create = create
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/",
                                     protocol="anthropic", client=client, disable_thinking=True)
    provider._reasoning_kwargs = lambda: {"thinking": {"type": "disabled"}}
    provider.generate_typed("p", _Result)
    assert client.calls[0]["thinking"] == {"type": "disabled"}

    class _Rejecting:
        def __init__(self, inner):
            self._inner, self.calls = inner, []

        @property
        def messages(self):
            return self

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if "thinking" in kwargs:
                class _Reject(Exception):
                    status_code = 400
                raise _Reject("unexpected field: thinking")
            response = SimpleNamespace(content=[_text_block('{"assets": []}')], stop_reason="end_turn")
            return response

    rejecting = _Rejecting(client)
    provider2 = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/",
                                      protocol="anthropic", client=rejecting, disable_thinking=True)
    provider2._reasoning_kwargs = lambda: {"thinking": {"type": "disabled"}}
    provider2.generate_typed("p", _Result)
    assert "thinking" in rejecting.calls[0] and "thinking" not in rejecting.calls[1]


def test_anthropic_temperature_travels_via_extra_body_never_typed():
    """anthropic>=1.0 把 temperature 移出 ``messages.create`` 签名（wire 未变，采样键须走 extra_body）。

    typed 双写也不允许：0.x 下 extra_body 会静默覆盖 typed 值，语义骗人。
    """
    client = _FakeAnthropic([[_text_block('{"assets": []}')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/",
                                     protocol="anthropic", client=client)
    provider._reasoning_kwargs = lambda: {}
    provider.generate_typed("p", _Result, temperature=0.0)
    kwargs = client.calls[0]
    assert "temperature" not in kwargs
    assert kwargs["extra_body"]["temperature"] == 0.0
    assert kwargs["extra_body"]["response_format"] == {"type": "json_object"}


def test_anthropic_bare_retry_keeps_temperature_strips_optional_controls():
    """400/422 裸重试剥掉可选控制（thinking / response_format），但 temperature 是核心
    采样参数：既有行为是裸重试仍携带（原 typed 携带），改走 extra_body 后保持不变。"""

    class _Reject(Exception):
        status_code = 400

    class _Rejecting:
        def __init__(self):
            self.calls = []

        @property
        def messages(self):
            return self

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if "thinking" in kwargs:
                raise _Reject("unexpected field: thinking")
            return SimpleNamespace(content=[_text_block('{"assets": []}')], stop_reason="end_turn")

    rejecting = _Rejecting()
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/",
                                     protocol="anthropic", client=rejecting)
    provider._reasoning_kwargs = lambda: {"thinking": {"type": "disabled"}}
    provider.generate_typed("p", _Result)
    assert len(rejecting.calls) == 2
    first, bare = rejecting.calls
    assert first["thinking"] == {"type": "disabled"}
    assert first["extra_body"]["response_format"] == {"type": "json_object"}
    assert first["extra_body"]["temperature"] == 0.0
    assert "thinking" not in bare
    assert "response_format" not in bare.get("extra_body", {})
    assert bare["extra_body"]["temperature"] == 0.0
    assert "temperature" not in bare


def test_default_provider_disables_thinking(monkeypatch):
    """蒸馏与对话共用默认 LLM，思考恒禁用（思考块吃 JSON 输出预算）。"""
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    from dataswarm.knowledge.engine.knowledge import extraction_llm
    monkeypatch.setattr(extraction_llm, "_config_node", lambda: {})
    for key in ("KNOWLEDGE_EXTRACT_MODEL", "KNOWLEDGE_EXTRACT_API_KEY",
                "KNOWLEDGE_EXTRACT_API_BASE", "KNOWLEDGE_EXTRACT_CLIENT_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(metrics_llm, "load_llm_config",
                        lambda: {"model_name": "m", "api_key": "k", "api_base": "http://gw/",
                                 "client_provider": "Anthropic"})
    provider = build_default_provider()
    assert provider.disable_thinking is True


def test_load_llm_config_resolves_env_placeholders(tmp_path, monkeypatch):
    """发布模板形态（exe 首装）：config 存 ${VAR} 占位符、真值在 config/.env。

    对话侧经 resolve_env_vars 展开后正常；本链路若不展开会拿字面量请求网关
    （APIConnectionError，2026-11-03 exe L2 深化失败根因）。
    """
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    monkeypatch.setenv("DW_TEST_MODEL_NAME", "m-env")
    monkeypatch.setenv("DW_TEST_API_BASE", "http://env/")
    monkeypatch.setenv("DW_TEST_API_KEY", "sk-env")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "models:\n"
        "  defaults:\n"
        "    - model_client_config:\n"
        "        model_name: ${DW_TEST_MODEL_NAME}\n"
        "        api_base: ${DW_TEST_API_BASE}\n"
        "        api_key: ${DW_TEST_API_KEY}\n"
        "        client_provider: ${DW_TEST_PROVIDER:-OpenAI}\n",
        encoding="utf-8")
    out = metrics_llm.load_llm_config(str(cfg))
    assert out["model_name"] == "m-env"
    assert out["api_base"] == "http://env/"
    assert out["api_key"] == "sk-env"
    assert out["client_provider"] == "OpenAI"  # ${VAR:-default} 语义


def test_load_llm_config_prefers_is_default_entry(tmp_path):
    """对话主模型是 is_default=True 的条目，深化同样取它（而非列表首位）。"""
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "models:\n"
        "  defaults:\n"
        "    - model_client_config:\n"
        "        model_name: m-first\n"
        "        api_base: http://first/\n"
        "        api_key: sk-first\n"
        "    - model_client_config:\n"
        "        model_name: m-default\n"
        "        api_base: http://default/\n"
        "        api_key: sk-default\n"
        "      is_default: true\n",
        encoding="utf-8")
    out = metrics_llm.load_llm_config(str(cfg))
    assert out["model_name"] == "m-default"
    assert out["api_key"] == "sk-default"


def test_config_node_resolves_env_placeholders(tmp_path, monkeypatch):
    """knowledge_extraction 专用通道节点同样支持 ${VAR} 占位符。"""
    from dataswarm.knowledge.engine.knowledge import extraction_llm
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    monkeypatch.setenv("DW_TEST_DEDICATED_KEY", "sk-node")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "knowledge_extraction:\n"
        "  model_name: node-model\n"
        "  api_base: http://node/\n"
        "  api_key: ${DW_TEST_DEDICATED_KEY}\n",
        encoding="utf-8")
    monkeypatch.setattr(metrics_llm, "default_config_path", lambda: cfg)
    node = extraction_llm._config_node()
    assert node["api_key"] == "sk-node"
    assert node["api_base"] == "http://node/"


def test_dedicated_channel_requires_complete_triple(monkeypatch, capsys):
    """专用通道整通道替换：三键配全才生效，半混合回落默认并 stderr 警告。"""
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    from dataswarm.knowledge.engine.knowledge import extraction_llm
    monkeypatch.setattr(extraction_llm, "_config_node", lambda: {})
    monkeypatch.setattr(metrics_llm, "load_llm_config",
                        lambda: {"model_name": "default-model", "api_key": "k0",
                                 "api_base": "http://default/", "client_provider": "OpenAI"})
    # 半混合：只有模型与网关、缺 key → 整组忽略，回落默认 + 警告
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_MODEL", "dedicated-model")
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_API_BASE", "http://dedicated/")
    assert build_default_provider().model == "default-model"
    assert "整通道不生效" in capsys.readouterr().err
    # 三键配全 → 整通道生效（client_provider 缺省按 OpenAI 协议）
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_API_KEY", "k1")
    provider = build_default_provider()
    assert provider.model == "dedicated-model"
    assert provider.api_base == "http://dedicated/" and provider.api_key == "k1"
    assert provider.protocol == "openai"


def test_dedicated_channel_env_overrides_node(monkeypatch):
    """env 组优先于 config 节点；节点配全且 env 缺时节点生效。"""
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    from dataswarm.knowledge.engine.knowledge import extraction_llm
    monkeypatch.setattr(metrics_llm, "load_llm_config",
                        lambda: {"model_name": "default-model", "api_key": "k0",
                                 "api_base": "http://default/", "client_provider": "OpenAI"})
    monkeypatch.setattr(extraction_llm, "_config_node",
                        lambda: {"model_name": "node-model", "api_key": "kn",
                                 "api_base": "http://node/", "client_provider": "Anthropic"})
    for key in ("KNOWLEDGE_EXTRACT_MODEL", "KNOWLEDGE_EXTRACT_API_KEY", "KNOWLEDGE_EXTRACT_API_BASE"):
        monkeypatch.delenv(key, raising=False)
    assert build_default_provider().model == "node-model"
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_MODEL", "env-model")
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_API_KEY", "ke")
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_API_BASE", "http://env/")
    assert build_default_provider().model == "env-model"


def _clean_extract_env(monkeypatch):
    """清空 KNOWLEDGE_EXTRACT_* env，让专用通道只取决于 config 节点。"""
    for key in ("KNOWLEDGE_EXTRACT_MODEL", "KNOWLEDGE_EXTRACT_API_KEY",
                "KNOWLEDGE_EXTRACT_API_BASE", "KNOWLEDGE_EXTRACT_CLIENT_PROVIDER",
                "KNOWLEDGE_EXTRACT_ENABLE_THINKING"):
        monkeypatch.delenv(key, raising=False)


def test_enable_thinking_from_node(monkeypatch):
    """思考开关缺省关（既有禁用语义）；节点 enable_thinking 开启后不再禁用。"""
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    from dataswarm.knowledge.engine.knowledge import extraction_llm
    monkeypatch.setattr(metrics_llm, "load_llm_config",
                        lambda: {"model_name": "default-model", "api_key": "k0",
                                 "api_base": "http://default/", "client_provider": "OpenAI"})
    _clean_extract_env(monkeypatch)
    monkeypatch.setattr(extraction_llm, "_config_node",
                        lambda: {"model_name": "node-model", "api_key": "kn", "api_base": "http://node/"})
    assert build_default_provider().disable_thinking is True
    monkeypatch.setattr(extraction_llm, "_config_node",
                        lambda: {"model_name": "node-model", "api_key": "kn",
                                 "api_base": "http://node/", "enable_thinking": True})
    assert build_default_provider().disable_thinking is False
    # 宽松解析：yaml 布尔以外的真值形态同样认
    monkeypatch.setattr(extraction_llm, "_config_node",
                        lambda: {"model_name": "node-model", "api_key": "kn",
                                 "api_base": "http://node/", "enable_thinking": "true"})
    assert build_default_provider().disable_thinking is False


def test_enable_thinking_from_env(monkeypatch):
    """env 组的思考开关同样生效（三键配全时）。"""
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    from dataswarm.knowledge.engine.knowledge import extraction_llm
    monkeypatch.setattr(metrics_llm, "load_llm_config",
                        lambda: {"model_name": "default-model", "api_key": "k0",
                                 "api_base": "http://default/", "client_provider": "OpenAI"})
    monkeypatch.setattr(extraction_llm, "_config_node", lambda: {})
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_MODEL", "env-model")
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_API_KEY", "ke")
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_API_BASE", "http://env/")
    for key in ("KNOWLEDGE_EXTRACT_CLIENT_PROVIDER", "KNOWLEDGE_EXTRACT_ENABLE_THINKING"):
        monkeypatch.delenv(key, raising=False)
    assert build_default_provider().disable_thinking is True
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_ENABLE_THINKING", "true")
    assert build_default_provider().disable_thinking is False


def test_extraction_config_save_read_clear_roundtrip(tmp_path, monkeypatch):
    """save 写节点 / read 报状态 / clear 回落；save 缺三键拒绝。"""
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    from dataswarm.knowledge.engine.knowledge import extraction_llm
    cfg = tmp_path / "knowledge.yaml"
    cfg.write_text("models:\n  defaults: []\n", encoding="utf-8")
    monkeypatch.setattr(metrics_llm, "default_config_path", lambda: cfg)
    _clean_extract_env(monkeypatch)

    state = extraction_llm.read_extraction_config()
    assert state["configured"] is False and state["env_override"] is False

    state = extraction_llm.save_extraction_config({
        "model_name": "m1", "api_key": "k1", "api_base": "http://gw/",
        "client_provider": "Anthropic", "enable_thinking": True})
    assert state["configured"] is True and state["env_override"] is False
    assert state["config"]["model_name"] == "m1"
    assert state["config"]["enable_thinking"] is True
    assert "knowledge_extraction" in cfg.read_text(encoding="utf-8")
    # 写入后 provider 整通道走节点配置（含思考开关）
    provider = build_default_provider()
    assert provider.model == "m1" and provider.protocol == "anthropic"
    assert provider.disable_thinking is False

    with pytest.raises(ValueError):
        extraction_llm.save_extraction_config({"model_name": "m2"})

    state = extraction_llm.clear_extraction_config()
    assert state["configured"] is False
    assert "knowledge_extraction" not in cfg.read_text(encoding="utf-8")
    # 清除后回落对话主模型
    monkeypatch.setattr(metrics_llm, "load_llm_config",
                        lambda: {"model_name": "default-model", "api_key": "k0",
                                 "api_base": "http://default/", "client_provider": "OpenAI"})
    assert build_default_provider().model == "default-model"


def test_openai_empty_reasoning_response_is_classified():
    class _Choice:
        finish_reason = "length"
        message = SimpleNamespace(content="", reasoning_content="thinking")

    class _FakeOpenAI:
        @property
        def chat(self):
            return self

        @property
        def completions(self):
            return self

        def create(self, **_kwargs):
            return SimpleNamespace(choices=[_Choice()])

    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/",
                                     client=_FakeOpenAI())
    with pytest.raises(ExtractionLLMError) as excinfo:
        provider.generate_typed("p", _Result)
    assert provider.last_completion.truncated is True
    assert "finish_reason=length" in str(excinfo.value)


def test_failed_batch_is_split_into_independent_evidence_units():
    class Provider:
        def generate_typed(self, prompt, schema, **_kwargs):
            if prompt.count("[EVIDENCE") > 1:
                raise ExtractionLLMError("output truncated", truncated=True)
            return schema.model_validate({"assets": []})

    rows = [{"evidence_id": "e1", "start": 0, "end": 10, "text": "first"},
            {"evidence_id": "e2", "start": 10, "end": 20, "text": "second"}]
    leaves = documents._run_batch_leaves(
        Provider(), "header\nEvidence:", _Result, rows)
    assert len(leaves) == 2
    assert all(result is not None and failure is None for _batch, result, failure in leaves)


def test_run_batch_leaves_returns_single_leaf_on_success():
    class Provider:
        def __init__(self):
            self.calls = 0

        def generate_typed(self, prompt, schema, **_kwargs):
            self.calls += 1
            return schema.model_validate({"assets": [{"title": "退款口径"}]})

    rows = [{"evidence_id": "e1", "start": 0, "end": 10, "text": "first"}]
    provider = Provider()
    leaves = documents._run_batch_leaves(provider, "head", _Result, rows)
    assert leaves == [(rows, leaves[0][1], None)]
    assert provider.calls == 1


def test_bare_list_reply_is_wrapped_into_first_list_field():
    client = _FakeAnthropic([[_text_block('[{"title": "省份归属"}]')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    assert provider.generate_typed("p", _Result).assets[0].title == "省份归属"


def test_action_reply_only_unwraps_one_object_and_never_becomes_findings():
    from dataswarm.knowledge.engine.analysis.contracts import FetchAction

    raw = '[{"action":"complete_task","reason":"已有证据足够","evidence_refs":["e"]}]'
    payload = ExtractionLLMProvider._load_payload(raw, FetchAction)
    assert FetchAction.model_validate(payload).action == "complete_task"
    for raw in ['[{"action":"complete_task"},{"action":"propose_query"}]', '["a","b"]', '[]']:
        with pytest.raises(ExtractionLLMError, match="exactly one action"):
            ExtractionLLMProvider._load_payload(raw, FetchAction)


def test_worker_static_prefix_is_separate_from_mutable_tail_for_both_transports():
    from dataswarm.knowledge.engine.analysis.contracts import FetchAction

    client = _FakeAnthropic([[_text_block('{"action":"cannot_execute","reason":"first"}')],
                             [_text_block('{"action":"cannot_execute","reason":"second"}')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    provider.stable_prefix = "Stable JSON contract"
    for remaining in [120, 100]:
        provider.generate_typed(provider.stable_prefix + f'\nremaining={remaining}', FetchAction)
    assert client.calls[0]["system"] == client.calls[1]["system"] == provider.stable_prefix
    assert client.calls[0]["messages"] == [{"role": "user", "content": "\nremaining=120"}]
    assert client.calls[1]["messages"] == [{"role": "user", "content": "\nremaining=100"}]
    first = provider._messages(provider.stable_prefix + "first")
    second = provider._messages(provider.stable_prefix + "second")
    assert first[0] == second[0] and first[1] != second[1]


def test_fenced_and_prose_wrapped_reply_is_parsed():
    client = _FakeAnthropic([[_text_block('好的，结果如下：\n```json\n{"assets": [{"title": "x"}]}\n```\n以上。')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    assert provider.generate_typed("p", _Result).assets[0].title == "x"


def test_invalid_reply_is_fed_back_and_retried():
    client = _FakeAnthropic([[_text_block('{"assets": [{"wrong": 1}]}')],
                             [_text_block('{"assets": [{"title": "ok"}]}')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    result = provider.generate_typed("prompt", _Result, max_retries=2)
    assert result.assets[0].title == "ok"
    assert len(client.calls) == 2
    assert "not valid" in client.calls[1]["messages"][0]["content"]
    feedback = client.calls[1]["messages"][0]["content"]
    assert "assets[0].title" in feedback and "Field required" in feedback


def test_action_retry_feedback_names_action_field_and_object_items():
    from dataswarm.knowledge.engine.analysis.contracts import FetchAction

    # 评测实测形态：漏 action、findings 写成字符串
    client = _FakeAnthropic([[_text_block('{"findings": ["销售额下降"]}')],
                             [_text_block('{"action":"cannot_execute","reason":"ok"}')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    assert provider.generate_typed("prompt", FetchAction, max_retries=2).action == "cannot_execute"
    feedback = client.calls[1]["messages"][0]["content"]
    assert '"action" field' in feedback and "not strings" in feedback


def test_extraction_feedback_has_no_action_hint():
    client = _FakeAnthropic([[_text_block('{"assets": [{"wrong": 1}]}')],
                             [_text_block('{"assets": [{"title": "ok"}]}')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    provider.generate_typed("prompt", _Result, max_retries=2)
    assert '"action" field' not in client.calls[1]["messages"][0]["content"]


def test_single_action_failure_keeps_field_errors_after_retries():
    from dataswarm.knowledge.engine.analysis.contracts import FetchAction

    client = _FakeAnthropic([[_text_block('[{"action":"cannot_execute"},{"action":"cannot_execute"}]')]] * 2)
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    with pytest.raises(ExtractionLLMError) as failure:
        provider.generate_typed("prompt", FetchAction, max_retries=2)
    assert [e["code"] for e in failure.value.errors] == ["single_action_required"]


def test_typed_validation_error_reaches_worker_recovery_without_model_input():
    from dataswarm.knowledge.engine.analysis.recovery import model_failure

    client = _FakeAnthropic([[_text_block('{"assets": [{"title": {"secret": "private-value"}}]}')]])
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    with pytest.raises(ExtractionLLMError) as failure:
        provider.generate_typed("prompt", _Result, max_retries=1)
    feedback = model_failure(failure.value)
    assert feedback["errors"][0]["path"] == "assets[0].title"
    assert feedback["errors"][0]["code"] == "string_type"
    assert "private-value" not in str(failure.value) + str(feedback)


def test_exhausted_retries_raise_with_last_error():
    client = _FakeAnthropic([[_text_block("not json")]] * 3)
    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", protocol="anthropic", client=client)
    with pytest.raises(ExtractionLLMError) as excinfo:
        provider.generate_typed("p", _Result, max_retries=3)
    assert "typed extraction failed after 3 attempts" in str(excinfo.value)


def test_openai_gateway_html_error_page_fails_loudly():
    """new-api 503 返回 HTML 错误页，openai SDK 会静默解析成 str——必须大声失败。"""
    class _FakeOpenAI:
        @property
        def chat(self):
            return self

        @property
        def completions(self):
            return self

        def create(self, **_kwargs):
            return "<!doctype html><html>New API error page</html>"

    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/", client=_FakeOpenAI())
    with pytest.raises(ExtractionLLMError) as excinfo:
        provider.generate_typed("p", _Result)
    assert "non-chat payload" in str(excinfo.value)


def test_build_default_provider_follows_client_provider_config(monkeypatch):
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    from dataswarm.knowledge.engine.knowledge import extraction_llm
    monkeypatch.setattr(extraction_llm, "_config_node", lambda: {})
    for key in ("KNOWLEDGE_EXTRACT_MODEL", "KNOWLEDGE_EXTRACT_API_KEY",
                "KNOWLEDGE_EXTRACT_API_BASE", "KNOWLEDGE_EXTRACT_CLIENT_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(metrics_llm, "load_llm_config",
                        lambda: {"model_name": "m", "api_key": "k", "api_base": "http://gw/",
                                 "client_provider": "Anthropic"})
    provider = build_default_provider()
    assert provider.protocol == "anthropic"
    monkeypatch.setattr(metrics_llm, "load_llm_config",
                        lambda: {"model_name": "m", "api_key": "k", "api_base": "http://gw/"})
    assert build_default_provider().protocol == "openai"  # 缺省按 OpenAI 协议


def test_openai_base_url_appends_v1_for_origin_form():
    """openai SDK 的 base_url 是完整前缀（拼 /chat/completions 不自动加 /v1）——
    网关 origin 形态必须显式补 /v1，否则打到 HTML 404 页。"""
    cases = [("http://1.2.3.4:3000/", "http://1.2.3.4:3000/v1"),
             ("http://1.2.3.4:3000", "http://1.2.3.4:3000/v1"),
             ("https://api.openai.com/v1", "https://api.openai.com/v1"),
             ("http://gw:3000/openai", "http://gw:3000/openai")]
    for raw, expected in cases:
        provider = ExtractionLLMProvider(model="m", api_key="k", api_base=raw)
        built = provider._make_openai_client()
        assert str(built.base_url).rstrip("/") == expected, raw


def test_ensure_json_keyword_appends_hint_when_missing():
    from dataswarm.knowledge.engine.knowledge.extraction_llm import _ensure_json_keyword
    # 不含 "json" 的 prompt 追加后缀（DashScope/Qwen json_object 模式要求）
    patched = _ensure_json_keyword("Extract assets from the evidence below.")
    assert "json" in patched.lower() and patched.startswith("Extract assets")
    # 已含 "JSON"（任意大小写）时原样返回，不重复追加
    assert _ensure_json_keyword("Output ONLY JSON per schema") == "Output ONLY JSON per schema"


def test_generate_typed_guarantees_json_keyword_in_prompt():
    sent = []

    class _Choice:
        finish_reason = "stop"
        message = SimpleNamespace(content='{"assets": [{"title": "t"}]}', reasoning_content="")

    class _FakeOpenAI:
        @property
        def chat(self):
            return self

        @property
        def completions(self):
            return self

        def create(self, **kwargs):
            sent.append(kwargs["messages"][0]["content"])
            return SimpleNamespace(choices=[_Choice()])

    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/",
                                     client=_FakeOpenAI())
    provider.generate_typed("plain prompt without the magic word", _Result)
    assert "json" in sent[0].lower()


def test_openai_completion_records_elapsed_ms():
    class _Choice:
        finish_reason = "stop"
        message = SimpleNamespace(content='{"assets": [{"title": "t"}]}', reasoning_content="")

    class _FakeOpenAI:
        @property
        def chat(self):
            return self

        @property
        def completions(self):
            return self

        def create(self, **_kwargs):
            return SimpleNamespace(choices=[_Choice()])

    provider = ExtractionLLMProvider(model="m", api_key="k", api_base="http://gw/",
                                     client=_FakeOpenAI())
    provider.generate_typed("prompt mentioning json", _Result)
    assert isinstance(provider.last_completion.elapsed_ms, int)
    assert provider.last_completion.elapsed_ms >= 0
