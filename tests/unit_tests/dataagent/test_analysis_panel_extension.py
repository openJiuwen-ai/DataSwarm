# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the analysis-panel adaptation plugin declaration, rendering and entry card."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "dataswarm/adapters/jiuwenswarm/analysis_panel/plugin"
PACKAGE = "dataswarm.analysis.panel"


def _event(slot_id: str, *, session_id: str = "session-1", instance_key: str = "", payload: dict | None = None):
    from jiuwenswarm.extensions_v2.webui.models import RenderTarget, UiActionInput

    target = RenderTarget(
        session_id=session_id,
        slot_id=slot_id,
        package_id=PACKAGE,
        instance_key=instance_key,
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
        session_context=SimpleNamespace(session_id="session-1"),
        ui=SimpleNamespace(render=render),
    )
    return ops, renders


def _accept():
    from jiuwenswarm.extensions_v2.webui.models import UiActionOutput

    return AsyncMock(return_value=UiActionOutput(accepted=True, status="ok"))


def _nodes(root):
    yield root
    for child in root.children:
        yield from _nodes(child)


def test_manifest_declares_panel_and_reply_card_slots():
    from jiuwenswarm.extensions_v2.webui.contributions import load_package_ui

    record = SimpleNamespace(root=SOURCE, package_id=PACKAGE)
    items = load_package_ui(record)
    assert [item.slot for item in items] == [
        "conversation.panel.right",
        "conversation.header.actions",
        "conversation.session.content.after",
    ]
    assert all(item.renderer == {"kind": "webui-tree"} for item in items)


def test_engine_url_defaults_and_validation(monkeypatch):
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry

    for name in ("DATASWARM_ENGINE_PUBLIC_URL", "DATASWARM_ENGINE_URL", "DATASWARM_ENGINE_PORT"):
        monkeypatch.delenv(name, raising=False)
    assert entry._engine_public_base() == "http://127.0.0.1:30003"
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "http://127.0.0.1:30099/")
    assert entry._engine_public_base() == "http://127.0.0.1:30099"
    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://engine.example/")
    assert entry._engine_public_base() == "https://engine.example"
    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "ftp://engine.example")
    with pytest.raises(ValueError):
        entry._engine_public_base()


def test_workspace_id_uses_session_metadata(monkeypatch):
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry
    from jiuwenswarm.server.runtime.session import session_metadata

    monkeypatch.setattr(session_metadata, "get_session_metadata", lambda sid: {"workspace_id": "ws-1"})
    assert entry._workspace_id("session-1") == "ws-1"
    monkeypatch.setattr(session_metadata, "get_session_metadata", lambda sid: {})
    assert entry._workspace_id("session-1") == "default"
    assert entry._workspace_id("") == "default"


@pytest.mark.asyncio
async def test_panel_ready_renders_iframe_with_open_when(monkeypatch):
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    monkeypatch.setattr(entry, "_workspace_id", lambda session_id: "ws-1")

    async def page_url(self, ops, *, session_id, workspace_id):
        return f"/extension-assets/route/id/index.html?session_id={session_id}&workspace_id={workspace_id}"

    monkeypatch.setattr(entry.AnalysisPanel, "_page_url", page_url)
    extension = entry.create_extension()
    ops, renders = _ops()
    await extension._make_ready(entry.SLOT_PANEL)(_event(entry.SLOT_PANEL), ops, _accept())
    request = renders[0]
    assert request.target.slot_id == "conversation.panel.right"
    assert request.target.instance_key == entry.PANEL_INSTANCE_KEY
    assert request.target.session_id == "session-1"
    assert request.open_when == ("tool.call:analysis_task", "tool.done:analysis_task")
    assert request.root.component == "Iframe"
    assert request.root.props["title"] == {"zh": "分析依据", "en": "Analysis Basis"}
    assert "session_id=session-1" in request.root.props["src"]
    assert validate_request(request).ok


@pytest.mark.asyncio
async def test_panel_ready_reports_missing_assets_as_text(monkeypatch):
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry

    monkeypatch.setattr(entry, "_workspace_id", lambda session_id: "ws-1")
    monkeypatch.setattr(entry, "ASSETS_DIR", Path("/nonexistent-analysis-panel-assets"))
    monkeypatch.setattr(entry, "current_connection", lambda: SimpleNamespace(connection_id="browser", closed=False))
    extension = entry.create_extension()
    ops, renders = _ops()
    await extension._make_ready(entry.SLOT_PANEL)(_event(entry.SLOT_PANEL), ops, _accept())
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    assert validate_request(renders[0]).ok
    assert renders[0].root.component == "Panel"
    assert renders[0].root.children[0].component == "Text"
    assert renders[0].root.children[0].props["type"] == "danger"


@pytest.mark.asyncio
async def test_panel_page_resource_is_published_once_per_connection(monkeypatch, tmp_path):
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry

    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text("<html></html>", encoding="utf-8")
    (assets / "assets").mkdir()
    (assets / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    created = []
    released = []

    class _Directory:
        def __init__(self, path: Path, resource_id: str):
            self.path = path
            self.resource_id = resource_id

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    async def create_resource_dir():
        directory = tmp_path / f"resource-{len(created) + 1}"
        directory.mkdir()
        item = _Directory(directory, f"resource-{len(created) + 1}")
        created.append(item)
        return item

    asset_urls = []

    async def asset_url(path, *, resource_id=""):
        asset_urls.append((path, resource_id))
        return f"/extension-assets/route/{resource_id}/{path}"

    async def release_resources(resource_id):
        released.append(resource_id)

    ops = SimpleNamespace(
        ui=SimpleNamespace(
            create_resource_dir=create_resource_dir,
            asset_url=asset_url,
            release_resources=release_resources,
        )
    )
    connection = SimpleNamespace(connection_id="browser", closed=False)
    monkeypatch.setattr(entry, "ASSETS_DIR", assets)
    monkeypatch.setattr(entry, "current_connection", lambda: connection)
    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://engine.example")
    extension = entry.create_extension()
    first = await extension._page_url(ops, session_id="s1", workspace_id="w1")
    second = await extension._page_url(ops, session_id="s2", workspace_id="w1")
    assert "session_id=s1" in first and "session_id=s2" in second
    assert "engine=https%3A%2F%2Fengine.example" in first
    assert len(created) == 1
    assert (created[0].path / "assets" / "app.js").read_text(encoding="utf-8") == "console.log(1)"
    assert asset_urls == [("index.html", "resource-1"), ("index.html", "resource-1")]
    assert released == []


@pytest.mark.asyncio
async def test_card_ready_renders_entry_and_open_click_is_accepted(monkeypatch):
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    monkeypatch.setattr(entry, "_workspace_id", lambda session_id: "ws-1")
    monkeypatch.setattr(
        entry,
        "_fetch_latest",
        lambda session_id, workspace_id: {
            "analysis_id": "an-1",
            "session_id": "session-1",
            "question": "华东区销售额环比下降原因",
            "current_stage": "取数执行",
            "status": "running",
            "intent": {"question_std": "按区域分析销售变动", "mentions": [{"text": "销售额"}]},
            "tasks": {
                "a": {
                    "spec": {"purpose": "核对订单"},
                    "completion": {"status": "completed"},
                    "results": [{"sql": "SELECT secret_field"}, {"kind": "computation"}],
                },
                "b": {"spec": {"purpose": "统计退款"}, "status": "running", "result": {"sql": "SELECT 2"}},
            },
            "current_answer": {"summary": "退款增加，仍需核对范围。"},
            "task_count": 5,
            "completed_tasks": 3,
        },
    )
    extension = entry.create_extension()
    ops, renders = _ops()
    event = _event(entry.SLOT_CARD, instance_key="reply-1")
    await extension._make_ready(entry.SLOT_CARD)(event, ops, _accept())
    request = renders[0]
    assert request.target.slot_id == "conversation.session.content.after"
    assert request.target.instance_key == "reply-1"
    assert request.root.component == "Box"
    texts = [child.props.get("value") for child in _nodes(request.root) if child.component == "Text"]
    assert {"zh": "分析依据", "en": "Analysis Basis"} in texts
    assert "3/5 个子任务已完成" in texts
    for detail in ("取数执行", "按区域分析销售变动", "销售额", "核对订单", "统计退款", "2 条 SQL", "退款增加"):
        assert detail in str(texts)
    assert "secret_field" not in str(request.root)
    fill = next(node for node in _nodes(request.root) if node.props.get("style", {}).get("width") == "60%")
    assert fill.props["style"]["display"] == "block"
    button = next(child for child in _nodes(request.root) if child.component == "Button")
    assert button.props["openPanel"] == entry.PANEL_INSTANCE_KEY
    assert button.events == {"ui.click": {"id": entry.CARD_ACTION_OPEN}}
    assert validate_request(request).ok
    assert renders[1].target.slot_id == entry.SLOT_SUMMARY
    assert "3/5" in renders[1].root.props["value"]

    from jiuwenswarm.extensions_v2.webui.models import UiActionInput

    click = SimpleNamespace(
        event_input=UiActionInput("ui.click", request.target, {"action_id": entry.CARD_ACTION_OPEN})
    )
    receipt = await extension.on_open(click, ops, _accept())
    assert receipt.accepted is True


def test_report_card_is_bounded_and_distinguishes_delivery_from_generation():
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry

    data = {
        "status": "completed",
        "question": "统计销售额",
        "current_stage": "报告校验与交付",
        "task_count": 12,
        "completed_tasks": 12,
        "tasks": {str(i): {"spec": {"purpose": f"任务名称{i}"}, "status": "succeeded"} for i in range(12)},
        "report": {"delivery_status": "rendered", "summary": "销售额为 128 元。" + "长" * 10000},
    }

    def content():
        return str([n.props["value"] for n in _nodes(entry._reply_card(data)) if n.component == "Text"])

    preview = content()
    assert "报告已生成" in preview and "报告已发送" not in preview
    assert "销售额为 128 元" in preview and len(preview) < 850
    assert "任务名称0" in preview and "任务名称9" not in preview
    data["report"]["delivery_status"] = "sent"
    assert "报告已发送" in content()
    data = {"question": "先看范围", "status": "running", "current_stage": "问题登记"}
    assert "先看范围" in content() and "0/0" not in content() and "报告已" not in content()


@pytest.mark.asyncio
async def test_header_opens_panel_without_reply_instance(monkeypatch):
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    monkeypatch.setattr(entry, "_workspace_id", lambda _: "ws")
    monkeypatch.setattr(
        entry,
        "_fetch_latest",
        lambda *_: {
            "status": "completed",
            "task_count": 2,
            "completed_tasks": 2,
        },
    )
    ops, renders = _ops()
    await entry.create_extension()._make_ready(entry.SLOT_SUMMARY)(_event(entry.SLOT_SUMMARY), ops, _accept())
    (summary,) = renders
    assert validate_request(summary).ok
    assert summary.target.slot_id == entry.SLOT_SUMMARY
    assert summary.root.props["value"] == "分析依据 · 已完成 · 2/2"
    assert summary.root.props["openPanel"] == entry.PANEL_INSTANCE_KEY


def test_summary_skips_only_expired_empty_registration_and_rejects_foreign_data(monkeypatch):
    import io
    import json

    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry

    registration = {
        "session_id": "s",
        "workspace_id": "w",
        "revision": 0,
        "status": "running",
        "limits": {"wall_seconds": 600},
        "created_at": "2000-01-01T00:00:00+00:00",
    }
    saved = {**registration, "status": "completed", "revision": 8}
    items = [{**saved, "workspace_id": "other"}, {**saved, "session_id": "other"}, registration, saved]
    monkeypatch.setattr(
        entry.urllib.request,
        "urlopen",
        lambda *_a, **_k: io.BytesIO(json.dumps({"data": {"items": items}}).encode()),
    )
    assert entry._fetch_latest("s", "w") == saved
    registration["created_at"] = "2099-01-01T00:00:00+00:00"
    assert entry._fetch_latest("s", "w") == registration
    assert entry._fetch_latest("none", "w") is None


@pytest.mark.asyncio
async def test_card_ready_skips_when_no_analysis(monkeypatch):
    from dataswarm.adapters.jiuwenswarm.analysis_panel.plugin import entry

    monkeypatch.setattr(entry, "_workspace_id", lambda session_id: "ws-1")
    monkeypatch.setattr(entry, "_fetch_latest", lambda session_id, workspace_id: None)
    extension = entry.create_extension()
    ops, renders = _ops()
    await extension._make_ready(entry.SLOT_CARD)(_event(entry.SLOT_CARD, instance_key="reply-1"), ops, _accept())
    assert renders == []


@pytest.mark.asyncio
async def test_zip_installs_as_real_v2_package(tmp_path):
    from openjiuwen.core.events import ExtensionEventBus
    from openjiuwen.core.extension.registry import Registry

    from jiuwenswarm.extensions_v2.webui.contributions import WebUICatalogService
    from jiuwenswarm.extensions_v2.webui.runtime import WebUIRuntime
    from jiuwenswarm.extensions_v2.webui.transport import RenderTransport

    archive = tmp_path / "analysis-panel.zip"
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
        (report,) = await registry.install(archive)
        assert report.status == "SUCCESS", report.error
        assert [package.package_id for package in registry.runtime.active_packages()] == [PACKAGE]
    finally:
        if registry.runtime.active_packages():
            await registry.uninstall(PACKAGE)
        await registry.begin_shutdown()
        await registry.close()
