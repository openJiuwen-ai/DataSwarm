# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contribute the DataSwarm business pages as extension V2 menu entries and hosted iframes.

The plugin only contributes navigation and the host-managed ``Iframe`` URL. The business
SPA and APIs are served same-origin by the knowledge engine runtime; the plugin neither
bundles frontend files nor starts a sidecar service. Workspace options come from the
existing knowledge runtime workspace API.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any

from openjiuwen.core.events import Event, EventHandler, EventHandlerOps, EventNext, HandlerLevel
from openjiuwen.core.extension import ExtensionRegistrar

from jiuwenswarm.extensions_v2.webui.constants import CODE_DELIVERY_FAILED, MAX_LIST_ITEMS, WebUIEvent
from jiuwenswarm.extensions_v2.webui.models import (
    RenderNode,
    RenderStatus,
    UiActionInput,
    UiActionOutput,
    UiRenderInput,
)

logger = logging.getLogger(__name__)

PACKAGE_ID = "dataswarm.iframe.pages"
DEFAULT_ENGINE_PORT = "30003"
DEFAULT_WORKSPACE = "default-ws"

SLOT_MENU = "application.menu"
SLOT_MENU_MAIN = "application.menu.main"
SLOT_FOOTER = "application.sidebar.footer"

MENU_INSTANCE_PREFIX = "ds.page."
FOOTER_INSTANCE_KEY = "ds.iframe.footer"
FOOTER_SELECT_CHANGE_ID = "ds.iframe.footer.select.change"

PAGES: tuple[tuple[str, str, str, str], ...] = (
    ("data-management", "数据资产", "Data Assets", "database"),
    ("data-source", "数据接入", "Data Source", "server"),
    ("metrics-v2", "指标语义", "Metrics Semantics", "chart-column"),
    ("glossary", "业务术语", "Business Terms", "list"),
    ("business-knowledge", "业务知识", "Business Knowledge", "file-text"),
    ("semantic-browser", "本体工作台", "Ontology Workbench", "workflow"),
)
# Built-in entries sit at multiples of 100; these values place the pages between "Tasks" (100) and "Agents" (200).
MENU_ORDER_START = 110
MENU_ORDER_STEP = 10
PAGE_LABELS = {page_id: (zh, en) for page_id, zh, en, _icon in PAGES}
PAGE_IDS = frozenset(PAGE_LABELS)
DEFAULT_PAGE = PAGES[0][0]


def page_from_instance_key(instance_key: str) -> str:
    """Map the host menu instance key back to a page id, falling back to the first page."""
    if instance_key.startswith(MENU_INSTANCE_PREFIX):
        candidate = instance_key[len(MENU_INSTANCE_PREFIX):]
        if candidate in PAGE_IDS:
            return candidate
    return DEFAULT_PAGE


def _validated_base(value: str, env_name: str) -> str:
    """Validate an HTTP(S) base URL without credentials, query or fragment."""
    cleaned = value.strip().rstrip("/")
    if not cleaned or any(ch.isspace() or ord(ch) < 32 or ch in "\\?#\x7f" for ch in cleaned):
        raise ValueError(f"invalid {env_name}")
    parsed = urllib.parse.urlsplit(cleaned)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise ValueError(f"invalid {env_name}")
    return cleaned


def _default_engine_url() -> str:
    return f"http://127.0.0.1:{os.getenv('DATASWARM_ENGINE_PORT') or DEFAULT_ENGINE_PORT}"


def _engine_internal_base() -> str:
    """Knowledge runtime origin used by this Handler for workspace discovery."""
    return _validated_base(os.getenv("DATASWARM_ENGINE_URL") or _default_engine_url(), "DATASWARM_ENGINE_URL")


def _engine_public_base() -> str:
    """Knowledge runtime origin used by the browser to load the embedded SPA."""
    return _validated_base(
        os.getenv("DATASWARM_ENGINE_PUBLIC_URL") or os.getenv("DATASWARM_ENGINE_URL") or _default_engine_url(),
        "DATASWARM_ENGINE_PUBLIC_URL",
    )


def _http_get_json(url: str, timeout: float = 3.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


async def fetch_workspace_options() -> list[dict[str, str]]:
    """Return Select options from the knowledge runtime workspace API."""
    try:
        payload = await asyncio.to_thread(_http_get_json, f"{_engine_internal_base()}/api/dataagent/workspaces")
    except Exception:
        logger.warning("[dataswarm-iframe] workspace list unavailable; using default workspace", exc_info=True)
        payload = None
    items = payload.get("workspaces") if isinstance(payload, dict) else None
    options: list[dict[str, str]] = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            workspace_id = str(item.get("workspace_id") or "").strip()
            if not workspace_id:
                continue
            options.append({
                "value": workspace_id,
                "label": str(item.get("name") or workspace_id),
            })
    if not options:
        options = [{"value": DEFAULT_WORKSPACE, "label": "默认空间"}]
    return options


@dataclass
class PluginState:
    """Per-connection workspace selection and rendered slot targets."""

    current_workspace: str = DEFAULT_WORKSPACE
    menu_targets: dict[str, Any] = field(default_factory=dict)
    main_targets: dict[str, Any] = field(default_factory=dict)
    footer_target: Any | None = None


class DataSwarmIframePages:
    """Render menu entries, the selected business page Iframe and a workspace footer selector."""

    def __init__(self) -> None:
        self._states: dict[str, PluginState] = {}

    def _state(self, connection_key: str) -> PluginState:
        return self._states.setdefault(connection_key, PluginState())

    def register(self, registrar: ExtensionRegistrar) -> None:
        for slot_id in (SLOT_MENU, SLOT_MENU_MAIN, SLOT_FOOTER):
            registrar.register_event_handler(
                WebUIEvent.READY.value,
                self._make_ready(slot_id),
                {"target.slot_id": slot_id},
                HandlerLevel.USER,
            )
        registrar.register_event_handler(
            WebUIEvent.CHANGE.value,
            self.on_footer_change,
            {"target.slot_id": SLOT_FOOTER, "payload.action_id": FOOTER_SELECT_CHANGE_ID},
            HandlerLevel.USER,
        )

    @staticmethod
    async def _render(ops: EventHandlerOps, target: Any, root: RenderNode) -> bool:
        try:
            output = await ops.ui.render(UiRenderInput(target=target, root=root))
        except Exception:
            logger.warning("[dataswarm-iframe] ui.render failed", exc_info=True)
            return False
        return output is not None and output.status is RenderStatus.DELIVERED

    def _make_ready(self, slot_id: str) -> EventHandler:
        async def on_ready(event: Event, ops: EventHandlerOps | None, next_handler: EventNext) -> UiActionOutput:
            request = event.event_input
            if not isinstance(request, UiActionInput):
                raise TypeError("ui.ready requires UiActionInput")

            receipt = await next_handler(event)
            if not isinstance(receipt, UiActionOutput):
                raise TypeError("ui.ready must return UiActionOutput")
            if not receipt.accepted:
                return receipt
            if ops is None or ops.package_metadata is None:
                return UiActionOutput(accepted=False, status="context_unavailable")

            package_id = ops.package_metadata.package_id
            state = self._state(request.target.connection_id or "default")

            if slot_id == SLOT_MENU:
                delivered = 0
                for index, (page_id, label_zh, label_en, icon) in enumerate(PAGES):
                    instance_key = f"{MENU_INSTANCE_PREFIX}{page_id}"
                    target = replace(request.target, package_id=package_id, instance_key=instance_key)
                    state.menu_targets[instance_key] = target
                    root = RenderNode("MenuItem", {
                        "title": {"zh": label_zh, "en": label_en},
                        "icon": icon,
                        "order": MENU_ORDER_START + index * MENU_ORDER_STEP,
                    })
                    if await self._render(ops, target, root):
                        delivered += 1
                if delivered == 0:
                    return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
                return receipt

            if slot_id == SLOT_MENU_MAIN:
                instance_key = request.target.instance_key.strip() or f"{MENU_INSTANCE_PREFIX}{DEFAULT_PAGE}"
                page_id = page_from_instance_key(instance_key)
                target = replace(request.target, package_id=package_id, instance_key=instance_key)
                state.main_targets[instance_key] = target
                try:
                    root = await self.build_main_root(state, page_id)
                except ValueError as exc:
                    logger.warning("[dataswarm-iframe] engine URL unavailable: %s", exc)
                    root = RenderNode("Text", {
                        "value": "知识引擎服务地址配置无效，请检查 DATASWARM_ENGINE_URL / DATASWARM_ENGINE_PUBLIC_URL。",
                        "type": "danger",
                    })
                if not await self._render(ops, target, root):
                    return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
                return receipt

            target = replace(request.target, package_id=package_id, instance_key=FOOTER_INSTANCE_KEY)
            state.footer_target = target
            root = await self.build_footer_root(state)
            if not await self._render(ops, target, root):
                return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
            return receipt

        return on_ready

    async def build_main_root(self, state: PluginState, page_id: str) -> RenderNode:
        """Build the host-managed Iframe node for one business page."""
        options = await fetch_workspace_options()
        if state.current_workspace not in {option["value"] for option in options}:
            state.current_workspace = options[0]["value"]
        query = urllib.parse.urlencode({
            "page": page_id,
            "workspace_id": state.current_workspace,
            "embed": "1",
        })
        src = f"{_engine_public_base()}/embed?{query}"
        zh, en = PAGE_LABELS.get(page_id, (page_id, page_id))
        return RenderNode("Iframe", {"src": src, "title": {"zh": zh, "en": en}, "minWidth": 320})

    async def build_footer_root(self, state: PluginState) -> RenderNode:
        options = await fetch_workspace_options()
        if state.current_workspace not in {option["value"] for option in options}:
            state.current_workspace = options[0]["value"]
        # The DataSwarm host loads the full catalogue in its own switcher. An oversized
        # Select would fail V2 validation and prevent the footer instance from mounting.
        if len(options) > MAX_LIST_ITEMS:
            return RenderNode("Text", {"value": {"zh": "切换空间", "en": "Switch workspace"}})
        return RenderNode(
            "Box", {"direction": "column", "gap": "sm"},
            children=(
                RenderNode(
                    "Text",
                    {"value": f"当前空间：{state.current_workspace}", "size": "small", "type": "secondary"},
                ),
                RenderNode(
                    "Select",
                    {
                        "ariaLabel": "工作空间切换",
                        "options": options,
                        "value": state.current_workspace,
                    },
                    events={"ui.change": {"id": FOOTER_SELECT_CHANGE_ID}},
                ),
            ),
        )

    async def on_footer_change(self, event: Event, ops: EventHandlerOps | None,
                               next_handler: EventNext) -> UiActionOutput:
        request = event.event_input
        if not isinstance(request, UiActionInput):
            raise TypeError("ui.change requires UiActionInput")

        receipt = await next_handler(event)
        if not isinstance(receipt, UiActionOutput):
            raise TypeError("ui.change must return UiActionOutput")
        if not receipt.accepted:
            return receipt
        if ops is None or ops.package_metadata is None:
            return UiActionOutput(accepted=False, status="context_unavailable")

        data = request.payload.get("data")
        workspace_id = data.get("value") if isinstance(data, dict) else None
        if not isinstance(workspace_id, str) or not workspace_id:
            return UiActionOutput(accepted=False, status="invalid_action")

        package_id = ops.package_metadata.package_id
        state = self._state(request.target.connection_id or "default")
        target = replace(request.target, package_id=package_id, instance_key=FOOTER_INSTANCE_KEY)
        state.footer_target = target
        state.current_workspace = workspace_id

        # Keep-mounted pages do not remount on workspace change: re-render every mounted iframe.
        for instance_key, main_target in list(state.main_targets.items()):
            page_id = page_from_instance_key(instance_key)
            try:
                root = await self.build_main_root(state, page_id)
            except ValueError as exc:
                logger.warning("[dataswarm-iframe] engine URL unavailable: %s", exc)
                root = RenderNode("Text", {
                    "value": "知识引擎服务地址配置无效，请检查 DATASWARM_ENGINE_URL / DATASWARM_ENGINE_PUBLIC_URL。",
                    "type": "danger",
                })
            await self._render(ops, main_target, root)
        await self._render(ops, target, await self.build_footer_root(state))
        return receipt


def create_extension() -> DataSwarmIframePages:
    """Create the backend extension loaded by the package registry."""
    return DataSwarmIframePages()
