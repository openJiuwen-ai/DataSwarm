# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的工作空间接口。使用测试进程自己的临时数据目录，不替身业务层。"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.service.v1 import openapi, registry
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

pytestmark = pytest.mark.usefixtures("clean_workspaces")


@pytest.fixture(scope="module")
def loaded():
    return registry.load()


def test_list_returns_the_envelope_with_a_cursor(loaded):
    status, payload = call("GET", "/v1/workspaces")
    assert status == 200
    page = data_of(payload)
    assert set(page) == {"items", "next_page_token", "total"}
    assert page["next_page_token"] == "" and page["total"] == len(page["items"]) >= 1
    first = page["items"][0]
    assert {"workspace_id", "name", "origin", "sources", "metadata", "description"} <= set(first)


def test_current_workspace_resolves_the_single_workspace(loaded):
    status, payload = call("GET", "/v1/workspaces:current")
    assert status == 200
    current = data_of(payload)
    assert current["workspace_id"] == "default-ws"
    assert {"metadata", "sources", "source_count", "summary"} <= set(current)
    _status, payload = call("GET", "/v1/workspaces:current?include_sources=false")
    assert "sources" not in data_of(payload)


def test_named_workspace_context_is_the_same_view(loaded):
    """指定编号读取的是同一份内容：命令行带了 --workspace-id 时走这个地址。"""
    status, payload = call("GET", "/v1/workspaces/default-ws:context")
    assert status == 200
    assert data_of(payload) == data_of(call("GET", "/v1/workspaces:current")[1])

    status, payload = call("GET", "/v1/workspaces/default-ws:context?include_sources=false")
    assert "sources" not in data_of(payload) and "source_count" not in data_of(payload)

    status, payload = call("GET", "/v1/workspaces/ghost:context")
    assert status == 404 and payload["error"]["code"] == "WORKSPACE_NOT_FOUND"


def test_create_needs_an_idempotency_key_and_replays(loaded):
    status, payload = call("POST", "/v1/workspaces", {"name": "v1 空间"})
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    first = call("POST", "/v1/workspaces", {"name": "v1 空间", "description": "契约测试"},
                 {"Idempotency-Key": "create-ws-1"})
    assert first[0] == 201
    created = data_of(first[1])
    assert created["workspace"]["name"] == "v1 空间"
    assert created["workspace"]["workspace_id"] and created["notify_forwarded"] is False
    again = call("POST", "/v1/workspaces", {"name": "v1 空间", "description": "契约测试"},
                 {"Idempotency-Key": "create-ws-1"})
    assert again[0] == 201 and again[1]["data"] == created
    conflict = call("POST", "/v1/workspaces", {"name": "另一个"}, {"Idempotency-Key": "create-ws-1"})
    assert conflict[0] == 409 and conflict[1]["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_create_with_a_taken_id_is_a_conflict(loaded):
    _status, payload = call("POST", "/v1/workspaces", {"name": "x", "workspace_id": "default-ws"},
                            {"Idempotency-Key": "create-ws-taken"})
    assert payload["error"]["code"] == "RESOURCE_ID_CONFLICT"


def test_create_rejects_fields_it_does_not_accept(loaded):
    status, payload = call("POST", "/v1/workspaces", {"name": "x", "business_db_ref": "sqlite:///a.db"},
                           {"Idempotency-Key": "create-ws-unknown"})
    assert status == 422
    assert payload["error"]["details"]["fields"][0]["name"] == "body.business_db_ref"


def test_update_and_delete_a_workspace(loaded):
    _status, payload = call("POST", "/v1/workspaces", {"name": "待修改"}, {"Idempotency-Key": "update-ws-1"})
    workspace_id = data_of(payload)["workspace"]["workspace_id"]

    status, payload = call("PATCH", f"/v1/workspaces/{workspace_id}", {"description": "改过了"})
    assert status == 200
    assert data_of(payload)["description"] == "改过了"

    status, payload = call("PATCH", f"/v1/workspaces/{workspace_id}", {"workspace_id": "other"})
    assert status == 422 and payload["error"]["details"]["fields"][0]["reason"] == "unknown_field"

    status, payload = call("PATCH", "/v1/workspaces/no-such-workspace", {"name": "x"})
    assert status == 404 and payload["error"]["code"] == "WORKSPACE_NOT_FOUND"

    status, payload = call("DELETE", f"/v1/workspaces/{workspace_id}")
    assert status == 200
    assert data_of(payload)["workspace_id"] == workspace_id
    assert data_of(payload)["unbound_workspaces"] == []


def test_the_last_workspace_cannot_be_deleted(loaded, monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context

    # 只剩 default-ws 一个工作空间时不允许删除；替身只改「还剩几个空间」的判断，不真删任何东西
    single = [workspace_context.WorkspaceContext("default-ws", "默认工作空间", "", "sqlite:///unused.db")]
    monkeypatch.setattr(workspace_context, "list_workspaces", lambda: list(single))
    status, payload = call("DELETE", "/v1/workspaces/default-ws")
    assert status == 409 and payload["error"]["code"] == "LAST_WORKSPACE"


def test_probe_and_select(loaded):
    status, payload = call("GET", "/v1/workspaces/default-ws:probe")
    assert status == 200
    probe = data_of(payload)
    assert probe["workspace_id"] == "default-ws"
    assert {"ok"} <= set(probe["metadata"]) and "ok" in probe["business"]

    status, payload = call("POST", "/v1/workspaces/default-ws:select", {})
    assert status == 200
    assert data_of(payload) == {"workspace_id": "default-ws", "notify_forwarded": False}

    status, payload = call("GET", "/v1/workspaces/ghost:probe")
    assert status == 404 and payload["error"]["code"] == "WORKSPACE_NOT_FOUND"


def test_workspace_data_echoes_the_effective_workspace(loaded):
    _status, payload = call("GET", "/v1/workspaces/default-ws:probe")
    assert data_of(payload)["workspace_id"] == "default-ws"


def test_unknown_workspace_ids_do_not_leak_other_ids(loaded):
    _status, payload = call("GET", "/v1/workspaces/ghost:probe")
    assert "default-ws" not in str(payload["error"])


def test_every_workspace_operation_is_in_the_openapi_document(loaded):
    document = openapi.build_document(registry.ROUTER)
    # 别的域也有以 /v1/workspaces 开头的地址（数据源、语义……），这里只看打了工作空间标签的接口
    paths = {op.path for op in registry.ROUTER.operations() if "workspaces" in op.tags}
    assert paths == {
        "/v1/workspaces", "/v1/workspaces:current", "/v1/workspaces/{workspace_id}",
        "/v1/workspaces/{workspace_id}:context", "/v1/workspaces/{workspace_id}:probe",
        "/v1/workspaces/{workspace_id}:select",
    }
    legacy = {row["legacy_path"] for row in openapi.legacy_mapping(registry.ROUTER)}
    assert {
        "/api/dataagent/workspaces", "/api/dataagent/workspaces/{workspace_id}/update",
        "/api/dataagent/workspaces/{workspace_id}/delete", "/api/dataagent/workspaces/{workspace_id}/probe",
        "/api/dataagent/workspaces/{workspace_id}/select", "/api/dataagent/datasource/current",
        "/api/dataagent/datasource/meta",
    } <= legacy
