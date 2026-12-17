# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contribute an application-scoped settings entry without handling embedding credentials."""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlsplit

from jiuwenswarm.extensions_v2.webui.models import RenderNode, UiRenderInput

PACKAGE = "dataswarm.embedding.settings"


def _settings_url() -> str:
    base = (os.getenv("DATASWARM_ENGINE_PUBLIC_URL") or os.getenv("DATASWARM_ENGINE_URL")
            or "http://127.0.0.1:" + (os.getenv("DATASWARM_ENGINE_PORT") or "30003"))
    parsed = urlsplit(base)
    local = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if (not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment
            or (parsed.scheme != "https" and not (local and parsed.scheme == "http"))):
        raise ValueError("invalid knowledge service URL")
    return base.rstrip("/") + "/settings/embedding/"


class EmbeddingSettings:
    """Use the public V2 settings slot. Only the dedicated service page submits configuration."""

    def register(self, registrar: Any) -> None:
        """Subscribe solely to this contribution, independent of the current chat."""
        registrar.register_event_handler("ui.ready", self.ready, {
            "target.slot_id": "application.settings", "target.package_id": PACKAGE,
            "target.instance_key": "connection",
        })

    async def ready(self, event: Any, ops: Any, event_next: Any) -> Any:
        """Render a link scoped to the requesting browser connection."""
        receipt = await event_next(event)
        if not receipt.accepted:
            return receipt
        try:
            url = _settings_url()
        except ValueError:
            node = RenderNode("Text", {"value": "请为知识服务设置有效的 HTTPS 地址或本机地址。", "type": "danger"})
        else:
            node = RenderNode("Button", {"type": "primary", "value": {"zh": "管理连接", "en": "Manage connection"},
                                         "href": url, "target": "_blank"})
        await ops.ui.render(UiRenderInput(target=event.event_input.target, root=node))
        return receipt


def create_extension() -> EmbeddingSettings:
    """Build the V2 contribution."""
    return EmbeddingSettings()
