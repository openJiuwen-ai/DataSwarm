# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Drive the gateway plugin that records the workspace of page-created scheduled tasks."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
import pytest_asyncio
from agent_gateway.extensions_v2.event_types.gateway import register_gateway_request_events
from agent_gateway.extensions_v2.models import EVENT_GATEWAY_REQUEST, GatewayRequestInput, GatewayRequestOutput
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.extension.registry import Registry

from dataswarm.extension.cron_workspace import entry
from jiuwenswarm.runtime.cron import workspace_binding

pytestmark = pytest.mark.asyncio
MANIFEST = Path(entry.__file__).with_name("manifest.json")


@pytest_asyncio.fixture
async def send(tmp_path, monkeypatch):
    """Send one browser request through the gateway's event chain with the plugin installed."""
    monkeypatch.setattr(workspace_binding, "_binding_path", lambda: tmp_path / "cron_workspaces.json")
    archive = tmp_path / "cron-workspace.zip"
    with ZipFile(archive, "w") as zipped:
        for name in ("manifest.json", "entry.py"):
            zipped.write(MANIFEST.with_name(name), name)
    bus, registry = ExtensionEventBus(), Registry()
    native = AsyncMock(return_value=GatewayRequestOutput())
    await registry.init(bus, host_event_types=lambda target: register_gateway_request_events(target, native))
    await registry.open_install_dir(tmp_path / "plugins", report_path=tmp_path / "report.yaml", domain="gateway")
    await registry.load_installed()
    report, = await registry.install(archive)
    assert report.status == "SUCCESS", report.error

    async def request(method, params):
        native.reset_mock()
        output = await bus.trigger(Event(EVENT_GATEWAY_REQUEST, GatewayRequestInput(method=method, params=params)),
                                   None)
        return output, native.await_count

    yield request
    await registry.uninstall("dataswarm.cron.workspace")
    await registry.begin_shutdown()
    await registry.close()


async def test_manifest_targets_the_gateway():
    package = json.loads(MANIFEST.read_text(encoding="utf-8"))["package"]
    assert (package["id"], package["domain"]) == ("dataswarm.cron.workspace", "gateway")


async def test_page_task_is_recorded_and_answered_by_the_gateway(send):
    output, forwarded = await send(entry.METHOD, {"job_id": "j1", "workspace_id": " sales "})
    assert (output.route, dict(output.response)) == ("consume", {"job_id": "j1", "workspace_id": "sales"})
    assert forwarded == 0
    assert workspace_binding.get_cron_workspace("j1") == "sales"


@pytest.mark.parametrize("params", [{}, {"job_id": "j1"}, {"workspace_id": "sales"}, {"job_id": " ", "workspace_id": "s"}])
async def test_incomplete_request_is_refused(send, params):
    output, _ = await send(entry.METHOD, params)
    assert (output.route, output.error["code"]) == ("deny", "BAD_REQUEST")


async def test_unwritable_record_is_reported(send, monkeypatch):
    def fail():
        raise OSError("disk full")

    monkeypatch.setattr(workspace_binding, "_binding_path", fail)
    output, _ = await send(entry.METHOD, {"job_id": "j1", "workspace_id": "sales"})
    assert (output.route, output.error["code"]) == ("deny", "WORKSPACE_NOT_RECORDED")


async def test_other_requests_pass_through(send):
    output, forwarded = await send("cron.job.create", {"name": "daily"})
    assert (output.route, forwarded) == ("forward", 1)
