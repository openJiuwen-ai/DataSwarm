# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contribute an application-scoped settings entry without handling embedding credentials."""

from __future__ import annotations

import asyncio
import os
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jiuwenswarm.extensions_v2.webui.call_context import WebUIConnectionContext, current_connection
from jiuwenswarm.extensions_v2.webui.models import RenderNode, UiRenderInput

PACKAGE = "dataswarm.embedding.settings"


def _api_url() -> str:
    base = (
        os.getenv("DATASWARM_ENGINE_PUBLIC_URL")
        or os.getenv("DATASWARM_ENGINE_URL")
        or "http://127.0.0.1:" + (os.getenv("DATASWARM_ENGINE_PORT") or "30003")
    )
    if any(ch.isspace() or ord(ch) < 32 or ch in "\\?#\x7f" for ch in base):
        raise ValueError("invalid knowledge service URL")
    parsed = urlsplit(base)
    local = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.port == 0
        or parsed.netloc.endswith(":")
        or (parsed.scheme != "https" and not (local and parsed.scheme == "http"))
    ):
        raise ValueError("invalid knowledge service URL")
    return base.rstrip("/") + "/api/dataagent/metrics/embedding-config"


class EmbeddingSettings:
    """Publish the installed plugin's page for each active settings connection."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pages: dict[str, tuple[WebUIConnectionContext, str, str]] = {}

    async def _page(self, ops: Any, endpoint: str) -> str:
        connection = current_connection()
        if connection is None or connection.closed:
            raise ValueError("no active WebUI connection")
        async with self._lock:
            # The host revokes resources on disconnect. Do not exhaust its per-connection limit on repeated ready.
            self._pages = {key: page for key, page in self._pages.items() if not page[0].closed}
            previous = self._pages.get(connection.connection_id)
            if previous and previous[1] == endpoint:
                return await ops.ui.asset_url("index.html", resource_id=previous[2])

            assets = Path(__file__).parent / "assets"
            directory = await ops.ui.create_resource_dir()
            try:
                async with directory:
                    template = (assets / "index.html").read_text(encoding="utf-8")
                    html = template.replace("__API_URL__", escape(endpoint, quote=True))
                    (directory.path / "index.html").write_text(html, encoding="utf-8")
                    for name in ("settings.css", "settings.js"):
                        (directory.path / name).write_bytes((assets / name).read_bytes())
                href = await ops.ui.asset_url("index.html", resource_id=directory.resource_id)
            except (OSError, ValueError, asyncio.CancelledError):
                await ops.ui.release_resources(directory.resource_id)
                raise
            self._pages[connection.connection_id] = (connection, endpoint, directory.resource_id)
            if previous:
                await ops.ui.release_resources(previous[2])
            return href

    def register(self, registrar: Any) -> None:
        """Subscribe solely to this contribution, independent of the current chat."""
        registrar.register_event_handler(
            "ui.ready",
            self.ready,
            {
                "target.slot_id": "application.settings",
                "target.package_id": PACKAGE,
                "target.instance_key": "connection",
            },
        )

    async def ready(self, event: Any, ops: Any, event_next: Any) -> Any:
        """Render a link scoped to the requesting browser connection."""
        receipt = await event_next(event)
        if not receipt.accepted:
            return receipt
        try:
            url = await self._page(ops, _api_url())
        except (OSError, ValueError):
            node = RenderNode("Text", {"value": "无法打开设置页，请检查插件资源和知识服务地址。", "type": "danger"})
        else:
            node = RenderNode(
                "Button",
                {
                    "type": "primary",
                    "value": {"zh": "管理连接", "en": "Manage connection"},
                    "href": url,
                    "target": "_blank",
                },
            )
        await ops.ui.render(UiRenderInput(target=event.event_input.target, root=node))
        return receipt


def create_extension() -> EmbeddingSettings:
    """Build the V2 contribution."""
    return EmbeddingSettings()
