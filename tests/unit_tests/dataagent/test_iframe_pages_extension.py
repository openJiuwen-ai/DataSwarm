# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the standard extension V2 iframe-pages package declaration, rendering and engine URL config."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "dataswarm/extension/iframe_pages"
PACKAGE = "dataswarm.iframe.pages"


def _event(slot_id: str, instance_key: str = "", payload: dict | None = None,
           session_id: str = "") -> SimpleNamespace:
    from jiuwenswarm.extensions_v2.webui.models import RenderTarget, UiActionInput

    target = RenderTarget(
        session_id=session_id,
        slot_id=slot_id,
        package_id=PACKAGE,
        instance_key=instance_key,
        scope="session" if session_id else "application",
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


def test_manifest_loads_four_slot_contributions():
    from jiuwenswarm.extensions_v2.webui.contributions import load_package_ui

    record = SimpleNamespace(root=SOURCE, package_id=PACKAGE)
    items = load_package_ui(record)
    assert [item.slot for item in items] == [
        "application.menu",
        "application.menu.main",
        "application.sidebar.footer",
        "conversation.header.title.after",
    ]
    assert all(item.renderer == {"kind": "webui-tree"} for item in items)


@pytest.mark.asyncio
async def test_task_header_shows_the_release_the_task_pinned(monkeypatch):
    from dataswarm.extension.iframe_pages import entry
    from dataswarm.extension.iframe_pages.workspaces import EngineRejected, WorkspaceError
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    # 版本文字的三种内容：绑定的版本（短号与语义版本页同一口径）、未绑定（实时语义）、绑定的版本已失效
    assert entry._short_release("rel_82b6ee8f643e") == "rel_82b6ee8f64…"
    assert entry._short_release("rel_1") == "rel_1"
    pinned = entry.session_badge_root({"release_id": "rel_82b6ee8f643e", "status": "active"})
    assert (pinned.component, pinned.props["type"]) == ("Text", "secondary")
    assert pinned.props["value"] == {"zh": "版本 rel_82b6ee8f64…", "en": "Release rel_82b6ee8f64…"}
    unbound = entry.session_badge_root({"release_id": None, "status": None})
    # 未绑定是有效的终态：按 Working Copy 实时消费，文字说明这一点而不是提示「缺失」（F_44）
    assert unbound.props["value"] == {"zh": "实时语义", "en": "Live semantics"}
    assert (unbound.component, unbound.props["type"]) == ("Text", "secondary")
    invalid = entry.session_badge_root({"release_id": "rel_82b6ee8f643e", "status": "invalid"})
    assert (invalid.props["value"]["zh"], invalid.props["type"]) == ("版本已失效", "danger")

    extension = entry.create_extension()
    monkeypatch.setattr(entry, "_BADGE_RETRY_DELAY", 0)
    monkeypatch.setattr(entry, "get_session_metadata",
                        lambda session_id: {"workspace_id": "ws-1", "work_mode": "work"})
    monkeypatch.setattr(entry, "is_npc_session", lambda metadata: False)

    async def header():
        ops, renders = _ops()
        receipt = await extension._make_ready(entry.SLOT_HEADER)(
            _event(entry.SLOT_HEADER, session_id="task-1"), ops, _accept())
        return receipt, renders

    release = AsyncMock(return_value={"release_id": "rel_82b6ee8f643e", "status": "active"})
    monkeypatch.setattr(extension._api, "session_release", release)
    receipt, renders = await header()
    assert receipt.accepted and len(renders) == 1
    assert renders[0].root.props["value"]["zh"] == "版本 rel_82b6ee8f64…"
    # 版本文字只读：不带任何点击动作；渲染目标仍是发起这次就绪通知的那个任务
    assert renders[0].root.events is None
    assert renders[0].target.session_id == "task-1"
    assert validate_request(renders[0]).ok
    release.assert_awaited_once_with("ws-1", "task-1")

    monkeypatch.setattr(extension._api, "session_release", AsyncMock(return_value={"release_id": None, "status": None}))
    _, renders = await header()
    assert [request.root.props["value"]["zh"] for request in renders] == ["实时语义"]

    monkeypatch.setattr(extension._api, "session_release",
                        AsyncMock(return_value={"release_id": "rel_82b6ee8f643e", "status": "invalid"}))
    _, renders = await header()
    assert [(request.root.props["value"]["zh"], request.root.props["type"]) for request in renders] == [
        ("版本已失效", "danger")]

    # 任务的第一轮对话开始时才建立绑定：引擎里还没有它的产品会话时重查，查到后显示
    late = AsyncMock(side_effect=[EngineRejected("SESSION_NOT_FOUND", "missing"),
                                  {"release_id": "rel_1", "status": "active"}])
    monkeypatch.setattr(extension._api, "session_release", late)
    _, renders = await header()
    assert [request.root.props["value"]["zh"] for request in renders] == ["版本 rel_1"]
    assert late.await_count == 2

    # 不属于任何工作空间的任务、不建立绑定的会话类型、引擎不可达：不显示标签
    monkeypatch.setattr(extension._api, "session_release", release)
    monkeypatch.setattr(entry, "get_session_metadata", lambda session_id: {"work_mode": "work"})
    _, renders = await header()
    assert renders == []
    monkeypatch.setattr(entry, "get_session_metadata",
                        lambda session_id: {"workspace_id": "ws-1", "work_mode": "work"})
    monkeypatch.setattr(entry, "is_npc_session", lambda metadata: True)
    _, renders = await header()
    assert renders == []
    monkeypatch.setattr(entry, "is_npc_session", lambda metadata: False)
    monkeypatch.setattr(extension._api, "session_release", AsyncMock(side_effect=WorkspaceError({"zh": "x", "en": "x"})))
    _, renders = await header()
    assert renders == []

    # fork 出的新任务在第一轮对话开始前还没有绑定行：显示它届时将继承的来源绑定
    monkeypatch.setattr(entry, "get_session_metadata",
                        lambda session_id: {"workspace_id": "ws-1", "work_mode": "work", "forked_from": "source-9"})
    fresh = AsyncMock(side_effect=[EngineRejected("SESSION_NOT_FOUND", "missing"),
                                   {"release_id": "rel_82b6ee8f643e", "status": "active"}])
    monkeypatch.setattr(extension._api, "session_release", fresh)
    _, renders = await header()
    assert [request.root.props["value"]["zh"] for request in renders] == ["版本 rel_82b6ee8f64…"]
    assert [args for args, _ in fresh.await_args_list] == [("ws-1", "task-1"), ("ws-1", "source-9")]

    # 来源也未绑定时，fork 显示的也是「实时语义」——与它第一轮对话时实际接管的绑定一致
    monkeypatch.setattr(extension._api, "session_release", AsyncMock(
        side_effect=[EngineRejected("SESSION_NOT_FOUND", "missing"), {"release_id": None, "status": None}]))
    _, renders = await header()
    assert [request.root.props["value"]["zh"] for request in renders] == ["实时语义"]

    # 来源也没有产品会话（早期的链式 fork 等）：不显示
    monkeypatch.setattr(extension._api, "session_release",
                        AsyncMock(side_effect=EngineRejected("SESSION_NOT_FOUND", "missing")))
    _, renders = await header()
    assert renders == []


@pytest.mark.asyncio
async def test_zip_installs_as_real_v2_package(tmp_path):
    from openjiuwen.core.events import ExtensionEventBus
    from openjiuwen.core.extension.registry import Registry

    from jiuwenswarm.extensions_v2.webui.contributions import WebUICatalogService
    from jiuwenswarm.extensions_v2.webui.runtime import WebUIRuntime
    from jiuwenswarm.extensions_v2.webui.transport import RenderTransport

    archive = tmp_path / "iframe-pages.zip"
    with ZipFile(archive, "w") as zipped:
        for name in ("manifest.json", "entry.py", "workspaces.py"):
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
    from dataswarm.extension.iframe_pages.workspaces import SELECT, Workspace
    from jiuwenswarm.extensions_v2.webui.models import UiActionInput
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://engine.example/")
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "http://127.0.0.1:30099/")
    extension = entry.create_extension()
    monkeypatch.setattr(extension._workspaces._api, "list", AsyncMock(return_value=(
        Workspace("ws-1", "销售空间"), Workspace("ws-2", "财务空间"),
    )))

    ops, renders = _ops()
    await extension._make_ready(entry.SLOT_MENU)(_event(entry.SLOT_MENU), ops, _accept())
    assert [request.target.instance_key for request in renders] == [
        f"ds.page.{page[0]}" for page in entry.PAGES
    ]
    assert {request.root.component for request in renders} == {"MenuItem"}
    assert all(validate_request(request).ok for request in renders)
    assert [request.root.props["title"]["zh"] for request in renders] == [
        "数据资产", "数据接入", "指标语义", "业务术语", "业务知识", "本体工作台", "语义版本",
    ]
    orders = [request.root.props["order"] for request in renders]
    assert orders == sorted(set(orders)) and 100 < orders[0] and orders[-1] < 200
    assert [request.root.props["icon"] for request in renders] == [page[3] for page in entry.PAGES]
    whitelist = json.loads(
        (ROOT / "jiuwenswarm/channels/web/frontend/src/features/webui/icons/whitelist.json").read_text(encoding="utf-8")
    )
    assert {page[3] for page in entry.PAGES} <= set(whitelist["icons"]) | set(whitelist["aliases"])
    policy = entry.MENU_POLICY
    assert all(request.root.props["menuPolicy"] == policy for request in renders)
    assert policy["enableOverflow"] is True
    assert policy["maxVisible"] == len(entry.PAGES) + 3
    overrides = {item["builtin"]: item["order"] for item in policy["orderOverrides"]}
    assert set(overrides) == {"skills", "settings", "chat"}
    assert overrides["chat"] < orders[0]
    assert orders[-1] < overrides["skills"] < overrides["settings"] < 200

    ops, renders = _ops()
    main_event = _event(entry.SLOT_MENU_MAIN, instance_key="ds.page.glossary")
    await extension._make_ready(entry.SLOT_MENU_MAIN)(main_event, ops, _accept())
    assert renders[0].root.component == "Iframe"
    assert renders[0].root.props["src"] == {
        language: f"https://engine.example/embed?page=glossary&workspace_id=ws-1&embed=1&lang={language}"
        for language in ("zh", "en")
    }
    assert validate_request(renders[0]).ok
    assert renders[0].root.props["title"]["zh"] == "业务术语"

    ops, renders = _ops()
    await extension._make_ready(entry.SLOT_FOOTER)(_event(entry.SLOT_FOOTER), ops, _accept())
    assert validate_request(renders[0]).ok
    menu = renders[0].root.children[0]
    assert menu.component == "Popover"
    assert menu.events["ui.change"]["args"] == {"workspace_id": "ws-1", "chosen": False}
    footer_target = renders[0].target

    ops, renders = _ops()
    select = SimpleNamespace(event_input=UiActionInput("ui.click", footer_target, {
        "action_id": SELECT, "args": {"workspace_id": "ws-2"}, "data": {},
    }))
    assert (await extension.on_workspace_action(select, ops, _accept())).accepted
    footer, page = renders
    assert footer.root.children[0].events["ui.change"]["args"] == {"workspace_id": "ws-2", "chosen": True}
    assert page.target.instance_key == "ds.page.glossary"
    assert all("workspace_id=ws-2" in src for src in page.root.props["src"].values())

    ops, renders = _ops()
    unknown = SimpleNamespace(event_input=UiActionInput("ui.click", footer_target, {
        "action_id": SELECT, "args": {"workspace_id": "gone"}, "data": {},
    }))
    assert not (await extension.on_workspace_action(unknown, ops, _accept())).accepted
    assert renders == []


@pytest.mark.asyncio
async def test_selected_workspace_persisted_in_ops_state_survives_refresh(monkeypatch):
    from dataswarm.extension.iframe_pages import entry
    from dataswarm.extension.iframe_pages.workspaces import SELECT, Workspace
    from jiuwenswarm.extensions_v2.webui.models import RenderStatus, RenderTarget, UiActionInput

    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://engine.example/")
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "http://127.0.0.1:30099/")
    extension = entry.create_extension()
    monkeypatch.setattr(extension._workspaces._api, "list", AsyncMock(return_value=(
        Workspace("ws-1", "销售空间"), Workspace("ws-2", "财务空间"),
    )))
    stored = {"selected_workspace": {"workspace_id": "ws-2"}}

    def ops_with_state():
        renders = []

        async def render(request):
            renders.append(request)
            return SimpleNamespace(status=RenderStatus.DELIVERED)

        async def state_get(ref):
            value = stored.get(ref.key)
            return SimpleNamespace(exists=value is not None, value=value, version=1 if value else 0)

        async def state_set(ref, value):
            stored[ref.key] = value
            return SimpleNamespace(is_set=True, changed=True, version=1)

        ops = SimpleNamespace(
            package_metadata=SimpleNamespace(package_id=PACKAGE),
            ui=SimpleNamespace(render=render),
            state=SimpleNamespace(get=state_get, set=state_set),
        )
        return ops, renders

    def event(slot_id, connection_id, instance_key=""):
        target = RenderTarget("", slot_id, PACKAGE, instance_key, "application", connection_id)
        return SimpleNamespace(event_input=UiActionInput("ui.ready", target))

    # A new connection after F5 restores the stored workspace before rendering the Iframe.
    ops, renders = ops_with_state()
    await extension._make_ready(entry.SLOT_MENU_MAIN)(
        event(entry.SLOT_MENU_MAIN, "browser-f5", "ds.page.glossary"), ops, _accept())
    assert all("workspace_id=ws-2" in src for src in renders[0].root.props["src"].values())

    ops, renders = ops_with_state()
    await extension._make_ready(entry.SLOT_FOOTER)(
        event(entry.SLOT_FOOTER, "browser-f5"), ops, _accept())
    footer_target = renders[0].target
    menu = renders[0].root.children[0]
    assert menu.events["ui.change"]["args"] == {"workspace_id": "ws-2", "chosen": True}

    # Switching persists the new workspace.
    ops, renders = ops_with_state()
    select = SimpleNamespace(event_input=UiActionInput("ui.click", footer_target, {
        "action_id": SELECT, "args": {"workspace_id": "ws-1"}, "data": {},
    }))
    assert (await extension.on_workspace_action(select, ops, _accept())).accepted
    assert stored == {"selected_workspace": {"workspace_id": "ws-1"}}
    assert renders[0].root.children[0].events["ui.change"]["args"] == {"workspace_id": "ws-1", "chosen": True}

    # Another refresh starts from the newly persisted workspace.
    ops, renders = ops_with_state()
    await extension._make_ready(entry.SLOT_MENU_MAIN)(
        event(entry.SLOT_MENU_MAIN, "browser-f5-2", "ds.page.glossary"), ops, _accept())
    assert all("workspace_id=ws-1" in src for src in renders[0].root.props["src"].values())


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
