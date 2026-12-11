# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

import asyncio
import pytest
from jiuwenswarm.gateway.channel_manager.web import app_web_handlers
from jiuwenswarm.gateway.channel_manager.web.app_web_handlers import WebHandlersBindParams, _register_web_handlers


class FakeWebChannel:
    def __init__(self):
        self.channel_id = "web"
        self.methods: dict[str, object] = {}
        self.responses: list[dict] = []
        self.connect_handler = None
        self.disconnect_handler = None

    def register_method(self, name, handler):
        self.methods[name] = handler

    def on_connect(self, handler):
        self.connect_handler = handler

    def on_disconnect(self, handler):
        self.disconnect_handler = handler

    async def send_response(self, ws, req_id, *, ok, payload=None, error=None, code=None):
        self.responses.append({"id": req_id, "ok": ok, "payload": payload, "error": error, "code": code})


@pytest.mark.asyncio
async def test_path_select_file_passes_format_filter_and_preserves_directory(monkeypatch, tmp_path):
    channel = FakeWebChannel()
    captured = {}

    def fake_select(**kwargs):
        captured.update(kwargs)
        return str(tmp_path / "sales.xlsx")

    monkeypatch.setattr("jiuwenswarm.channels.web.directory_picker.select_file_native", fake_select)
    _register_web_handlers(WebHandlersBindParams(channel=channel))
    await channel.methods["path.select_file"](
        object(), "req-excel", {"initial_path": str(tmp_path), "extensions": [".xlsx", ".xlsm", ".xls"]}, "session"
    )
    assert captured["extensions"] == [".xlsx", ".xlsm", ".xls"]
    assert captured["initial_dir"] == str(tmp_path)
    assert channel.responses[-1]["ok"] is True


@pytest.mark.asyncio
async def test_path_select_file_rejects_invalid_format_filter(monkeypatch):
    channel = FakeWebChannel()

    def unexpected_picker(**kwargs):
        pytest.fail("invalid filters must be rejected before opening a dialog")

    monkeypatch.setattr("jiuwenswarm.channels.web.directory_picker.select_file_native", unexpected_picker)
    _register_web_handlers(WebHandlersBindParams(channel=channel))
    await channel.methods["path.select_file"](object(), "req-invalid", {"extensions": [".xlsx;*.exe"]}, "session")
    assert channel.responses[-1]["ok"] is False
    assert channel.responses[-1]["code"] == "BAD_REQUEST"


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw_config", "expected"), [({}, "false"), ({"semantic_browser": {"enabled": True}}, "true")])
async def test_config_get_returns_semantic_browser_switch(monkeypatch, raw_config, expected):
    channel = FakeWebChannel()
    monkeypatch.setattr(app_web_handlers, "get_config_raw", lambda: raw_config)
    monkeypatch.setattr(app_web_handlers, "get_config", lambda: raw_config)
    _register_web_handlers(WebHandlersBindParams(channel=channel))
    await channel.methods["config.get"](object(), "req-get-semantic-browser", {}, "sess-get-semantic-browser")
    assert channel.responses[-1]["ok"] is True
    assert channel.responses[-1]["payload"]["semantic_browser_enabled"] == expected


@pytest.mark.asyncio
async def test_config_save_all_persists_semantic_browser_switch(monkeypatch):
    channel = FakeWebChannel()
    persisted: list[bool] = []
    reload_options_seen: list[dict] = []
    monkeypatch.setattr(app_web_handlers, "get_config_raw", lambda: {"semantic_browser": {"enabled": False}})
    monkeypatch.setattr(app_web_handlers, "get_config", lambda: {"semantic_browser": {"enabled": True}})
    monkeypatch.setattr(
        app_web_handlers, "update_semantic_browser_enabled_in_config", lambda enabled: persisted.append(enabled)
    )

    async def on_config_saved(updated_keys, *, env_updates, config_payload, reload_options):
        del updated_keys, env_updates, config_payload
        reload_options_seen.append(dict(reload_options))
        return True

    _register_web_handlers(WebHandlersBindParams(channel=channel, on_config_saved=on_config_saved))
    await channel.methods["config.save_all"](
        object(),
        "req-set-semantic-browser",
        {"config": {"semantic_browser_enabled": True}},
        "sess-set-semantic-browser",
    )
    assert persisted == [True]
    assert reload_options_seen == [{"target_channel_id": "web", "reload_scopes": ["agent_runtime"]}]
    assert channel.responses[-1]["payload"] == {
        "updated": ["semantic_browser_enabled"],
        "applied_without_restart": True,
        "models_count": None,
    }


@pytest.mark.asyncio
async def test_models_list_returns_exact_vendor_identity(monkeypatch) -> None:
    from jiuwenswarm.server.runtime import opencode_zen

    monkeypatch.setattr(app_web_handlers, "get_config", lambda: {"models": {}})
    monkeypatch.setattr(
        app_web_handlers,
        "get_default_models",
        lambda _config: [
            {
                "model_client_config": {
                    "model_name": "qwen3.8-max",
                    "api_base": "https://example.com/v1",
                    "api_key": "secret",
                    "client_provider": "OpenAI",
                    "vendor_key": "alibaba",
                    "plan": "token_plan",
                },
                "model_config_obj": {"temperature": 0.95, "context_window": 600000},
                "alias": "qwen3.8-max",
                "is_default": True,
            }
        ],
    )
    monkeypatch.setattr(opencode_zen, "get_zen_free_model_entries", lambda: [])
    channel = FakeWebChannel()
    _register_web_handlers(WebHandlersBindParams(channel=channel))
    await channel.methods["models.list"](object(), "req-models", {}, "session-1")
    model = channel.responses[-1]["payload"]["models"][0]
    assert channel.responses[-1]["ok"] is True
    assert model["vendor_key"] == "alibaba"
    assert model["plan"] == "token_plan"
    assert model["context_window"] == 600000
    assert model["context_window_tokens"] == 600000


@pytest.mark.asyncio
async def test_models_replace_all_applies_scoped_reload_before_responding(monkeypatch):
    channel = FakeWebChannel()
    reload_started = asyncio.Event()
    release_reload = asyncio.Event()
    persisted: list[list[dict]] = []
    reload_options_seen: list[dict] = []
    monkeypatch.setattr(
        "jiuwenswarm.gateway.channel_manager.web.app_web_handlers.get_config_raw", lambda: {"models": {"defaults": []}}
    )
    monkeypatch.setattr(
        "jiuwenswarm.gateway.channel_manager.web.app_web_handlers.get_default_models", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(
        "jiuwenswarm.gateway.channel_manager.web.app_web_handlers.update_default_models_in_config",
        lambda models: persisted.append(list(models)),
    )
    monkeypatch.setattr(
        "jiuwenswarm.extensions.registry.ExtensionRegistry.get_instance",
        lambda: type(
            "Registry",
            (),
            {"get_crypto_provider": lambda self: type("Crypto", (), {"encrypt": lambda self, value: value})()},
        )(),
    )

    async def on_config_saved(updated_keys, *, env_updates, config_payload, reload_options):
        reload_options_seen.append(dict(reload_options))
        reload_started.set()
        await release_reload.wait()
        return True

    _register_web_handlers(WebHandlersBindParams(channel=channel, on_config_saved=on_config_saved))
    task = asyncio.create_task(
        channel.methods["models.replace_all"](
            object(),
            "req-models",
            {
                "models": [
                    {
                        "model_name": "model-one",
                        "context_window": 300000,
                        "api_base": "https://example.com/v1",
                        "api_key": "secret",
                        "model_provider": "OpenAI",
                        "is_default": True,
                        "vendor_key": "alibaba",
                        "plan": "token_plan",
                    }
                ]
            },
            "sess-1",
        )
    )
    await asyncio.wait_for(reload_started.wait(), timeout=1)
    assert channel.responses == []
    release_reload.set()
    await task
    assert persisted
    assert persisted[0][0]["model_config_obj"]["context_window"] == 300000
    persisted_mcc = persisted[0][0]["model_client_config"]
    assert persisted_mcc["vendor_key"] == "alibaba"
    assert persisted_mcc["plan"] == "token_plan"
    assert reload_options_seen[-1]["target_channel_id"] == "web"
    assert reload_options_seen[-1]["reload_scopes"] == ["model"]
    assert channel.responses[-1]["id"] == "req-models"
    assert channel.responses[-1]["ok"] is True
    assert channel.responses[-1]["payload"]["applied_without_restart"] is True
