# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from __future__ import annotations

import pytest
from jiuwenswarm.server.runtime.a2ui import integration
from jiuwenswarm.server.runtime.a2ui.integration import build_user_prompt_if_a2ui_event
from jiuwenswarm.server.runtime.a2ui.config import get_a2ui_config


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("requested", ["false", "true"])
def test_product_policy_disables_a2ui_even_when_requested(monkeypatch, configured, requested):
    monkeypatch.setenv("JIUWENSWARM_A2UI_ENABLED", requested)
    monkeypatch.setenv("JIUWENCLAW_A2UI_ENABLED", "true")
    assert get_a2ui_config({"a2ui": {"enabled": configured}}).enabled is False


def test_build_user_prompt_if_a2ui_event_env_cannot_enable(monkeypatch):
    """A2UI is disabled by backend policy: env alone cannot turn it on."""
    monkeypatch.setenv("JIUWENSWARM_A2UI_ENABLED", "true")
    monkeypatch.setattr(
        integration,
        "_build_a2ui_client_event_prompt",
        lambda content, channel, language: (
            f"{content['type']} on {channel}/{language}: context={content['userAction']['context']}"
        ),
    )
    event = {"type": "a2ui.client_event", "userAction": {"context": {"value": "ok"}}}
    prompt = build_user_prompt_if_a2ui_event(event, channel="web", language="zh")
    assert prompt is None


def test_agent_prompt_builder_a2ui_event_falls_back_when_disabled(monkeypatch):
    """A2UI is disabled by backend policy: events fall back to normal wrapping."""
    from jiuwenswarm.server.runtime.agent_adapter.interface import build_user_prompt

    monkeypatch.setenv("JIUWENSWARM_A2UI_ENABLED", "true")
    prompt = build_user_prompt(
        {
            "type": "a2ui.client_event",
            "protocolVersion": "0.8",
            "event": {
                "userAction": {
                    "name": "submit_form",
                    "surfaceId": "surface-1",
                    "sourceComponentId": "submit",
                    "context": {"name": "张三"},
                }
            },
        },
        files={},
        channel="web",
        language="zh",
    )
    assert "你收到了一次 A2UI 组件交互" not in prompt
