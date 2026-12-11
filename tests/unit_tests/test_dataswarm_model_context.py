# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

import pytest
from jiuwenswarm.common.config import get_default_models
from jiuwenswarm.common.context_window import resolve_context_window_tokens
from jiuwenswarm.gateway.channel_manager.web.app_web_handlers import _merge_models_for_replace_all


class _StubCrypto:
    """Predictable crypto stub: encrypt(s) -> 'enc:' + s, used to make assertions
    on the ciphertext path without depending on the real crypto provider."""

    @staticmethod
    def encrypt(value: str) -> str:
        return f"enc:{value}"

    @staticmethod
    def decrypt(value: str) -> str:
        return value.removeprefix("enc:")


def _raw_entry_with_placeholder() -> dict:
    """A persisted YAML entry that uses env-var placeholders and ciphertext."""
    return {
        "model_client_config": {
            "api_base": "${API_BASE:-https://api.example.com}",
            "api_key": "${API_KEY}",
            "model_name": "gpt-4o",
            "client_provider": "OpenAI",
            "timeout": 1800,
            "verify_ssl": False,
            "custom_headers": {"X-Trace-Id": "abc"},
        },
        "model_config_obj": {"temperature": 0.95},
        "is_default": True,
        "alias": "gpt",
    }


def _resolved_entry_for(raw: dict, *, api_key_plain: str, api_base: str) -> dict:
    """Mimic what get_default_models() produces: env-vars expanded, api_key decrypted."""
    raw_mcc = raw["model_client_config"]
    resolved_mcc = {
        "api_base": api_base,
        "api_key": api_key_plain,
        "model_name": raw_mcc["model_name"],
        "client_provider": raw_mcc["client_provider"],
        "timeout": raw_mcc["timeout"],
        "verify_ssl": raw_mcc["verify_ssl"],
    }
    if "custom_headers" in raw_mcc:
        resolved_mcc["custom_headers"] = raw_mcc["custom_headers"]
    return {
        "model_client_config": resolved_mcc,
        "model_config_obj": dict(raw["model_config_obj"]),
        "is_default": raw["is_default"],
        "alias": raw["alias"],
    }


@pytest.mark.parametrize("tokens", [100000, 300000, 600000, 1000000])
def test_context_window_survives_merge_and_runtime_resolution(tokens):
    raw = _raw_entry_with_placeholder()
    resolved = _resolved_entry_for(raw, api_key_plain="test-key", api_base="https://api.example.com")
    mcc = resolved["model_client_config"]
    item = {
        "model_name": mcc["model_name"],
        "api_base": mcc["api_base"],
        "api_key": mcc["api_key"],
        "model_provider": "OpenAI",
        "temperature": 0.95,
        "timeout": 1800,
        "verify_ssl": False,
        "alias": "gpt",
        "is_default": True,
        "context_window": tokens,
    }
    for existing in (False, True):
        merged = _merge_models_for_replace_all(
            [{**item, **({"origin_index": 0} if existing else {})}],
            [raw] if existing else [],
            [resolved] if existing else [],
            _StubCrypto(),
        )
        assert merged[0]["model_config_obj"]["context_window"] == tokens
        assert resolve_context_window_tokens("gpt-4o", model_config_obj=merged[0]["model_config_obj"]) == tokens
        if existing:
            assert merged[0]["model_client_config"]["api_key"] == "${API_KEY}"


def test_unconfigured_dialogue_model_defaults_to_1m_without_mutating_config():
    raw = _raw_entry_with_placeholder()
    entries = get_default_models({"models": {"defaults": [raw]}})
    assert entries[0]["model_config_obj"]["context_window"] == 1000000
    assert "context_window" not in raw["model_config_obj"]
