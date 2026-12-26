# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Knowledge-extraction model settings plugin: settings contribution, dialogs and engine calls."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dataswarm.extension.knowledge_extraction_settings import entry

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "dataswarm/extension/knowledge_extraction_settings"
PACKAGE = entry.PACKAGE

CONFIGURED = {
    "configured": True,
    "env_override": False,
    "config": {
        "model_name": "model-x",
        "api_key": "sk-saved",
        "api_base": "https://llm.example/v1",
        "client_provider": "OpenAI",
        "enable_thinking": False,
    },
}
UNCONFIGURED = {
    "configured": False,
    "env_override": False,
    "config": {
        "model_name": "", "api_key": "", "api_base": "",
        "client_provider": "OpenAI", "enable_thinking": False,
    },
}


def _target():
    from jiuwenswarm.extensions_v2.webui.models import RenderTarget

    return RenderTarget("", entry.SLOT, PACKAGE, entry.INSTANCE, "application", "browser")


def _ops():
    from jiuwenswarm.extensions_v2.webui.models import RenderStatus

    renders = []

    async def render(request):
        renders.append(request)
        return SimpleNamespace(status=RenderStatus.DELIVERED)

    return SimpleNamespace(package_metadata=SimpleNamespace(package_id=PACKAGE),
                           ui=SimpleNamespace(render=render)), renders


def _accept():
    from jiuwenswarm.extensions_v2.webui.models import UiActionOutput

    return AsyncMock(return_value=UiActionOutput(accepted=True, status="ok"))


def _assert_valid(render):
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    report = validate_request(render)
    assert report.ok, report


async def _ready(extension, ops, renders):
    from jiuwenswarm.extensions_v2.webui.models import UiActionInput

    event = SimpleNamespace(event_input=UiActionInput("ui.ready", _target()))
    receipt = await extension.on_ready(event, ops, _accept())
    assert receipt.accepted
    _assert_valid(renders[-1])
    return renders[-1].root


async def _action(extension, ops, renders, action, data=None, event_type="ui.click"):
    from jiuwenswarm.extensions_v2.webui.models import UiActionInput

    payload = {"action_id": action, "args": {}, "data": data or {}}
    event = SimpleNamespace(event_input=UiActionInput(event_type, _target(), payload))
    receipt = await extension.on_action(event, ops, _accept())
    assert receipt.accepted
    _assert_valid(renders[-1])
    return renders[-1].root


def _nodes(root):
    yield root
    for child in root.children:
        yield from _nodes(child)
    for value in root.props.values():
        if isinstance(value, (list, tuple)):
            for item in value:
                if hasattr(item, "component"):
                    yield from _nodes(item)


def _actions(root):
    return {node.events["ui.click"]["id"] for node in _nodes(root)
            if node.events and "ui.click" in node.events}


def _texts(root):
    return [node.props.get("value") for node in _nodes(root) if node.component == "Text"]


class Engine:
    """In-memory stand-in for ``/v1/settings/knowledge-extraction``."""

    def __init__(self, state=None):
        self.state = state or CONFIGURED
        self.calls = []
        self.error = None

    def __call__(self, method, suffix="", body=None):
        self.calls.append((method, suffix, body))
        if self.error:
            raise entry.SettingsApiError(self.error)
        if method == "GET":
            return self.state
        if method == "PUT":
            config = dict(body or {})
            return {"configured": True, "env_override": False, "config": {
                "model_name": config.get("model_name", ""), "api_key": config.get("api_key", ""),
                "api_base": config.get("api_base", ""), "client_provider": config.get("client_provider", "OpenAI"),
                "enable_thinking": bool(config.get("enable_thinking", False)),
            }}
        if method == "DELETE":
            return UNCONFIGURED
        if method == "POST" and suffix == ":test":
            return {"ok": True, "model": str((body or {}).get("model_name", "")), "protocol": "openai"}
        raise AssertionError((method, suffix))


def test_manifest_contributes_section_and_item_into_native_models_module():
    from jiuwenswarm.extensions_v2.webui.contributions import load_package_ui

    items = load_package_ui(SimpleNamespace(root=SOURCE, package_id=PACKAGE))
    assert [(item.id, item.settings["kind"]) for item in items] == [("extraction", "section"), ("config", "item")]
    section, item = items
    assert section.slot == "application.settings" and section.settings["location"] == {"menu": "models"}
    assert item.settings["location"] == {"menu": "models", "section": f"{PACKAGE}::extraction"}
    assert item.settings["scope"] == "application" and item.settings["instance_key"] == "config"
    assert item.renderer == {"kind": "webui-tree"}
    assert item.settings["presentation"] == "row"
    assert set(item.settings["title"]) == {"zh", "en"} and set(item.settings["description"]) == {"zh", "en"}


@pytest.mark.asyncio
async def test_ready_renders_configured_model_and_actions(monkeypatch):
    monkeypatch.setattr(entry, "_request", Engine())
    ops, renders = _ops()
    root = await _ready(entry.create_extension(), ops, renders)
    assert {entry.OPEN_EDIT, entry.TEST, entry.OPEN_CLEAR} <= _actions(root)
    values = _texts(root)
    assert {"zh": "model-x", "en": "model-x"} in values
    assert {"zh": "https://llm.example/v1 · 思考模式已关闭", "en": "https://llm.example/v1 · Thinking mode off"} in values


@pytest.mark.asyncio
async def test_unconfigured_shows_fallback_and_env_override_and_load_retry(monkeypatch):
    engine = Engine({"configured": False, "env_override": True, "config": UNCONFIGURED["config"]})
    monkeypatch.setattr(entry, "_request", engine)
    ops, renders = _ops()
    extension = entry.create_extension()
    root = await _ready(extension, ops, renders)
    text = " ".join(str(value) for value in _texts(root))
    assert "对话主模型" in text and "KNOWLEDGE_EXTRACT_*" in text
    assert _actions(root) == {entry.OPEN_EDIT}

    engine.error = "engine unreachable"
    root = await _action(extension, ops, renders, entry.RELOAD)
    assert entry.RELOAD in _actions(root)
    assert "engine unreachable" in _texts(root)


@pytest.mark.asyncio
async def test_edit_dialog_saves_form_values(monkeypatch):
    engine = Engine()
    monkeypatch.setattr(entry, "_request", engine)
    ops, renders = _ops()
    extension = entry.create_extension()
    await _ready(extension, ops, renders)

    root = await _action(extension, ops, renders, entry.OPEN_EDIT)
    modal = next(node for node in _nodes(root) if node.component == "Modal")
    assert modal.props["open"] is True and modal.props["title"]["zh"] == "配置知识提取模型"
    form = next(node for node in _nodes(root) if node.component == "Form")
    assert form.props["id"] == "extraction"
    assert form.props["initialValues"]["protocol"] == "openai"
    assert form.props["initialValues"]["api_key"] == "sk-saved"
    assert {node.component for node in _nodes(root)} >= {"Form.Item", "Input", "Input.Password", "Select", "Switch"}

    data = {"protocol": "anthropic", "api_base": "https://llm.example/v1", "api_key": "sk-new",
            "model_name": "model-y", "enable_thinking": True}
    root = await _action(extension, ops, renders, entry.SUBMIT_EDIT, data)
    assert engine.calls[-1] == ("PUT", "", {
        "client_provider": "Anthropic", "api_base": "https://llm.example/v1",
        "api_key": "sk-new", "model_name": "model-y", "enable_thinking": True,
    })
    assert not any(node.component == "Modal" for node in _nodes(root))
    values = _texts(root)
    assert {"zh": "model-y", "en": "model-y"} in values
    assert {"zh": "https://llm.example/v1 · 思考模式已开启", "en": "https://llm.example/v1 · Thinking mode on"} in values


@pytest.mark.asyncio
async def test_edit_rejects_missing_fields_and_keeps_dialog_on_engine_error(monkeypatch):
    engine = Engine()
    monkeypatch.setattr(entry, "_request", engine)
    ops, renders = _ops()
    extension = entry.create_extension()
    await _ready(extension, ops, renders)
    await _action(extension, ops, renders, entry.OPEN_EDIT)

    root = await _action(extension, ops, renders, entry.SUBMIT_EDIT,
                         {"protocol": "openai", "api_base": " ", "api_key": "k", "model_name": "m",
                          "enable_thinking": False})
    assert not any(call[0] == "PUT" for call in engine.calls)
    assert any(node.component == "Text" and node.props.get("type") == "danger" for node in _nodes(root))
    assert any(node.component == "Modal" for node in _nodes(root))

    engine.error = "engine rejected"
    root = await _action(extension, ops, renders, entry.SUBMIT_EDIT,
                         {"protocol": "openai", "api_base": "https://x/v1", "api_key": "k",
                          "model_name": "m", "enable_thinking": False})
    assert "engine rejected" in _texts(root)
    root = await _action(extension, ops, renders, entry.CANCEL_EDIT, event_type="ui.cancel")
    assert not any(node.component == "Modal" for node in _nodes(root))


@pytest.mark.asyncio
async def test_clear_confirm_cancel_and_confirm(monkeypatch):
    engine = Engine()
    monkeypatch.setattr(entry, "_request", engine)
    ops, renders = _ops()
    extension = entry.create_extension()
    await _ready(extension, ops, renders)

    root = await _action(extension, ops, renders, entry.OPEN_CLEAR)
    assert any(node.component == "Modal" for node in _nodes(root))
    root = await _action(extension, ops, renders, entry.CANCEL_CLEAR)
    assert not any(node.component == "Modal" for node in _nodes(root))
    assert not any(call[0] == "DELETE" for call in engine.calls)

    await _action(extension, ops, renders, entry.OPEN_CLEAR)
    root = await _action(extension, ops, renders, entry.CONFIRM_CLEAR)
    assert engine.calls[-1][:2] == ("DELETE", "")
    assert not any(node.component == "Modal" for node in _nodes(root))
    assert {"zh": "对话主模型", "en": "Primary chat model"} in _texts(root)
    assert _actions(root) == {entry.OPEN_EDIT}


@pytest.mark.asyncio
async def test_connection_test_uses_saved_config_and_reports_result(monkeypatch):
    engine = Engine()
    monkeypatch.setattr(entry, "_request", engine)
    ops, renders = _ops()
    extension = entry.create_extension()
    await _ready(extension, ops, renders)

    root = await _action(extension, ops, renders, entry.TEST)
    assert engine.calls[-1] == ("POST", ":test", {
        "model_name": "model-x", "api_key": "sk-saved", "api_base": "https://llm.example/v1",
        "client_provider": "OpenAI", "enable_thinking": False,
    })
    assert any(node.component == "Text" and node.props.get("type") == "success" for node in _nodes(root))

    engine.error = "401 unauthorized"
    root = await _action(extension, ops, renders, entry.TEST)
    assert any(node.component == "Text" and node.props.get("type") == "danger"
               and "401 unauthorized" in str(node.props.get("value")) for node in _nodes(root))
