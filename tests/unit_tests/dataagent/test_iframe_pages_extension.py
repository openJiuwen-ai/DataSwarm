# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the standard extension V2 iframe-pages package declaration, rendering and engine URL config."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "dataswarm/extension/iframe_pages"
PACKAGE = "dataswarm.iframe.pages"


def _event(slot_id: str, instance_key: str = "", payload: dict | None = None) -> SimpleNamespace:
    from jiuwenswarm.extensions_v2.webui.models import RenderTarget, UiActionInput

    target = RenderTarget(
        session_id="",
        slot_id=slot_id,
        package_id=PACKAGE,
        instance_key=instance_key,
        scope="application",
        connection_id="browser",
    )
    return SimpleNamespace(event_input=UiActionInput("ui.ready", target, payload or {}))


def _ops():
    from jiuwenswarm.extensions_v2.webui.models import RenderStatus

    renders = []

    async def render(request):
        renders.append(request)
        return SimpleNamespace(status=RenderStatus.DELIVERED)

    ops = SimpleNamespace(
        package_metadata=SimpleNamespace(package_id=PACKAGE),
        ui=SimpleNamespace(render=render),
    )
    return ops, renders


def _accept():
    from jiuwenswarm.extensions_v2.webui.models import UiActionOutput

    return AsyncMock(return_value=UiActionOutput(accepted=True, status="ok"))


def test_manifest_loads_three_slot_contributions():
    from jiuwenswarm.extensions_v2.webui.contributions import load_package_ui

    record = SimpleNamespace(root=SOURCE, package_id=PACKAGE)
    items = load_package_ui(record)
    assert [item.slot for item in items] == [
        "application.menu",
        "application.menu.main",
        "application.sidebar.footer",
    ]
    assert all(item.renderer == {"kind": "webui-tree"} for item in items)


@pytest.mark.asyncio
async def test_zip_installs_as_real_v2_package(tmp_path):
    from openjiuwen.core.events import ExtensionEventBus
    from openjiuwen.core.extension.registry import Registry

    from jiuwenswarm.extensions_v2.webui.contributions import WebUICatalogService
    from jiuwenswarm.extensions_v2.webui.runtime import WebUIRuntime
    from jiuwenswarm.extensions_v2.webui.transport import RenderTransport

    archive = tmp_path / "iframe-pages.zip"
    with ZipFile(archive, "w") as zipped:
        for name in ("manifest.json", "entry.py"):
            zipped.write(SOURCE / name, name)
    bus = ExtensionEventBus()
    registry = Registry()
    catalog = WebUICatalogService(lambda: registry.runtime.active_packages())
    ui = WebUIRuntime(bus=bus, transport=RenderTransport(), catalog=catalog)
    await registry.init(bus, host_event_types=ui.register_event_types, host_handlers=ui.register_handlers)
    await registry.open_install_dir(tmp_path / "plugins", report_path=tmp_path / "report.yaml", domain="agentserver")
    await registry.load_installed()
    try:
        report, = await registry.install(archive)
        assert report.status == "SUCCESS", report.error
        assert [package.package_id for package in registry.runtime.active_packages()] == [PACKAGE]
    finally:
        if registry.runtime.active_packages():
            await registry.uninstall(PACKAGE)
        await registry.begin_shutdown()
        await registry.close()


@pytest.mark.asyncio
async def test_menu_main_footer_render_and_workspace_change(monkeypatch):
    from dataswarm.extension.iframe_pages import entry
    from jiuwenswarm.extensions_v2.webui.models import UiActionInput
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://engine.example/")
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "http://127.0.0.1:30099/")
    monkeypatch.setattr(entry, "fetch_workspace_options", AsyncMock(return_value=[
        {"value": "ws-1", "label": "销售空间"},
        {"value": "ws-2", "label": "财务空间"},
    ]))
    extension = entry.create_extension()

    ops, renders = _ops()
    await extension._make_ready(entry.SLOT_MENU)(_event(entry.SLOT_MENU), ops, _accept())
    assert [request.target.instance_key for request in renders] == [
        f"ds.page.{page[0]}" for page in entry.PAGES
    ]
    assert {request.root.component for request in renders} == {"MenuItem"}
    assert all(validate_request(request).ok for request in renders)
    assert [request.root.props["title"]["zh"] for request in renders] == [page[1] for page in entry.PAGES]
    orders = [request.root.props["order"] for request in renders]
    assert orders == sorted(set(orders)) and 100 < orders[0] and orders[-1] < 200

    ops, renders = _ops()
    main_event = _event(entry.SLOT_MENU_MAIN, instance_key="ds.page.glossary")
    await extension._make_ready(entry.SLOT_MENU_MAIN)(main_event, ops, _accept())
    assert renders[0].root.component == "Iframe"
    assert renders[0].root.props["src"] == (
        "https://engine.example/embed?page=glossary&workspace_id=ws-1&embed=1"
    )
    assert renders[0].root.props["title"]["zh"] == "业务术语"

    ops, renders = _ops()
    await extension._make_ready(entry.SLOT_FOOTER)(_event(entry.SLOT_FOOTER), ops, _accept())
    select = renders[0].root.children[1]
    assert select.component == "Select"
    assert select.props["value"] == "ws-1"
    assert [option["value"] for option in select.props["options"]] == ["ws-1", "ws-2"]

    ops, renders = _ops()
    target = main_event.event_input.target
    change = SimpleNamespace(
        event_input=UiActionInput("ui.change", target, {"data": {"value": "ws-2"}})
    )
    await extension.on_footer_change(change, ops, _accept())
    iframe_renders = [request for request in renders if request.root.component == "Iframe"]
    assert len(iframe_renders) == 1
    assert "workspace_id=ws-2" in iframe_renders[0].root.props["src"]
    assert "workspace_id=ws-1" not in iframe_renders[0].root.props["src"]


def test_engine_url_defaults_and_override(monkeypatch):
    from dataswarm.extension.iframe_pages import entry

    for name in ("DATASWARM_ENGINE_PUBLIC_URL", "DATASWARM_ENGINE_URL", "DATASWARM_ENGINE_PORT"):
        monkeypatch.delenv(name, raising=False)
    assert entry._engine_public_base() == "http://127.0.0.1:30003"
    assert entry._engine_internal_base() == "http://127.0.0.1:30003"

    monkeypatch.setenv("DATASWARM_ENGINE_URL", "http://127.0.0.1:30099/")
    assert entry._engine_public_base() == "http://127.0.0.1:30099"
    assert entry._engine_internal_base() == "http://127.0.0.1:30099"

    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://engine.example/")
    assert entry._engine_public_base() == "https://engine.example"
    assert entry._engine_internal_base() == "http://127.0.0.1:30099"

    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "ftp://invalid.example")
    with pytest.raises(ValueError, match="DATASWARM_ENGINE_PUBLIC_URL"):
        entry._engine_public_base()


@pytest.mark.asyncio
async def test_workspace_footer_survives_large_catalogue(monkeypatch):
    from dataswarm.extension.iframe_pages import entry
    from jiuwenswarm.extensions_v2.webui.constants import MAX_LIST_ITEMS
    from jiuwenswarm.extensions_v2.webui.schema import validate_root

    options = [{"value": f"ws-{i}", "label": f"Workspace {i}"} for i in range(MAX_LIST_ITEMS + 1)]
    monkeypatch.setattr(entry, "fetch_workspace_options", AsyncMock(return_value=options))
    state = entry.PluginState(current_workspace=options[-1]["value"])
    footer = await entry.create_extension().build_footer_root(state)
    assert validate_root(footer).ok
    assert state.current_workspace == options[-1]["value"]


@pytest.mark.asyncio
async def test_workspace_discovery_falls_back_when_engine_unavailable(monkeypatch):
    from dataswarm.extension.iframe_pages import entry

    def unavailable(_url: str, timeout: float = 3.0):
        raise OSError("connection refused")

    monkeypatch.setattr(entry, "_http_get_json", unavailable)
    assert await entry.fetch_workspace_options() == [{"value": "default-ws", "label": "默认空间"}]
