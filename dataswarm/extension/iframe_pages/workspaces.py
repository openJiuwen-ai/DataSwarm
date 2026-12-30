# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace switcher shown at the bottom of the sidebar.

The list and every change go through the knowledge engine's workspace API. The footer slot
redraws its whole tree on each frame, so the open menu, the current page and the dialog live
in ``FooterState`` instead of in the browser.

The menu's ``ui.change`` action carries ``workspace_id`` and ``chosen``. The host reads them to
keep new conversations and the conversation list in the same workspace, and sends the select
action of the browser's remembered workspace while ``chosen`` is still false.
"""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from jiuwenswarm.extensions_v2.webui.models import RenderNode

logger = logging.getLogger(__name__)

API_PATH = "/v1/workspaces"
DEFAULT_WORKSPACE = "default-ws"
# Selected in this order when the current workspace is missing.
PREFERRED_WORKSPACES = ("default", DEFAULT_WORKSPACE)
READ_TIMEOUT = 5.0
WRITE_TIMEOUT = 60.0
# One row takes up to seven nodes; a page stays inside the 512-node frame limit.
PAGE_SIZE = 50
# Rows sent for the host's lookup, one node each, in groups within the 100-child limit.
LOOKUP_SIZE, LOOKUP_GROUP = 400, 100
NAME_LIMIT = 120
DESCRIPTION_LIMIT = 500

MENU = "ds.workspace.menu"
SELECT = "ds.workspace.select"
PAGE = "ds.workspace.page"
RELOAD = "ds.workspace.reload"
CREATE = "ds.workspace.create"
ROW = "ds.workspace.row"
SUBMIT = "ds.workspace.submit"
CANCEL = "ds.workspace.cancel"
ACTIONS: tuple[tuple[str, str], ...] = (
    ("ui.change", MENU), ("ui.click", SELECT), ("ui.click", PAGE), ("ui.click", RELOAD),
    ("ui.click", CREATE), ("ui.click", ROW), ("ui.click", SUBMIT), ("ui.click", CANCEL), ("ui.cancel", CANCEL),
)

Text = dict[str, str]


def _text(zh: str, en: str) -> Text:
    return {"zh": zh, "en": en}


DELETE_ERRORS = {
    "WORKSPACE_NOT_FOUND": _text("工作空间不存在或已被删除。", "Workspace not found or already deleted."),
    "YAML_WORKSPACE_READ_ONLY": _text("YAML 声明的工作空间不支持删除，请在 datasource.yaml 中维护。",
                                      "YAML-declared workspaces cannot be deleted here; "
                                      "maintain them in datasource.yaml."),
    "DEFAULT_WORKSPACE_PROTECTED": _text("默认工作空间不允许删除。", "The default workspace cannot be deleted."),
    "LAST_WORKSPACE": _text("至少需要保留一个工作空间。", "At least one workspace must remain."),
}


class WorkspaceError(Exception):
    """A rejected workspace change with the text to show in the dialog."""

    def __init__(self, text: Text) -> None:
        super().__init__(text["en"])
        self.text = text


@dataclass(frozen=True)
class Workspace:
    """One row of the switcher."""

    workspace_id: str
    name: str
    description: str = ""
    sources: str = ""
    metadata: str = ""
    editable: bool = True

    @classmethod
    def parse(cls, item: Any) -> Workspace | None:
        workspace_id = str(item.get("workspace_id") or "").strip() if isinstance(item, Mapping) else ""
        if not workspace_id:
            return None
        metadata = item.get("metadata") or {}
        return cls(
            workspace_id=workspace_id,
            name=str(item.get("name") or workspace_id),
            description=str(item.get("description") or ""),
            sources=", ".join(str(source.get("name") or source.get("source_id") or "")
                              for source in item.get("sources") or ())[:200],
            metadata=str(metadata.get("database") or metadata.get("type") or "?"),
            editable=item.get("origin") != "yaml" and workspace_id != "default",
        )

    @property
    def summary(self) -> Text:
        return _text(f"{self.sources or '未绑定'} / {self.metadata}", f"{self.sources or 'Unbound'} / {self.metadata}")


class EngineRejected(Exception):
    """The engine refused a workspace change with a stable ``/v1`` error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message


def _rejected(exc: EngineRejected) -> Text:
    """The dialog text of a refused create or update: the engine's message carries the field details."""
    detail = exc.message or exc.code
    return _text(f"操作失败：{detail}", f"The request failed: {detail}")


class WorkspaceApi:
    """Client of the engine's formal ``/v1`` workspace API."""

    def __init__(self, base_url: Callable[[], str]) -> None:
        self._base_url = base_url

    def _send(self, method: str, path: str, body: dict[str, str] | None = None, *,
              idempotency: bool = False) -> Any:
        """Send one ``/v1`` request and return the ``data`` of its success envelope.

        Raises:
            EngineRejected: The engine answered with the error envelope.
        """
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency:
            # 有副作用的 POST 必须带幂等键：超时重试用同一语义请求，由引擎重放或拒绝
            headers["Idempotency-Key"] = uuid.uuid4().hex
        request = urllib.request.Request(
            self._base_url() + API_PATH + path, method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"), headers=headers,
        )
        with urllib.request.urlopen(request, timeout=READ_TIMEOUT if body is None else WRITE_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload.get("data") if isinstance(payload, dict) else None

    async def _call(self, method: str, path: str, body: dict[str, str] | None = None, *,
                    idempotency: bool = False) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(self._send, method, path, body, idempotency=idempotency)
        except urllib.error.HTTPError as exc:
            try:
                error = json.loads(exc.read().decode("utf-8")).get("error") or {}
            except (ValueError, AttributeError):
                error = {}
            message = str(error.get("message") or "")
            details = error.get("details") if isinstance(error.get("details"), dict) else {}
            fields = "; ".join(f"{item.get('name')}: {item.get('message')}"
                               for item in (details.get("fields") or [])[:3] if isinstance(item, dict))
            if fields:
                message = f"{message} | {fields}"
            raise EngineRejected(str(error.get("code") or ""), message) from exc
        except (OSError, ValueError) as exc:
            logger.warning("[dataswarm-iframe] workspace change failed: %s", exc)
            raise WorkspaceError(_text("无法连接知识引擎服务，请稍后重试。",
                                       "The knowledge engine is unavailable. Try again later.")) from exc
        return data if isinstance(data, dict) else {}

    async def session_release(self, workspace_id: str, session_id: str) -> dict[str, Any]:
        """Read the Release a product session pinned, and that Release's status.

        Args:
            workspace_id: The workspace the session belongs to.
            session_id: The product session id (the host task id).

        Returns:
            ``{"release_id": str | None, "status": str | None}``: ``release_id`` is ``None`` when the
            session pinned nothing, and ``status`` is ``None`` unless something is pinned.

        Raises:
            EngineRejected: ``SESSION_NOT_FOUND`` when the session has no product session yet (it is
                not a working task, or its binding has not been created).
            WorkspaceError: The knowledge engine is unreachable.
        """
        scope = f"/{urllib.parse.quote(workspace_id, safe='')}"
        session = await self._call("GET", f"{scope}/sessions/{urllib.parse.quote(session_id, safe='')}")
        release_id = str(session.get("release_id") or "")
        if not release_id:
            return {"release_id": None, "status": None}
        release = await self._call("GET", f"{scope}/releases/{urllib.parse.quote(release_id, safe='')}")
        return {"release_id": release_id, "status": str(release.get("status") or "")}

    async def list(self) -> tuple[Workspace, ...]:
        data = await self._call("GET", "")
        items = data.get("items")
        if not isinstance(items, list):
            raise TypeError("invalid workspace list")
        return tuple(workspace for workspace in map(Workspace.parse, items) if workspace is not None)

    async def create(self, name: str, description: str) -> str:
        try:
            created = await self._call("POST", "", {"name": name, "description": description}, idempotency=True)
        except EngineRejected as exc:
            raise WorkspaceError(_rejected(exc)) from exc
        return str((created.get("workspace") or {}).get("workspace_id") or "")

    async def update(self, workspace_id: str, name: str, description: str) -> None:
        try:
            await self._call("PATCH", f"/{urllib.parse.quote(workspace_id, safe='')}",
                             {"name": name, "description": description})
        except EngineRejected as exc:
            raise WorkspaceError(_rejected(exc)) from exc

    async def delete(self, workspace_id: str) -> None:
        try:
            await self._call("DELETE", f"/{urllib.parse.quote(workspace_id, safe='')}")
        except EngineRejected as exc:
            raise WorkspaceError(DELETE_ERRORS.get(exc.code, _text(
                f"删除工作空间失败：{exc.message or exc.code}",
                f"Failed to delete workspace: {exc.message or exc.code}"))) from exc


@dataclass(frozen=True)
class Dialog:
    """The open dialog; ``name`` and ``description`` are what the form starts with."""

    kind: str
    workspace: Workspace | None = None
    name: str = ""
    description: str = ""
    error: Text | None = None


@dataclass
class FooterState:
    """Selection and open surfaces of one browser connection."""

    current: str = DEFAULT_WORKSPACE
    chosen: bool = False
    workspaces: tuple[Workspace, ...] = ()
    load_failed: bool = False
    menu_open: bool = False
    page: int = 0
    dialog: Dialog | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def find(self, workspace_id: str) -> Workspace | None:
        return next((item for item in self.workspaces if item.workspace_id == workspace_id), None)


class WorkspaceSwitcher:
    """Apply switcher actions to the state of one connection."""

    def __init__(self, api: WorkspaceApi) -> None:
        self._api = api

    async def reload(self, state: FooterState) -> None:
        """Refresh the list and leave a workspace that no longer exists; on failure the last list stays."""
        try:
            state.workspaces = await self._api.list()
        except Exception:
            logger.warning("[dataswarm-iframe] workspace list unavailable", exc_info=True)
            state.load_failed = True
            return
        state.load_failed = False
        if state.workspaces and state.find(state.current) is None:
            state.current = next((name for name in PREFERRED_WORKSPACES if state.find(name)),
                                 state.workspaces[0].workspace_id)
        state.page = min(state.page, max(0, len(state.workspaces) - 1) // PAGE_SIZE)

    @staticmethod
    def _select(state: FooterState, workspace_id: str) -> None:
        state.current = workspace_id
        state.chosen = True
        state.menu_open = False

    async def handle(self, state: FooterState, action: str, args: Mapping[str, Any], data: Mapping[str, Any]) -> bool:
        """Apply one action. Returns False when it does not fit the current state."""
        if action == MENU:
            state.menu_open = data.get("open") is True
            if state.menu_open:
                await self.reload(state)
                state.page = self._page_of(state)
        elif action == SELECT:
            workspace_id = str(args.get("workspace_id") or "")
            if state.find(workspace_id) is None:
                return False
            self._select(state, workspace_id)
        elif action == PAGE:
            page = args.get("page")
            if not isinstance(page, int) or not 0 <= page * PAGE_SIZE < len(state.workspaces):
                return False
            state.page = page
        elif action == RELOAD:
            await self.reload(state)
        elif action == CREATE:
            state.menu_open, state.dialog = False, Dialog("create")
        elif action == ROW:
            workspace = state.find(str(args.get("workspace_id") or ""))
            if workspace is None or not workspace.editable:
                return False
            state.menu_open = False
            state.dialog = Dialog(str(args.get("kind")), workspace, workspace.name, workspace.description)
        elif action == CANCEL:
            state.dialog = None
        elif action == SUBMIT and state.dialog is not None:
            await self._submit(state, state.dialog, data)
        else:
            return False
        return True

    @staticmethod
    def _page_of(state: FooterState) -> int:
        ids = [workspace.workspace_id for workspace in state.workspaces]
        return ids.index(state.current) // PAGE_SIZE if state.current in ids else 0

    async def _submit(self, state: FooterState, dialog: Dialog, data: Mapping[str, Any]) -> None:
        name = str(data.get("name") or "").strip()
        description = str(data.get("description") or "").strip()
        created = ""
        try:
            if dialog.workspace is not None and dialog.kind == "delete":
                await self._api.delete(dialog.workspace.workspace_id)
            elif not name:
                raise WorkspaceError(_text("请填写工作空间名称", "Enter a workspace name."))
            elif dialog.workspace is not None:
                await self._api.update(dialog.workspace.workspace_id, name, description)
            else:
                created = await self._api.create(name, description)
        except WorkspaceError as exc:
            state.dialog = Dialog(dialog.kind, dialog.workspace, name or dialog.name,
                                  description or dialog.description, exc.text)
            return
        state.dialog = None
        await self.reload(state)
        if created and state.find(created) is not None:
            self._select(state, created)


# Row texts start at the same edge as the menu items.
MENU_ITEM = {"justifyContent": "flex-start", "paddingInline": 4}


def _event(action: str, **args: Any) -> dict[str, Any]:
    return {"id": action, "args": args}


def _button(value: Text | None = None, action: str = "", args: Mapping[str, Any] | None = None,
            **props: Any) -> RenderNode:
    if value is not None:
        props["value"] = value
    return RenderNode("Button", props, events={"ui.click": _event(action, **(args or {}))} if action else None)


def _row(workspace: Workspace, current: bool) -> RenderNode:
    args = {"workspace_id": workspace.workspace_id}
    trailing: list[RenderNode] = []
    if current:
        trailing.append(RenderNode("Text", {"value": _text("当前", "Current"), "size": "small", "type": "secondary"}))
    if workspace.editable:
        trailing += [
            _button(None, ROW, {**args, "kind": kind}, type="text", size="small", icon=icon,
                    danger=kind == "delete", **{"aria-label": _text(f"{zh} {workspace.name}", f"{en} {workspace.name}")})
            for kind, icon, zh, en in (("edit", "pencil", "修改", "Edit"), ("delete", "trash-2", "删除", "Delete"))
        ]
    return RenderNode("Box", {"align": "center", "gap": "sm"}, children=(
        RenderNode("Box", {"direction": "column", "gap": "none", "flex": 1,
                           "style": {"minWidth": 0, "overflow": "hidden"}}, children=(
            _button(workspace.name, SELECT, args, type="link" if current else "text", size="small", block=True,
                    style=MENU_ITEM),
            RenderNode("Text", {"value": workspace.summary, "size": "small", "type": "secondary", "ellipsis": True,
                                "style": {"paddingInline": 4}}),
        )),
        *trailing,
    ))


def _lookup(state: FooterState) -> list[RenderNode]:
    """The select action of every workspace, for the host to find the browser's remembered one."""
    rows = [_button(workspace.name, SELECT, {"workspace_id": workspace.workspace_id})
            for workspace in state.workspaces[:LOOKUP_SIZE]]
    return [RenderNode("Box", children=tuple(rows[start:start + LOOKUP_GROUP]))
            for start in range(0, len(rows), LOOKUP_GROUP)]


def _menu(state: FooterState) -> list[RenderNode]:
    start = state.page * PAGE_SIZE
    rows = [_row(workspace, workspace.workspace_id == state.current)
            for workspace in state.workspaces[start:start + PAGE_SIZE]]
    content = [_button(_text("新建工作空间", "New workspace"), CREATE, type="text", icon="plus", block=True,
                       style=MENU_ITEM),
               RenderNode("Divider", {"size": "small"})]
    if state.load_failed:
        content.append(RenderNode("Box", {"align": "center", "gap": "sm"}, children=(
            RenderNode("Text", {"value": _text("工作空间列表加载失败", "Failed to load workspaces"), "type": "danger"}),
            _button(_text("重试", "Retry"), RELOAD, type="link", size="small"),
        )))
    content.append(RenderNode("Box", {
        "direction": "column", "gap": "sm", "style": {"maxHeight": 360, "overflowY": "auto"},
    }, children=tuple(rows)))
    pages = (len(state.workspaces) + PAGE_SIZE - 1) // PAGE_SIZE
    if pages > 1:
        content.append(RenderNode("Box", {"align": "center", "justify": "between"}, children=(
            _button(None, PAGE, {"page": state.page - 1}, type="text", size="small", icon="chevron-left",
                    disabled=state.page == 0, **{"aria-label": _text("上一页", "Previous page")}),
            RenderNode("Text", {"value": f"{state.page + 1} / {pages}", "size": "small", "type": "secondary"}),
            _button(None, PAGE, {"page": state.page + 1}, type="text", size="small", icon="chevron-right",
                    disabled=state.page + 1 >= pages, **{"aria-label": _text("下一页", "Next page")}),
        )))
    return [RenderNode("Box", {"direction": "column", "gap": "none", "width": 300}, children=tuple(content))]


def _dialog(dialog: Dialog) -> RenderNode:
    deleting = dialog.kind == "delete"
    if deleting:
        name = dialog.workspace.name if dialog.workspace is not None else ""
        title = _text(f"确认删除 {name}？", f"Delete {name}?")
        body = [RenderNode("Text", {"value": _text(
            "你的所有数据和设置信息将被同步删除，此操作不可恢复。请谨慎操作。",
            "All data and settings in this workspace will be deleted. This action cannot be undone. "
            "Proceed with caution.")})]
        confirm = _button(_text("删除", "Delete"), SUBMIT, type="primary", danger=True)
    else:
        creating = dialog.kind == "create"
        title = _text("创建工作空间", "Create workspace") if creating else _text("修改工作空间", "Edit workspace")
        hint = _text("在新的空间中集中管理你的数据、分析任务和工作流",
                     "Manage your data, analysis tasks, and workflows in one space") if creating else _text(
            "可修改工作空间名称与备注；数据源绑定与连接信息不在修改范围内。",
            "Update the workspace name and description. Data source bindings and connections cannot be changed here.")
        body = [
            RenderNode("Text", {"value": hint, "type": "secondary"}),
            RenderNode("Form", {
                "id": "workspace", "layout": "vertical",
                "initialValues": {"name": dialog.name, "description": dialog.description},
            }, children=(
                RenderNode("Form.Item", {
                    "name": "name", "label": _text("空间名", "Workspace name"),
                    "rules": [{"required": True, "whitespace": True,
                               "message": _text("请填写工作空间名称", "Enter a workspace name.")}],
                }, children=(RenderNode("Input", {"maxLength": NAME_LIMIT, "autoFocus": True}),)),
                RenderNode("Form.Item", {
                    "name": "description", "label": _text("备注（可选）", "Description (optional)"),
                }, children=(RenderNode("TextArea", {"rows": 3, "maxLength": DESCRIPTION_LIMIT}),)),
            )),
        ]
        confirm = _button(_text("确定", "Confirm"), SUBMIT, type="primary", form="workspace", htmlType="submit")
    if dialog.error is not None:
        body.append(RenderNode("Text", {"value": dialog.error, "type": "danger"}))
    return RenderNode("Modal", {
        "open": True, "title": title, "centered": True, "width": 480,
        "footer": [_button(_text("取消", "Cancel"), CANCEL), confirm],
    }, children=(RenderNode("Box", {"direction": "column", "gap": "md"}, children=tuple(body)),),
        events={"ui.cancel": _event(CANCEL)})


def footer_root(state: FooterState) -> RenderNode:
    """Build the rail entry with its menu and, when one is open, the dialog."""
    label = _text("切换空间", "Workspace")
    menu = RenderNode("Popover", {
        "trigger": "click", "placement": "rightBottom", "arrow": False, "open": state.menu_open,
        "content": _menu(state) if state.menu_open or state.chosen or not state.workspaces else _lookup(state),
    }, children=(
        RenderNode("Box", {"direction": "column", "align": "center", "gap": "none"}, children=(
            _button(None, type="text", size="small", icon="layout-grid", **{"aria-label": label}),
            RenderNode("Text", {"value": label, "styles": {"root": {"fontSize": 10, "fontWeight": 500}}}),
        )),
    ), events={"ui.change": _event(MENU, workspace_id=state.current, chosen=state.chosen)})
    return RenderNode("Box", {"direction": "column", "align": "center", "gap": "none"},
                      children=(menu,) if state.dialog is None else (menu, _dialog(state.dialog)))
