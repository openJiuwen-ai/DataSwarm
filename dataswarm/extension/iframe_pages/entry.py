# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contribute the DataSwarm business pages, the workspace switcher and the task Release tag.

The plugin contributes navigation, the host-managed ``Iframe`` URL, the switcher built from host
components, and a read-only tag in the task header naming the Release the task pinned. The business
SPA and APIs are served same-origin by the knowledge engine runtime; the plugin neither bundles
frontend files nor starts a sidecar service.
"""
from __future__ import annotations

import asyncio
import logging
import os
import urllib.parse
from dataclasses import dataclass, field, replace
from typing import Any

from openjiuwen.core.events import Event, EventHandler, EventHandlerOps, EventNext, HandlerLevel
from openjiuwen.core.extension import ExtensionRegistrar
from openjiuwen.core.extension.data import StateRef

from jiuwenswarm.extensions_v2.webui.constants import CODE_DELIVERY_FAILED, WebUIEvent
from jiuwenswarm.extensions_v2.webui.models import (
    RenderNode,
    RenderStatus,
    UiActionInput,
    UiActionOutput,
    UiRenderInput,
)
from jiuwenswarm.runtime.app_role import is_npc_session
from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

from .workspaces import (
    ACTIONS,
    EngineRejected,
    FooterState,
    WorkspaceApi,
    WorkspaceError,
    WorkspaceSwitcher,
    _text,
    footer_root,
)

logger = logging.getLogger(__name__)

PACKAGE_ID = "dataswarm.iframe.pages"
DEFAULT_ENGINE_PORT = "30003"

SLOT_MENU = "application.menu"
SLOT_MENU_MAIN = "application.menu.main"
SLOT_FOOTER = "application.sidebar.footer"
#: 任务对话区标题栏里标题右侧的位置：只读显示该任务绑定的 Release
SLOT_HEADER = "conversation.header.title.after"

#: 任务的第一轮对话开始时才建立版本绑定，标题栏可能略早于绑定出现：
#: 引擎里还没有这个任务的产品会话时，按这个间隔重查几次
_BADGE_RETRIES = 2
_BADGE_RETRY_DELAY = 0.25

MENU_INSTANCE_PREFIX = "ds.page."
FOOTER_INSTANCE_KEY = "ds.iframe.footer"
WORKSPACE_STATE_KEY = "selected_workspace"

PAGES: tuple[tuple[str, str, str, str], ...] = (
    ("data-management", "数据资产", "Data Assets", "database"),
    ("data-source", "数据接入", "Data Source", "server"),
    ("metrics-v2", "指标语义", "Metrics Semantics", "chart-column"),
    ("glossary", "业务术语", "Business Terms", "file-text"),
    ("business-knowledge", "业务知识", "Business Knowledge", "folder-open"),
    ("semantic-browser", "本体工作台", "Ontology Workbench", "share-2"),
    ("releases", "语义版本", "Semantic Releases", "git-branch"),
)
# Built-in entries sit at multiples of 100; these values place the pages between "Tasks" (100) and "Agents" (200).
MENU_ORDER_START = 110
MENU_ORDER_STEP = 10
# 侧栏常驻对话、业务页、技能和设置，其余原生入口由宿主“更多”菜单收纳。
CHAT_ORDER = MENU_ORDER_START - MENU_ORDER_STEP
SKILLS_ORDER = MENU_ORDER_START + len(PAGES) * MENU_ORDER_STEP
SETTINGS_ORDER = SKILLS_ORDER + MENU_ORDER_STEP
MENU_POLICY: dict[str, Any] = {
    "enableOverflow": True,
    "maxVisible": min(20, len(PAGES) + 3),
    "orderOverrides": [
        {"builtin": "chat", "order": CHAT_ORDER},
        {"builtin": "skills", "order": SKILLS_ORDER},
        {"builtin": "settings", "order": SETTINGS_ORDER},
    ],
    "priority": 10,
}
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


def _short_release(release_id: str, keep: int = 14) -> str:
    """Release 短号，与语义版本页同一口径：超过 ``keep`` 个字符时截断并加省略号。"""
    return release_id if len(release_id) <= keep else f"{release_id[:keep]}…"


def session_badge_root(pinned: dict[str, Any]) -> RenderNode:
    """Build the read-only text naming the Release a task pinned.

    Args:
        pinned: ``{"release_id", "status"}`` as read from the engine.

    Returns:
        The text naming the pinned Release, ``实时语义`` when the task pinned nothing (unbound
        sessions consume the Working Copy live, F_44), or a red ``版本已失效`` when the pinned
        Release can no longer be consumed.
    """
    release_id = str(pinned.get("release_id") or "")
    if not release_id:
        return RenderNode("Text", {"value": _text("实时语义", "Live semantics"), "size": "small", "type": "secondary"})
    if str(pinned.get("status") or "") == "invalid":
        return RenderNode("Text", {"value": _text("版本已失效", "Release invalid"), "size": "small", "type": "danger"})
    short = _short_release(release_id)
    return RenderNode(
        "Text", {"value": _text(f"版本 {short}", f"Release {short}"), "size": "small", "type": "secondary"})


@dataclass
class PluginState:
    """Workspace selection and rendered slot targets of one browser connection."""

    footer: FooterState = field(default_factory=FooterState)
    menu_targets: dict[str, Any] = field(default_factory=dict)
    main_targets: dict[str, Any] = field(default_factory=dict)
    footer_target: Any | None = None
    state_restored: bool = False


class DataSwarmIframePages:
    """Render menu entries, the selected business page Iframe and the workspace switcher."""

    def __init__(self) -> None:
        self._states: dict[str, PluginState] = {}
        api = WorkspaceApi(_engine_internal_base)
        self._api = api
        self._workspaces = WorkspaceSwitcher(api)

    def _state(self, connection_key: str) -> PluginState:
        return self._states.setdefault(connection_key, PluginState())

    def register(self, registrar: ExtensionRegistrar) -> None:
        for slot_id in (SLOT_MENU, SLOT_MENU_MAIN, SLOT_FOOTER, SLOT_HEADER):
            registrar.register_event_handler(
                WebUIEvent.READY.value,
                self._make_ready(slot_id),
                {"target.slot_id": slot_id},
                HandlerLevel.USER,
            )
        for event_type, action_id in ACTIONS:
            registrar.register_event_handler(
                event_type,
                self.on_workspace_action,
                {"target.slot_id": SLOT_FOOTER, "payload.action_id": action_id},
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

    @staticmethod
    def _workspace_state_ref(package_id: str) -> StateRef:
        return StateRef(package=package_id, key=WORKSPACE_STATE_KEY, scope="application")

    async def _restore_workspace(self, state: PluginState, ops: EventHandlerOps, package_id: str) -> None:
        """Restore the last selected workspace from durable plugin state once per connection."""
        if state.state_restored:
            return
        state.state_restored = True
        try:
            state_ops = ops.state
        except Exception:  # noqa: BLE001 - state namespace is optional in lightweight hosts
            return
        try:
            snapshot = await state_ops.get(self._workspace_state_ref(package_id))
        except Exception:
            logger.warning("[dataswarm-iframe] workspace state unreadable", exc_info=True)
            return
        value = getattr(snapshot, "value", None)
        if not getattr(snapshot, "exists", False) or not isinstance(value, dict):
            return
        workspace_id = str(value.get("workspace_id") or "").strip()
        if workspace_id:
            state.footer.current = workspace_id
            state.footer.chosen = True

    async def _persist_workspace(self, ops: EventHandlerOps, package_id: str, workspace_id: str) -> None:
        if not workspace_id:
            return
        try:
            state_ops = ops.state
        except Exception:  # noqa: BLE001 - state namespace is optional in lightweight hosts
            return
        try:
            await state_ops.set(self._workspace_state_ref(package_id), {"workspace_id": workspace_id})
        except Exception:
            logger.warning("[dataswarm-iframe] workspace state not saved", exc_info=True)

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
                        "menuPolicy": MENU_POLICY,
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
                async with state.footer.lock:
                    await self._restore_workspace(state, ops, package_id)
                    if not state.footer.workspaces:
                        await self._workspaces.reload(state.footer)
                root = self.build_main_root(state, page_id)
                if not await self._render(ops, target, root):
                    return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
                return receipt

            if slot_id == SLOT_HEADER:
                # 只读的版本标签：没有可显示的内容时保持该位置为空
                root = await self._session_badge(request.target.session_id)
                if root is None:
                    return receipt
                target = replace(request.target, package_id=package_id)
                if not await self._render(ops, target, root):
                    return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
                return receipt

            target = replace(request.target, package_id=package_id, instance_key=FOOTER_INSTANCE_KEY)
            state.footer_target = target
            async with state.footer.lock:
                await self._restore_workspace(state, ops, package_id)
                await self._workspaces.reload(state.footer)
                delivered = await self._render(ops, target, footer_root(state.footer))
            if not delivered:
                return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
            return receipt

        return on_ready

    async def _session_badge(self, session_id: str) -> RenderNode | None:
        """Read the Release a working task pinned, as the tag to show; ``None`` when it has none.

        Tasks outside every workspace and sessions that never pin a Release (group chats, agent
        personas) show no tag. The engine is asked a few times when the task has no product session
        yet, because the binding is created when its first turn starts; a fork shows the Release its
        source pinned in that case—the Release the fork will bind on its first turn, the same rule
        the engine applies.
        """
        metadata = get_session_metadata(session_id) or {}
        workspace_id = str(metadata.get("workspace_id") or "")
        forked_from = str(metadata.get("forked_from") or "").strip()
        if (not workspace_id or is_npc_session(metadata)
                or metadata.get("work_mode", "work") not in {"work", "code"}):
            return None
        for attempt in range(_BADGE_RETRIES + 1):
            try:
                return session_badge_root(await self._api.session_release(workspace_id, session_id))
            except EngineRejected as exc:
                if exc.code != "SESSION_NOT_FOUND":
                    logger.warning("[dataswarm-iframe] session release lookup rejected: %s", exc)
                    return None
                if forked_from:
                    # fork 出的任务在第一轮对话开始前还没有绑定行：显示它届时将继承的来源绑定
                    return await self._inherited_badge(workspace_id, forked_from)
            except WorkspaceError:
                return None
            # 引擎里还没有这个任务的产品会话：绑定在第一轮对话开始时才建立，稍后重查
            if attempt < _BADGE_RETRIES:
                await asyncio.sleep(_BADGE_RETRY_DELAY)
        return None

    async def _inherited_badge(self, workspace_id: str, forked_from: str) -> RenderNode | None:
        """Show the Release the fork's source pinned: what the fork binds on its first turn."""
        try:
            return session_badge_root(await self._api.session_release(workspace_id, forked_from))
        except (EngineRejected, WorkspaceError) as exc:
            logger.warning("[dataswarm-iframe] fork source release lookup failed: %s", exc)
            return None

    @staticmethod
    def build_main_root(state: PluginState, page_id: str) -> RenderNode:
        """Build the host-managed Iframe node for one business page in the selected workspace."""
        try:
            base = _engine_public_base()
        except ValueError as exc:
            logger.warning("[dataswarm-iframe] engine URL unavailable: %s", exc)
            return RenderNode("Text", {
                "value": "知识引擎服务地址配置无效，请检查 DATASWARM_ENGINE_URL / DATASWARM_ENGINE_PUBLIC_URL。",
                "type": "danger",
            })
        query = urllib.parse.urlencode({
            "page": page_id,
            "workspace_id": state.footer.current,
            "embed": "1",
        })
        zh, en = PAGE_LABELS.get(page_id, (page_id, page_id))
        return RenderNode("Iframe", {
            "src": {language: f"{base}/embed?{query}&lang={language}" for language in ("zh", "en")},
            "title": {"zh": zh, "en": en},
            "minWidth": 320,
        })

    async def on_workspace_action(self, event: Event, ops: EventHandlerOps | None,
                                  next_handler: EventNext) -> UiActionOutput:
        """Apply a switcher action, then redraw it and, after a switch, every mounted page."""
        request = event.event_input
        if not isinstance(request, UiActionInput):
            raise TypeError("workspace actions require UiActionInput")

        receipt = await next_handler(event)
        if not isinstance(receipt, UiActionOutput):
            raise TypeError("workspace actions must return UiActionOutput")
        if not receipt.accepted:
            return receipt
        if ops is None or ops.package_metadata is None:
            return UiActionOutput(accepted=False, status="context_unavailable")

        payload = request.payload
        args, data = payload.get("args"), payload.get("data")
        state = self._state(request.target.connection_id or "default")
        footer = state.footer
        async with footer.lock:
            previous = footer.current
            if not await self._workspaces.handle(
                    footer, str(payload.get("action_id") or ""),
                    args if isinstance(args, dict) else {}, data if isinstance(data, dict) else {}):
                return UiActionOutput(accepted=False, status="invalid_action")
            state.footer_target = replace(request.target, package_id=ops.package_metadata.package_id,
                                          instance_key=FOOTER_INSTANCE_KEY)
            if footer.chosen and footer.current != previous:
                await self._persist_workspace(ops, ops.package_metadata.package_id, footer.current)
            await self._render(ops, state.footer_target, footer_root(footer))
            if footer.current != previous:
                # Keep-mounted pages do not remount on workspace change: re-render every mounted iframe.
                for instance_key, main_target in list(state.main_targets.items()):
                    root = self.build_main_root(state, page_from_instance_key(instance_key))
                    await self._render(ops, main_target, root)
        return receipt


def create_extension() -> DataSwarmIframePages:
    """Create the backend extension loaded by the package registry."""
    return DataSwarmIframePages()
