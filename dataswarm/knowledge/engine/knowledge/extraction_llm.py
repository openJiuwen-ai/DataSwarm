# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The engine's one LLM client, with a local typed-validation loop.

Every model call in the engine goes through ``ExtractionLLMProvider``:
document extraction and schema derivation (``generate_typed``), the analysis
worker (``generate_typed_messages``), and the single-shot JSON calls of term
disambiguation, metric SQL generation and intent parsing (``complete``, via
``metrics.llm.call_llm_sync``). Model settings come from the engine's own
``knowledge.yaml`` through ``metrics.llm.load_llm_config``;
``provider_from_config`` is the one place that turns them into a client.

The client talks to the openai/anthropic SDKs directly: the gateway in this
deployment only exposes an Anthropic channel for the default model, and its
OpenAI endpoint answers 503 with an HTML error page that the openai SDK
silently returns as ``str``. The extraction schema is owned by this project
anyway, so the typed loop (JSON coerce → pydantic validate → feed the error
back once) is kept here instead of Semantica's repair loop.
"""
from __future__ import annotations

import json
import os
import re
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Type, get_origin

from pydantic import BaseModel, ValidationError

import json_repair

from dataswarm.knowledge.engine.common.validation_feedback import json_error, validation_errors

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
_JSON_HINT_RE = re.compile(r"json", re.IGNORECASE)

# Capped-wire thinking budget: env KNOWLEDGE_EXTRACT_THINKING_BUDGET,
# invalid values fall back to the default, floor clamped to 256.
_DEFAULT_THINKING_BUDGET = 2048
_MIN_THINKING_BUDGET = 256


class ExtractionLLMError(RuntimeError):
    """LLM extraction call failed (protocol error / unparseable / invalid)."""

    def __init__(self, message: str, *, truncated: bool = False, code: str = "provider_error",
                 errors: list[dict] | None = None):
        super().__init__(message)
        self.truncated = truncated
        self.code = "output_truncated" if truncated else code
        self.errors = errors or []


@dataclass(frozen=True)
class CompletionInfo:
    protocol: str
    stop_reason: str = ""
    finish_reason: str = ""
    thinking_chars: int = 0
    thinking_mode: str = ""
    text_chars: int = 0
    truncated: bool = False
    output_tokens: int | None = None
    input_tokens: int | None = None
    elapsed_ms: int = 0
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None


def _usage_counts(usage: Any, protocol: str) -> dict:
    """Normalize provider usage without treating missing cache telemetry as zero hits."""
    if usage is None:
        return {}
    if protocol == "anthropic":
        raw_input = getattr(usage, "input_tokens", None)
        read = getattr(usage, "cache_read_input_tokens", None)
        write = getattr(usage, "cache_creation_input_tokens", None)
        # Anthropic input_tokens excludes cache reads and cache creation.
        total_input = raw_input + (read or 0) + (write or 0) if raw_input is not None else None
        return {"input_tokens": total_input, "output_tokens": getattr(usage, "output_tokens", None),
                "cache_read_tokens": read, "cache_write_tokens": write}
    details = getattr(usage, "prompt_tokens_details", None)
    return {"input_tokens": getattr(usage, "prompt_tokens", None),
            "output_tokens": getattr(usage, "completion_tokens", None),
            "cache_read_tokens": getattr(details, "cached_tokens", None)}


def _ensure_json_keyword(prompt: str) -> str:
    """DashScope/Qwen 系网关在 ``json_object`` 模式下要求消息文本中出现 "json" 关键字。

    当前抽取 prompt 恰好含 "JSON schema" 字样属于隐式依赖，措辞调整后网关会 400。
    显式兜底：不含时追加一句。
    """
    if _JSON_HINT_RE.search(prompt):
        return prompt
    return prompt + "\n\nRespond with a valid json object matching the requested schema."


def _optional_kwargs_rejected(exc: Exception) -> bool:
    """Whether to strip the optional kwargs and retry bare.

    Any 400/422 qualifies: gateway error text is unreliable (HTML error pages,
    silently swallowed fields — see findings F-032), so a keyword match on the
    message would miss real rejections. Stripping costs at most one extra
    fast-failing call before the original error is re-raised.
    """
    status = getattr(exc, "status_code", None)
    return status in {400, 422}


def _loads_lenient(text: str) -> Any:
    """Parse LLM JSON output tolerantly.

    Tolerance is delegated to ``json_repair`` (the standard open-source fixer
    for LLM output: trailing commas, unescaped quotes, unclosed brackets,
    truncation, fences, single quotes...); a None result means unparseable
    and surfaces as JSONDecodeError so the retry loop can feed it back.
    """
    payload = json_repair.loads(text)
    if payload is None:
        raise json.JSONDecodeError("unparseable LLM output", text, 0)
    return payload


def _is_list_field(field: Any) -> bool:
    return get_origin(getattr(field, "annotation", None)) is list


class ExtractionLLMProvider:
    """Single ``generate_typed`` method, duck-typed for ``documents.extract_candidates``.

    Thinking governance: with ``disable_thinking`` on, every request carries
    the dialect-mapped capped wire (minimal-effort budgeted thinking) — never
    a disable request, which self-hosted gateways widely ignore. Truncated
    attempts are never retried here; the batch splitter in ``documents``
    owns post-truncation recovery (per-batch checkpoint resume).
    """

    def __init__(self, *, model: str, api_key: str, api_base: str, protocol: str = "openai",
                 max_tokens: int | None = None, timeout_s: int = 300, client: Any = None,
                 disable_thinking: bool = False, endpoint_profile: str | None = None,
                 verify_ssl: bool = True, sdk_retries: int = 0):
        """Args:
            model: model name at the gateway.
            api_key / api_base: gateway credentials; ``api_base`` must be http(s).
            protocol: "anthropic" (/v1/messages) or "openai" (/v1/chat/completions).
            max_tokens: completion cap, including reasoning on models that share
                its budget. Defaults to 8192 for both protocols.
            timeout_s: per-request timeout.
            client: optional injected client for tests; built lazily otherwise.
            disable_thinking: reasoning control via the platform's dialect
                mapping; off by default — extraction runs with the model's
                native reasoning behaviour. With it on, every request asks
                for minimal-effort budgeted thinking (capped wire) instead
                of disable: light thinking is acceptable, and gateways that
                ignore disable requests are common in self-hosted
                deployments.
            verify_ssl: verify the gateway's TLS certificate; False only for
                self-signed internal gateways (``verify_ssl`` of the model entry).
            sdk_retries: SDK-level retries of transient failures (connection
                drops, 429, 5xx). 0 for extraction: ``schema_enrichment`` owns
                the retry ladder with backoff, a second layer would multiply calls.
        """
        if not model or not api_key or not api_base:
            raise ValueError("model, api_key and api_base are required")
        if protocol not in {"anthropic", "openai"}:
            raise ValueError(f"unsupported protocol: {protocol}")
        self.model, self.api_key, self.api_base = model, api_key, api_base
        self.protocol, self.max_tokens, self.timeout_s = protocol, max_tokens, timeout_s
        self.output_budget = max_tokens if max_tokens is not None else 8192
        if self.output_budget <= 0:
            raise ValueError("max_tokens must be positive")
        self.disable_thinking, self.endpoint_profile = disable_thinking, endpoint_profile
        self.verify_ssl, self.sdk_retries = verify_ssl, max(0, int(sdk_retries))
        self._injected_client = client
        self.last_completion = CompletionInfo(protocol=protocol)
        self.completions: list[CompletionInfo] = []
        self.before_request = None
        self.stable_prefix = ""
        self._dialogue_messages: list[dict] | None = None
        self.context_window_tokens: int | None = None

    def _messages(self, prompt: str) -> list[dict]:
        """Separate an immutable worker contract from per-request data at the tail."""
        if self._dialogue_messages is not None:
            return deepcopy(self._dialogue_messages)
        if self.stable_prefix and prompt.startswith(self.stable_prefix):
            return [{"role": "system", "content": self.stable_prefix},
                    {"role": "user", "content": prompt[len(self.stable_prefix):]}]
        return [{"role": "user", "content": prompt}]

    def generate_typed_messages(self, messages: list[dict], schema: Type[BaseModel], *,
                                max_retries: int = 1, temperature: float = 0.0,
                                on_messages=None) -> BaseModel:
        """Append typed replies and repair exchanges without rewriting sent messages.

        on_messages persists the complete append-only list before each request
        and after each response; the caller retains ownership across failures.
        Existing string-based extraction callers are unaffected.
        """
        if self._dialogue_messages is not None:
            raise ValueError("a provider cannot execute concurrent dialogue requests")
        self._dialogue_messages = deepcopy(messages)
        errors: list[dict] = []
        try:
            for attempt in range(max(1, max_retries)):
                if on_messages:
                    on_messages(deepcopy(self._dialogue_messages))
                serialized = json.dumps(self._dialogue_messages, ensure_ascii=False, default=str)
                if self.context_window_tokens is not None:
                    try:
                        import tiktoken

                        estimated = len(tiktoken.get_encoding("cl100k_base").encode(
                            serialized, disallowed_special=()))
                    except (ImportError, ValueError, OSError):
                        estimated = len(serialized.encode("utf-8"))
                    estimated += self.output_budget
                    if estimated > self.context_window_tokens:
                        raise ExtractionLLMError("worker dialogue exceeds context capacity; history retained",
                                                 code="context_capacity")
                raw = None
                try:
                    raw = self._complete(serialized, temperature)
                    value = schema.model_validate(self._load_payload(raw, schema))
                except ExtractionLLMError as exc:
                    if exc.truncated or exc.code not in {"empty_output", "invalid_output"}:
                        raise
                    errors = list(exc.errors) or [{"code": exc.code, "message": str(exc)}]
                except (json.JSONDecodeError, ValidationError) as exc:
                    errors = validation_errors(exc) if isinstance(exc, ValidationError) else [json_error(exc)]
                else:
                    self._dialogue_messages.append({"role": "assistant", "content": raw})
                    if on_messages:
                        on_messages(deepcopy(self._dialogue_messages))
                    return value
                if raw is not None:
                    self._dialogue_messages.append({"role": "assistant", "content": raw})
                self._dialogue_messages.append({"role": "user", "content": json.dumps(
                    {"validation_errors": errors}, ensure_ascii=False)})
                if on_messages:
                    on_messages(deepcopy(self._dialogue_messages))
                if attempt + 1 == max(1, max_retries):
                    raise ExtractionLLMError("typed dialogue validation failed", code="invalid_output", errors=errors)
            raise ExtractionLLMError("typed dialogue produced no action", code="invalid_output", errors=errors)
        finally:
            self._dialogue_messages = None

    def generate_typed(self, prompt: str, schema: Type[BaseModel], *,
                       temperature: float = 0.0, max_retries: int = 1) -> BaseModel:
        """Call the LLM and return output validated against ``schema``.

        Args:
            prompt: extraction prompt (already contains the JSON schema).
            schema: pydantic model to validate the reply against.
            temperature: passed through; extraction wants 0.0.
            max_retries: total attempts (>=1); validation errors are fed back.

        Returns:
            An instance of ``schema``.

        Raises:
            ExtractionLLMError: after all attempts fail. Truncated attempts
                are never retried here: the batch splitter in ``documents``
                owns post-truncation recovery (resume is per-batch
                checkpointed), so burning more tokens on a runaway reasoning
                attempt would only inflate cost.
        """
        prompt = _ensure_json_keyword(prompt)
        attempt_prompt, last_error, last_code = prompt, "", "invalid_output"
        errors: list[dict] = []
        attempts = max(1, max_retries)
        for _attempt in range(attempts):
            try:
                raw = self._complete(attempt_prompt, temperature)
                payload = self._load_payload(raw, schema)
                return schema.model_validate(payload)
            except ExtractionLLMError as exc:
                if exc.truncated or exc.code not in {"empty_output", "invalid_output"}:
                    raise
                # 保留本次失败的字段级错误，最终异常反映最后一次失败，而不是更早的或空的错误。
                last_error, last_code, errors = str(exc), exc.code, list(exc.errors)
            except (json.JSONDecodeError, ValidationError) as exc:
                errors = validation_errors(exc) if isinstance(exc, ValidationError) else [json_error(exc)]
                last_error, last_code = json.dumps(errors, ensure_ascii=False), "invalid_output"
            if last_error:
                # 动作类 schema 最常见的两个错误：漏 action 字段、列表元素写成字符串。
                command_hint = (" Include the required \"action\" field; items of list fields such as "
                                "findings are JSON objects, not strings.") if "action" in schema.model_fields else ""
                attempt_prompt = (f"{prompt}\n\nYour previous reply was not valid "
                                  f"({last_error}). Reply with ONLY one JSON object "
                                  "matching the schema. Fix the listed fields only; preserve valid values."
                                  + command_hint)
        raise ExtractionLLMError(f"typed extraction failed after {attempts} attempts: {last_error}",
                                 code=last_code, errors=errors)

    def complete(self, system_prompt: str, user_prompt: str, *, temperature: float = 0.0) -> str:
        """One request asking for a single JSON object; returns the reply text unparsed.

        Same transport, JSON constraint and failure rules as the typed paths
        (truncated, incomplete or empty replies raise ``ExtractionLLMError``);
        parsing and retries stay with the caller.
        """
        if self._dialogue_messages is not None:
            raise ValueError("a provider cannot execute concurrent dialogue requests")
        if not _JSON_HINT_RE.search(system_prompt):
            user_prompt = _ensure_json_keyword(user_prompt)
        messages = [{"role": "user", "content": user_prompt}]
        if system_prompt:
            messages.insert(0, {"role": "system", "content": system_prompt})
        self._dialogue_messages = messages
        try:
            return self._complete(user_prompt, temperature)
        finally:
            self._dialogue_messages = None

    # ------------------------------------------------------------------ calls
    def _complete(self, prompt: str, temperature: float) -> str:
        try:
            if self.protocol == "anthropic":
                return self._complete_anthropic(prompt, temperature)
            return self._complete_openai(prompt, temperature)
        except ExtractionLLMError:
            raise
        except Exception as exc:  # noqa: BLE001 — never expose credential-bearing SDK payloads
            status = getattr(exc, "status_code", None)
            raise ExtractionLLMError(f"extraction request failed: {type(exc).__name__}, status={status}") from exc

    def _reasoning_kwargs(self) -> dict:
        if not self.disable_thinking:
            return {}
        # Reuse the model/endpoint dialect mapping instead of guessing
        # `reasoning_effort` or `enable_thinking` from the transport alone.
        # Capped from the first request: disable requests are widely ignored by
        # self-hosted gateways, and light thinking is acceptable — so every
        # request asks for minimal-effort budgeted thinking instead.
        explicit_kwargs = {"reasoning": {"mode": "enabled", "effort": "minimal",
                                         "budget_tokens": self._thinking_budget()}}
        from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
        from openjiuwen.core.foundation.llm.reasoning import resolve_reasoning_plan
        from ..common.config import endpoint_profile_override
        plan = resolve_reasoning_plan(
            ModelClientConfig(client_provider="Anthropic" if self.protocol == "anthropic" else "OpenAI",
                              model_name=self.model, api_base=self.api_base, api_key=self.api_key,
                              endpoint_profile=self.endpoint_profile or endpoint_profile_override(self.api_base)),
            ModelRequestConfig(model=self.model), explicit_kwargs=explicit_kwargs)
        return {**plan.sdk_params, **({"extra_body": plan.extra_body} if plan.extra_body else {})}

    def _thinking_budget(self) -> int:
        """Capped-wire thinking budget (env ``KNOWLEDGE_EXTRACT_THINKING_BUDGET``).

        Defaults to 2048; invalid values fall back to the default; the floor is
        clamped to 256.
        """
        raw = (os.environ.get("KNOWLEDGE_EXTRACT_THINKING_BUDGET") or "").strip()
        try:
            value = int(raw) if raw else _DEFAULT_THINKING_BUDGET
        except ValueError:
            return _DEFAULT_THINKING_BUDGET
        return max(_MIN_THINKING_BUDGET, value)

    def _thinking_wire_mode(self) -> str:
        """Reasoning control on the wire of the request about to be sent.

        Returns:
            ``""`` (no control: thinking channel or bare fallback after a
            rejection) or ``"capped"`` (minimal-effort budgeted thinking).
        """
        if not self.disable_thinking:
            return ""
        return "capped"

    def _optional_kwargs(self) -> dict:
        """Generation-side JSON constraint plus optional reasoning suppression.

        ``response_format: json_object`` is applied where the gateway accepts
        it (verified on this deployment for both protocols); any 400/422
        strips the whole set once and retries bare — gateway error text is
        not trusted to name the offending field. json_repair on the parse
        side remains the safety net either way.
        """
        optional = dict(self._reasoning_kwargs())
        if self.protocol == "anthropic":
            # The anthropic SDK rejects unknown top-level params; extra_body
            # passes through into the request body for the gateway to convert.
            extra = optional.setdefault("extra_body", {})
            extra.setdefault("response_format", {"type": "json_object"})
        else:
            optional.setdefault("response_format", {"type": "json_object"})
        return optional

    def _complete_anthropic(self, prompt: str, temperature: float) -> str:
        client = self._injected_client or self._make_anthropic_client()
        kwargs: dict[str, Any] = {"model": self.model,
                                  "max_tokens": self.output_budget,
                                  "messages": self._messages(prompt)}
        if kwargs["messages"] and kwargs["messages"][0]["role"] == "system":
            kwargs["system"] = kwargs["messages"][0]["content"]
            kwargs["messages"] = kwargs["messages"][1:]
        optional = self._optional_kwargs()
        # anthropic>=1.0 removed temperature from messages.create's typed
        # signature (wire unchanged; sampling keys travel via extra_body on
        # every SDK generation). Never double-pass the typed form: on 0.x
        # extra_body silently overrides it.
        optional.setdefault("extra_body", {})["temperature"] = temperature
        wire_mode = self._thinking_wire_mode()
        kwargs.update(optional)
        t0 = time.perf_counter()
        try:
            if self.before_request:
                self.before_request(prompt)
            response = client.messages.create(**kwargs)
        except Exception as exc:
            # Private Anthropic shims often expose the messages path but reject
            # optional controls. Retry without them; never resend the same payload.
            if not optional or not _optional_kwargs_rejected(exc):
                raise
            for key in optional:
                kwargs.pop(key, None)
            # The bare retry carries no reasoning control. Temperature is core
            # sampling, not an optional control: keep it (merged via extra_body).
            kwargs["extra_body"] = {"temperature": temperature}
            wire_mode = ""
            if self.before_request:
                self.before_request(prompt)
            response = client.messages.create(**kwargs)
        stop_reason = str(getattr(response, "stop_reason", "") or "")
        blocks = getattr(response, "content", ()) or ()
        thinking_chars = sum(len(str(getattr(block, "thinking", "") or ""))
                             for block in blocks if getattr(block, "type", "") == "thinking")
        # Reasoning models prepend thinking blocks; only text blocks carry the answer.
        text = "".join(getattr(block, "text", "") for block in blocks
                       if getattr(block, "type", "") == "text")
        truncated = stop_reason in {"max_tokens", "length", "model_context_window_exceeded"}
        self.last_completion = CompletionInfo(self.protocol, stop_reason=stop_reason,
                                              thinking_chars=thinking_chars, text_chars=len(text),
                                              truncated=truncated, thinking_mode=wire_mode,
                                              **_usage_counts(getattr(response, "usage", None), self.protocol),
                                              elapsed_ms=int((time.perf_counter() - t0) * 1000))
        self.completions.append(self.last_completion)
        if truncated:
            raise ExtractionLLMError(f"anthropic output truncated: stop_reason={stop_reason}, "
                                     f"thinking_chars={thinking_chars}, text_chars={len(text)}", truncated=True)
        if stop_reason and stop_reason != "end_turn":
            raise ExtractionLLMError(f"anthropic incomplete response: stop_reason={stop_reason}")
        if not text.strip():
            raise ExtractionLLMError(f"anthropic response contains no text block "
                                     f"(stop_reason={stop_reason or 'unknown'}, "
                                     f"thinking_chars={thinking_chars})", code="empty_output")
        return text

    def _complete_openai(self, prompt: str, temperature: float) -> str:
        client = self._injected_client or self._make_openai_client()
        create_kwargs: dict[str, Any] = {"model": self.model, "temperature": temperature,
                                         "messages": self._messages(prompt)}
        create_kwargs["max_tokens"] = self.output_budget
        optional = self._optional_kwargs()
        wire_mode = self._thinking_wire_mode()
        create_kwargs.update(optional)
        t0 = time.perf_counter()
        try:
            if self.before_request:
                self.before_request(prompt)
            response = client.chat.completions.create(**create_kwargs)
        except Exception as exc:
            if not optional or not _optional_kwargs_rejected(exc):
                raise
            for key in optional:
                create_kwargs.pop(key, None)
            # The bare retry carries no reasoning control.
            wire_mode = ""
            if self.before_request:
                self.before_request(prompt)
            response = client.chat.completions.create(**create_kwargs)
        # Gateways answer some failures with an HTML page that the SDK returns
        # as plain str (observed on new-api 503); fail loudly instead of crashing.
        if isinstance(response, str):
            raise ExtractionLLMError("openai endpoint returned a non-chat payload")
        if not getattr(response, "choices", None):
            raise ExtractionLLMError("openai endpoint returned no choices")
        choice = response.choices[0]
        finish_reason = str(getattr(choice, "finish_reason", "") or "")
        message = choice.message
        content = message.content
        reasoning = getattr(message, "reasoning_content", "") or ""
        truncated = finish_reason in {"length", "max_tokens"}
        self.last_completion = CompletionInfo(self.protocol, finish_reason=finish_reason,
                                              thinking_chars=len(str(reasoning)), text_chars=len(content or ""),
                                              truncated=truncated, thinking_mode=wire_mode,
                                              **_usage_counts(getattr(response, "usage", None), self.protocol),
                                              elapsed_ms=int((time.perf_counter() - t0) * 1000))
        self.completions.append(self.last_completion)
        if truncated:
            raise ExtractionLLMError(f"openai output truncated: finish_reason={finish_reason}, "
                                     f"thinking_chars={len(str(reasoning))}, "
                                     f"text_chars={len(content or '')}", truncated=True)
        if finish_reason and finish_reason != "stop":
            raise ExtractionLLMError(f"openai incomplete response: finish_reason={finish_reason}")
        if not content or not content.strip():
            raise ExtractionLLMError(f"openai response has empty content (finish_reason={finish_reason or 'unknown'}, "
                                     f"thinking_chars={len(str(reasoning))})", code="empty_output")
        return content

    def _make_anthropic_client(self):
        import anthropic
        extra = {} if self.verify_ssl else {"http_client": anthropic.DefaultHttpxClient(verify=False)}
        return anthropic.Anthropic(api_key=self.api_key, base_url=self.api_base, timeout=self.timeout_s,
                                   max_retries=self.sdk_retries, **extra)

    def _make_openai_client(self):
        # The openai SDK treats base_url as a full prefix (it appends
        # "/chat/completions" without adding "/v1"), unlike the anthropic SDK
        # which appends "/v1/messages" itself. Gateway origins therefore need
        # the explicit "/v1" or every call lands on an HTML 404 page.
        from urllib.parse import urlparse
        parsed = urlparse(self.api_base)
        base = self.api_base.rstrip("/")
        if parsed.path in ("", "/") and not base.endswith("/v1"):
            base += "/v1"
        import openai
        extra = {} if self.verify_ssl else {"http_client": openai.DefaultHttpxClient(verify=False)}
        return openai.OpenAI(api_key=self.api_key, base_url=base, timeout=self.timeout_s,
                             max_retries=self.sdk_retries, **extra)

    # ---------------------------------------------------------------- parsing
    @staticmethod
    def _load_payload(raw: str, schema: Type[BaseModel]) -> Any:
        """Coerce the reply text into a schema-shaped JSON payload.

        Strips markdown fences and prose around the JSON body; wraps a bare
        list into the schema's first list-typed field (e.g. ``assets``).
        """
        text = raw.strip()
        fenced = _FENCE_RE.search(text)
        if fenced:
            text = fenced.group(1).strip()
        # A command schema is one action, not an extraction list. Never let
        # repair concatenate multiple commands and wrap them into findings.
        if "action" in schema.model_fields:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                payload = _loads_lenient(text)
            if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
                payload = payload[0]
            if not isinstance(payload, dict):
                raise ExtractionLLMError("expected exactly one action JSON object; multiple actions are not executed",
                    code="invalid_output", errors=[{"path": "$", "code": "single_action_required",
                    "message": "Return exactly one action object, not an array of commands or data rows"}])
            return payload
        payload = _loads_lenient(text)
        if isinstance(payload, list):
            for name, field in schema.model_fields.items():
                if _is_list_field(field):
                    return {name: payload}
        return payload


def _config_node() -> dict:
    """Read the optional ``knowledge_extraction`` node from the engine configuration.

    节点值同样支持 ``${VAR}`` 占位符（真值在环境变量里），读取时展开——
    裸读占位符会把它当字面量发给网关。
    """
    from pathlib import Path
    from ..common import config as engine_config
    from ..metrics.llm import default_config_path
    path = default_config_path()
    if not path or not Path(path).is_file():
        return {}
    node = engine_config.load_config(Path(path)).get("knowledge_extraction")
    return node if isinstance(node, dict) else {}


def _dedicated_channel() -> dict:
    """Optional dedicated extraction channel: env group > config node, whole-channel only.

    覆盖是整通道替换——model + api_key + api_base 三键配全才生效，部分配置
    一律忽略并警告回落 models.defaults。逐键混合继承（A 网关的 base 继承
    B 网关的 key）正是历史 401 配置漂移的根源（kbi-02 首跑实证），不允许。

    ``enable_thinking`` 是伴随字段（不参与三键判定）：思考模式开关，缺省关。
    """
    import sys
    candidates = []
    env_channel = {
        "model_name": os.environ.get("KNOWLEDGE_EXTRACT_MODEL", ""),
        "api_key": os.environ.get("KNOWLEDGE_EXTRACT_API_KEY", ""),
        "api_base": os.environ.get("KNOWLEDGE_EXTRACT_API_BASE", ""),
        "client_provider": os.environ.get("KNOWLEDGE_EXTRACT_CLIENT_PROVIDER", ""),
        "max_tokens": os.environ.get("KNOWLEDGE_EXTRACT_MAX_TOKENS", ""),
        "enable_thinking": os.environ.get("KNOWLEDGE_EXTRACT_ENABLE_THINKING", ""),
    }
    if any(env_channel.values()):
        candidates.append(("env KNOWLEDGE_EXTRACT_*", env_channel))
    node = _config_node()
    if node:
        candidates.append(("config knowledge_extraction node", {
            "model_name": str(node.get("model_name") or ""),
            "api_key": str(node.get("api_key") or ""),
            "api_base": str(node.get("api_base") or ""),
            "client_provider": str(node.get("client_provider") or ""),
            "max_tokens": str(node.get("max_tokens") or ""),
            "enable_thinking": str(node.get("enable_thinking") or ""),
        }))
    for source, channel in candidates:
        if channel["model_name"] and channel["api_key"] and channel["api_base"]:
            return channel
        missing = [k for k in ("model_name", "api_key", "api_base") if not channel[k]]
        print(f"[knowledge-extraction] {source} 缺少 {'/'.join(missing)}，"
              f"整通道不生效，回落 models.defaults（半混合跨网关是 401 事故根源）",
              file=sys.stderr)
    return {}


def _parse_enable_thinking(raw: Any) -> bool:
    """宽松解析思考开关（yaml 布尔 / 字符串 / env 文本均可）。"""
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def build_default_provider() -> ExtractionLLMProvider:
    """Default chat LLM (models.defaults) with optional whole-channel override.

    蒸馏（文档抽取 + schema 派生深化）缺省与对话共用默认 LLM；专用通道经
    ``_dedicated_channel``（env / config 节点，三键配全才生效）。思考模式由
    通道的 ``enable_thinking`` 控制（缺省关——结构化抽取场景思考块吃 JSON
    输出预算、单批分钟级；需要深度推理的模型可显式开启）。
    """
    from ..metrics.llm import load_llm_config
    config = dict(load_llm_config())
    channel = _dedicated_channel()
    if channel:
        # A dedicated channel is a different gateway: TLS handling of the
        # default model entry does not carry over to it.
        config.pop("verify_ssl", None)
        config.update({k: v for k, v in channel.items() if v})
    if not all(config.get(key) for key in ("model_name", "api_key", "api_base")):
        raise ValueError("default LLM configuration is required for extraction "
                         "(knowledge.yaml models.defaults)")
    return provider_from_config(config,
                                disable_thinking=not _parse_enable_thinking(config.get("enable_thinking")))


def provider_from_config(config: dict, *, timeout_s: int = 300, disable_thinking: bool = False,
                         sdk_retries: int = 0) -> ExtractionLLMProvider:
    """Build the client from one model entry as ``metrics.llm.load_llm_config`` returns it.

    The single mapping from settings to client: ``client_provider`` picks the
    wire protocol (Anthropic → /v1/messages, anything else →
    /v1/chat/completions), ``max_tokens`` may arrive as text from env or yaml.

    Raises:
        ValueError: ``model_name`` / ``api_key`` / ``api_base`` missing.
    """
    protocol = "anthropic" if str(config.get("client_provider") or "").lower() == "anthropic" else "openai"
    try:
        max_tokens = int(config.get("max_tokens")) if str(config.get("max_tokens") or "").strip() else None
    except (TypeError, ValueError):
        max_tokens = None
    return ExtractionLLMProvider(model=str(config.get("model_name") or ""),
                                 api_key=str(config.get("api_key") or ""),
                                 api_base=str(config.get("api_base") or ""),
                                 protocol=protocol, max_tokens=max_tokens, timeout_s=timeout_s,
                                 disable_thinking=disable_thinking, sdk_retries=sdk_retries,
                                 # yaml bool or ${VAR} text; anything but an explicit "off" verifies
                                 verify_ssl=str(config.get("verify_ssl")).strip().lower()
                                 not in {"false", "0", "no", "off"})


# ------------------------------------------------------------------ config API
def read_extraction_config() -> dict:
    """读 knowledge_extraction 节点供设置界面展示。

    Returns:
        ``{"configured": bool, "env_override": bool, "config": dict}``；节点三键
        配全才 ``configured``；env 组配全时 ``env_override``（优先级高于节点，
        UI 修改节点不生效须提示）。``config`` 恒回节点解析值（未配置为空 dict）。
    """
    node = _config_node()
    config = {
        "model_name": str(node.get("model_name") or ""),
        "api_key": str(node.get("api_key") or ""),
        "api_base": str(node.get("api_base") or ""),
        "client_provider": str(node.get("client_provider") or "OpenAI"),
        "enable_thinking": _parse_enable_thinking(node.get("enable_thinking")),
    }
    configured = all(config[k] for k in ("model_name", "api_key", "api_base"))
    env_override = all(os.environ.get(k) for k in
                       ("KNOWLEDGE_EXTRACT_MODEL", "KNOWLEDGE_EXTRACT_API_KEY", "KNOWLEDGE_EXTRACT_API_BASE"))
    return {"configured": configured, "env_override": env_override, "config": config}


def _normalize_extraction_channel(payload: dict) -> dict:
    return {
        "model_name": str(payload.get("model_name") or "").strip(),
        "api_key": str(payload.get("api_key") or "").strip(),
        "api_base": str(payload.get("api_base") or "").strip(),
        "client_provider": str(payload.get("client_provider") or "OpenAI").strip() or "OpenAI",
        "enable_thinking": _parse_enable_thinking(payload.get("enable_thinking")),
    }


def save_extraction_config(payload: dict) -> dict:
    """整通道写入 knowledge_extraction 节点（三键必填，与生效纪律一致）。

    Raises:
        ValueError: 三键任一为空。
    """
    from ..common import config as engine_config
    from ..metrics.llm import default_config_path

    config = _normalize_extraction_channel(payload)
    missing = [k for k in ("model_name", "api_key", "api_base") if not config[k]]
    if missing:
        raise ValueError(f"missing required fields: {', '.join(missing)}")

    def _mutate(data: dict) -> dict:
        data["knowledge_extraction"] = config
        return data

    engine_config.update_config(_mutate, path=default_config_path())
    return read_extraction_config()


def test_extraction_connection(payload: dict) -> dict:
    """用提交的通道配置发起一次最小模型调用，验证地址、密钥与模型可用；不保存配置。"""
    config = _normalize_extraction_channel(payload)
    missing = [k for k in ("model_name", "api_key", "api_base") if not config[k]]
    if missing:
        raise ValueError(f"missing required fields: {', '.join(missing)}")
    protocol = "anthropic" if config["client_provider"].lower() == "anthropic" else "openai"
    provider = ExtractionLLMProvider(
        model=config["model_name"], api_key=config["api_key"], api_base=config["api_base"],
        protocol=protocol, max_tokens=512, timeout_s=20, disable_thinking=not config["enable_thinking"],
    )
    provider.complete('Reply with one JSON object: {"ok": true}.', "Connectivity probe.")
    return {"ok": True, "model": config["model_name"], "protocol": protocol}


def clear_extraction_config() -> dict:
    """删除 knowledge_extraction 节点，回落对话主模型（models.defaults）。"""
    from ..common import config as engine_config
    from ..metrics.llm import default_config_path

    def _mutate(data: dict) -> dict:
        data.pop("knowledge_extraction", None)
        return data

    engine_config.update_config(_mutate, path=default_config_path())
    return read_extraction_config()
