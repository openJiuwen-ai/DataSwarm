# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Drive the sidebar workspace switcher against the engine's real ``/v1`` workspace API."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

from dataswarm.extension.iframe_pages import workspaces as switcher
from dataswarm.knowledge.engine.access import db_connector
from dataswarm.knowledge.engine.common import workspace_store
from dataswarm.knowledge.service.v1 import registry
from dataswarm.knowledge.service.v1.idempotency import MemoryIdempotencyStore
from dataswarm.knowledge.service.v1.request import V1Request
from dataswarm.knowledge.service.v1.router import dispatch, set_store


@pytest.fixture
def api(monkeypatch, tmp_path):
    """Serve the client's HTTP calls with the engine's ``/v1`` router on temporary storage."""
    registry.load()
    monkeypatch.setattr(db_connector, "_datasource_config_path", lambda: tmp_path / "datasource.yaml")
    monkeypatch.setattr(workspace_store, "_config_dir", lambda: tmp_path)
    set_store(MemoryIdempotencyStore())

    def urlopen(request, timeout):
        parsed = urlparse(request.full_url)
        response = dispatch(V1Request(
            method=request.get_method(),
            path=parsed.path,
            query=dict(parse_qs(parsed.query, keep_blank_values=True)),
            headers={str(name).lower(): str(value) for name, value in request.header_items()},
            raw_body=request.data or b"",
        ))
        body = json.dumps(response.body, ensure_ascii=False).encode("utf-8")
        if response.status >= 400:
            raise HTTPError(request.full_url, response.status, "error", {}, io.BytesIO(body))
        return io.BytesIO(body)

    monkeypatch.setattr(switcher.urllib.request, "urlopen", urlopen)
    return switcher.WorkspaceApi(lambda: "http://engine")


@pytest.fixture
def app(api):
    return switcher.WorkspaceSwitcher(api)


def _nodes(node):
    yield node
    groups = [value for value in node.props.values() if isinstance(value, list)]
    for child in [*node.children, *(item for group in groups for item in group if hasattr(item, "component"))]:
        yield from _nodes(child)


def _draw(state):
    """Build the footer, check it against the host rules and index its actions."""
    from jiuwenswarm.extensions_v2.webui.models import RenderMode, RenderTarget
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    root = switcher.footer_root(state)
    target = RenderTarget(session_id="", slot_id="application.sidebar.footer", package_id="p", instance_key="main",
                          scope="application", connection_id="c")
    result = validate_request(SimpleNamespace(root=root, target=target, mode=RenderMode.REPLACE,
                                              visible_when=None, open_when=None))
    assert result.ok, result
    return [(name, event["id"], event["args"], node)
            for node in _nodes(root) for name, event in (node.events or {}).items()]


async def _act(app, state, action, data=None, **args):
    """Send an action the drawn footer really offers."""
    offered = [(name, sent) for name, key, sent, _ in _draw(state)
               if key == action and args.items() <= sent.items()]
    assert offered, f"{action} {args} is not offered"
    assert (offered[0][0], action) in switcher.ACTIONS
    assert await app.handle(state, action, offered[0][1], data or {})
    return _draw(state)


async def _open(app):
    state = switcher.FooterState()
    await app.reload(state)
    await _act(app, state, switcher.MENU, {"open": True})
    return state


async def _create(app, state, name, description=""):
    await _act(app, state, switcher.CREATE)
    await _act(app, state, switcher.SUBMIT, {"name": name, "description": description})


@pytest.mark.asyncio
async def test_create_edit_and_delete_keep_the_selection_valid(app):
    state = await _open(app)
    assert (state.current, state.chosen) == ("default-ws", False)

    await _create(app, state, " 销售 ", "华东")
    sales = state.find(state.current)
    assert (sales.name, sales.description, state.chosen, state.dialog) == ("销售", "华东", True, None)

    await _act(app, state, switcher.MENU, {"open": True})
    offered = await _act(app, state, switcher.ROW, workspace_id=sales.workspace_id, kind="edit")
    assert [node.props["form"] for *_, node in offered if node.props.get("htmlType") == "submit"] == ["workspace"]
    await _act(app, state, switcher.SUBMIT, {"name": "销售二部", "description": ""})
    assert (state.find(sales.workspace_id).name, state.find(sales.workspace_id).description) == ("销售二部", "")
    assert state.current == sales.workspace_id

    await _act(app, state, switcher.MENU, {"open": True})
    await _act(app, state, switcher.ROW, workspace_id=sales.workspace_id, kind="delete")
    await _act(app, state, switcher.SUBMIT)
    assert state.find(sales.workspace_id) is None
    assert state.current == "default-ws"


@pytest.mark.asyncio
async def test_rejected_change_keeps_the_dialog_and_shows_why(app):
    state = await _open(app)
    await _act(app, state, switcher.ROW, workspace_id="default-ws", kind="delete")
    await _act(app, state, switcher.SUBMIT)
    assert state.dialog.kind == "delete"
    assert state.dialog.error["zh"] == "至少需要保留一个工作空间。"
    await _act(app, state, switcher.CANCEL)
    assert state.dialog is None

    await _act(app, state, switcher.MENU, {"open": True})
    await _create(app, state, "名称", "备" * 501)
    assert (state.dialog.kind, state.dialog.name) == ("create", "名称")
    assert "500" in state.dialog.error["zh"]
    await _act(app, state, switcher.SUBMIT, {"name": "  "})
    assert state.dialog.error["zh"] == "请填写工作空间名称"


@pytest.mark.asyncio
async def test_only_workspaces_the_engine_can_change_offer_edit_and_delete(app, monkeypatch):
    async def rows():
        return tuple(switcher.Workspace.parse(item) for item in (
            {"workspace_id": "default", "name": "Default", "origin": "ui"},
            {"workspace_id": "yaml", "name": "Declared", "origin": "yaml"},
            {"workspace_id": "mine", "name": "Mine", "origin": "ui", "metadata": {"database": "m.db"},
             "sources": [{"source_id": "s1", "name": "Orders"}, {"source_id": "s2"}]},
        ))

    monkeypatch.setattr(app._api, "list", rows)
    state = await _open(app)
    assert state.current == "default"
    assert {args["workspace_id"] for _, action, args, _ in _draw(state) if action == switcher.ROW} == {"mine"}
    assert state.find("mine").summary == {"zh": "Orders, s2 / m.db", "en": "Orders, s2 / m.db"}
    assert not await app.handle(state, switcher.ROW, {"workspace_id": "yaml", "kind": "delete"}, {})


@pytest.mark.asyncio
async def test_every_workspace_can_be_restored_and_paged(app, monkeypatch):
    items = tuple(switcher.Workspace(f"ws-{index}", f"Workspace {index}") for index in range(230))

    async def rows():
        return items

    monkeypatch.setattr(app._api, "list", rows)
    state = switcher.FooterState()
    await app.reload(state)
    offered = {args["workspace_id"] for _, action, args, _ in _draw(state) if action == switcher.SELECT}
    assert offered == {item.workspace_id for item in items}
    await _act(app, state, switcher.SELECT, workspace_id="ws-120")
    assert (state.current, state.chosen) == ("ws-120", True)

    offered = await _act(app, state, switcher.MENU, {"open": True})
    assert {args["workspace_id"] for _, action, args, _ in offered if action == switcher.SELECT} == {
        f"ws-{index}" for index in range(100, 150)}
    await _act(app, state, switcher.PAGE, page=3)
    assert state.page == 3
    assert not await app.handle(state, switcher.PAGE, {"page": 5}, {})


@pytest.mark.asyncio
async def test_unavailable_engine_keeps_the_selection_and_offers_retry(app, monkeypatch):
    state = await _open(app)
    await _create(app, state, "销售")
    selected, known = state.current, state.workspaces

    def refuse(_request, timeout):
        raise OSError("connection refused")

    with monkeypatch.context() as patch:
        patch.setattr(switcher.urllib.request, "urlopen", refuse)
        offered = await _act(app, state, switcher.MENU, {"open": True})
        assert (state.current, state.workspaces, state.load_failed) == (selected, known, True)
        assert switcher.RELOAD in {action for _, action, _, _ in offered}
        await _act(app, state, switcher.CREATE)
        await _act(app, state, switcher.SUBMIT, {"name": "财务"})
        assert state.dialog.error["zh"] == "无法连接知识引擎服务，请稍后重试。"
    await _act(app, state, switcher.SUBMIT, {"name": "财务"})
    assert (state.find(state.current).name, state.load_failed) == ("财务", False)


@pytest.mark.asyncio
async def test_session_release_reads_the_binding_then_the_release(monkeypatch):
    calls = []

    async def answer(method, path, *args, **kwargs):
        calls.append((method, path))
        return {"release_id": "rel_1"} if path.endswith("/sessions/task-1") else {"status": "invalid"}

    api = switcher.WorkspaceApi(lambda: "http://engine")
    monkeypatch.setattr(api, "_call", answer)
    assert await api.session_release("ws 1", "task-1") == {"release_id": "rel_1", "status": "invalid"}
    assert calls == [("GET", "/ws%201/sessions/task-1"), ("GET", "/ws%201/releases/rel_1")]

    calls.clear()

    async def unbound(method, path, *args, **kwargs):
        calls.append((method, path))
        return {"release_id": None}

    monkeypatch.setattr(api, "_call", unbound)
    # 任务没有绑定版本时不再查版本
    assert await api.session_release("ws-1", "task-1") == {"release_id": None, "status": None}
    assert calls == [("GET", "/ws-1/sessions/task-1")]


@pytest.mark.asyncio
async def test_session_release_reports_a_task_without_product_session(api):
    await api.list()  # 首次读取会建立默认工作空间；之后请求才能进入该空间
    with pytest.raises(switcher.EngineRejected) as missing:
        await api.session_release("default-ws", "task-none")
    assert missing.value.code == "SESSION_NOT_FOUND"
