# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace create/select push ``workspace.changed`` to the host chat session."""

from __future__ import annotations

import json

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.service import gateway_notify
from dataswarm.knowledge.service.v1.domains import workspaces as workspace_api
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, memory_store


@pytest.fixture
def notices(monkeypatch):
    sent: list[tuple[tuple, dict]] = []

    class InlineThread:
        def __init__(self, *, target, args, kwargs, **_ignored) -> None:
            self.call = (target, args, kwargs)

        def start(self) -> None:
            target, args, kwargs = self.call
            target(*args, **kwargs)

    monkeypatch.setattr(workspace_api, "Thread", InlineThread)
    monkeypatch.setattr(gateway_notify, "notify_workspace_change", lambda *a, **k: sent.append((a, k)) or 1)
    return sent


@pytest.fixture
def workspaces(monkeypatch):
    """只登记了一个工作空间 bank；别的工作空间一律「不存在」。"""
    known = {"bank": workspace_context.WorkspaceContext("bank", "银行", "", "sqlite:///unused.db")}

    def resolve(workspace_id=None):
        if workspace_id not in known:
            raise workspace_context.WorkspaceNotFound(f"unknown workspace_id {workspace_id!r} (available: bank)")
        return known[workspace_id]

    monkeypatch.setattr(workspace_context, "resolve", resolve)
    return known


def _post(path: str, body: object, key: str = "notice-1") -> tuple[int, dict]:
    """带幂等键发一个写请求（通知在线程里当场发出）。"""
    with memory_store():
        return call("POST", path, body, {"Idempotency-Key": key})


def test_select_pushes_the_change_to_the_named_session(workspaces, notices):
    status, payload = _post("/v1/workspaces/bank:select", {"session_id": "sess-1"})
    assert status == 200 and data_of(payload) == {"workspace_id": "bank", "notify_forwarded": True}
    assert notices == [(("sess-1", "bank"), {"action": "select", "name": "银行"})]


def test_select_without_session_only_confirms_the_workspace(workspaces, notices):
    status, payload = _post("/v1/workspaces/bank:select", {})
    assert status == 200 and data_of(payload) == {"workspace_id": "bank", "notify_forwarded": False}
    assert notices == []


def test_select_rejects_an_unknown_workspace_and_sends_nothing(workspaces, notices):
    status, payload = _post("/v1/workspaces/nope:select", {"session_id": "s"})
    assert (status, payload["error"]["code"]) == (404, "WORKSPACE_NOT_FOUND")
    assert notices == []


def test_create_pushes_the_new_workspace_when_a_session_is_named(monkeypatch, notices):
    created = {"workspace": {"workspace_id": "ws-new", "name": "新空间"}}
    monkeypatch.setattr(workspace_api.service, "create_workspace", lambda body: json.loads(json.dumps(created)))
    status, payload = _post("/v1/workspaces", {"name": "新空间", "session_id": "sess-1"})
    assert status == 201 and data_of(payload) == {**created, "notify_forwarded": True}
    assert notices == [(("sess-1", "ws-new"), {"action": "create", "name": "新空间"})]


def test_create_response_is_unchanged_without_a_session(monkeypatch, notices):
    created = {"workspace": {"workspace_id": "ws-new", "name": "新空间"}}
    monkeypatch.setattr(workspace_api.service, "create_workspace", lambda body: dict(created))
    status, payload = _post("/v1/workspaces", {"name": "新空间"})
    assert status == 201 and data_of(payload) == {**created, "notify_forwarded": False}
    assert notices == []
