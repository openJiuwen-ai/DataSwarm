# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 框架本身的契约：envelope、地址匹配、字段校验、幂等、游标分页和 OpenAPI 的一致性。

这里用一个只登记了几个临时接口的路由，不依赖任何业务模块。
"""

from __future__ import annotations

import json
import time

import pytest

from dataswarm.knowledge.service.v1 import mapping, openapi, paging, router
from dataswarm.knowledge.service.v1.errors import VALIDATION_FAILED, ApiError
from dataswarm.knowledge.service.v1.idempotency import FileIdempotencyStore, Record
from dataswarm.knowledge.service.v1.request import Principal, V1Request
from dataswarm.knowledge.service.v1.router import route
from dataswarm.knowledge.service.v1.schema import Arr, Bool, Int, Obj, OneOf, Str
from tests.unit_tests.knowledge_engine.v1.edke_helpers import (
    call_on,
    data_of,
    instance_token,
    isolated_router,
    memory_store,
)


@pytest.fixture
def api():
    """一个带临时接口的空路由。"""
    with isolated_router() as fresh:
        calls: list[dict] = []

        @route("GET", "/v1/ping", operation_id="ping", summary="ping", response=Obj({"pong": Bool()}))
        def ping(req: V1Request) -> dict:
            return {"pong": True}

        @route(
            "GET", "/v1/workspaces/{workspace_id}/items", operation_id="listItems", summary="list",
            scope="workspace", listed=True, page_size=(2, 3),
            query={"kind": Str(default="all", enum=("all", "odd"))},
            response=Obj({"items": Arr(Str())}),
        )
        def list_items(req: V1Request) -> dict:
            calls.append({"workspace": req.workspace_id, "kind": req.params["kind"], "offset": req.pager.offset})
            rows = [f"{req.workspace_id}-{index}" for index in range(5)]
            return req.pager.page(req.pager.slice(rows), total=len(rows))

        @route(
            "POST", "/v1/things", operation_id="createThing", summary="create", side_effects=True,
            success_status=201,
            body=Obj({"name": Str(required=True, min_length=1), "count": Int(default=1, ge=1, le=5)}, additional=False),
            response=Obj({"name": Str(), "count": Int()}),
        )
        def create_thing(req: V1Request) -> dict:
            calls.append(dict(req.body))
            return dict(req.body)

        @route(
            "POST", "/v1/actions", operation_id="act", summary="act",
            body=OneOf("action", {
                "echo": Obj({"action": Str(required=True), "text": Str(required=True)}, additional=False),
                "count": Obj({"action": Str(required=True), "items": Arr(Str(), required=True)}, additional=False),
            }),
            response=Obj({}),
        )
        def act(req: V1Request) -> dict:
            return {"got": req.body}

        fresh.workspaces = {"ws-1": "ws-1"}  # type: ignore[attr-defined]
        yield fresh, calls


def _resolve(monkeypatch, known=("ws-1",)):
    from dataswarm.knowledge.engine.common import workspace_context

    context = workspace_context.WorkspaceContext("ws-1", "ws-1", "", "sqlite:///meta.db")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: (
        context if workspace_id in known else (_ for _ in ()).throw(
            workspace_context.WorkspaceNotFound(f"unknown workspace_id {workspace_id!r} (available: ws-1)"))
    ))


def test_success_envelope_and_trace_header(api, monkeypatch):
    fresh, _calls = api
    status, payload = call_on(fresh, "GET", "/v1/ping", headers={"X-Trace-Id": "trace-from-client-1"})
    assert status == 200
    assert set(payload) == {"request_id", "trace_id", "data"}
    assert payload["request_id"].startswith("req_")
    assert payload["trace_id"] == "trace-from-client-1"
    assert payload["data"] == {"pong": True}


@pytest.mark.parametrize("header", ["bad trace id\ninjected", "x" * 65, ""])
def test_unusable_trace_id_is_replaced(api, header):
    fresh, _calls = api
    _status, payload = call_on(fresh, "GET", "/v1/ping", headers={"X-Trace-Id": header})
    assert payload["trace_id"].startswith("tr_")


def test_error_envelope_is_stable_and_lists_the_operation(api):
    fresh, _calls = api
    status, payload = call_on(fresh, "GET", "/v1/does-not-exist")
    assert status == 404
    assert set(payload) == {"request_id", "trace_id", "error"}
    assert set(payload["error"]) == {"code", "message", "retryable"}
    assert payload["error"] == {"code": "NOT_FOUND", "message": "接口不存在", "retryable": False}


def test_wrong_method_is_405_with_allow(api):
    fresh, _calls = api
    status, payload = call_on(fresh, "DELETE", "/v1/ping")
    assert status == 405 and payload["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_unregistered_method_on_a_registered_path_is_not_matched(api):
    fresh, _calls = api
    status, _payload = call_on(fresh, "GET", "/v1/things")
    assert status == 405


def test_unknown_query_parameter_is_rejected(api):
    fresh, _calls = api
    status, payload = call_on(fresh, "GET", "/v1/ping?workspace_id=ws-1")
    assert status == 422
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["details"]["fields"] == [
        {"name": "workspace_id", "reason": "unknown_parameter", "message": "接口不接受这个查询参数"},
    ]


def test_query_value_out_of_range_and_repeated_parameter_are_rejected(api, monkeypatch):
    fresh, _calls = api
    _resolve(monkeypatch)
    status, payload = call_on(fresh, "GET", "/v1/workspaces/ws-1/items?kind=nope&page_size=many&kind=all")
    assert status == 422
    reasons = {(item["name"], item["reason"]) for item in payload["error"]["details"]["fields"]}
    assert reasons == {("kind", "repeated"), ("page_size", "type")}


def test_out_of_range_enum_is_rejected(api, monkeypatch):
    fresh, _calls = api
    _resolve(monkeypatch)
    status, payload = call_on(fresh, "GET", "/v1/workspaces/ws-1/items?kind=nope")
    assert status == 422
    assert payload["error"]["details"]["fields"] == [
        {"name": "kind", "reason": "enum", "message": "必须是 all, odd 之一"},
    ]


def test_workspace_is_resolved_once_and_the_context_is_reset(api, monkeypatch):
    fresh, _calls = api
    from dataswarm.knowledge.engine.common import workspace_context

    events = []
    _resolve(monkeypatch)
    real_set, real_reset = workspace_context.set_current, workspace_context.reset
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id: events.append(f"set {workspace_id}") or real_set(workspace_id))
    monkeypatch.setattr(workspace_context, "reset", lambda token: events.append("reset") or real_reset(token))
    real_resolve = workspace_context.resolve

    def counted(workspace_id=None):
        events.append("resolve")
        return real_resolve(workspace_id)

    monkeypatch.setattr(workspace_context, "resolve", counted)
    status, payload = call_on(fresh, "GET", "/v1/workspaces/ws-1/items?page_size=2")
    assert status == 200
    page = data_of(payload)
    assert set(page) == {"workspace_id", "items", "next_page_token", "total"}
    assert (page["items"], page["total"], bool(page["next_page_token"])) == (["ws-1-0", "ws-1-1"], 5, True)
    assert events == ["set ws-1", "resolve", "reset"]


def test_unknown_workspace_is_404_without_leaking_other_ids(api, monkeypatch):
    fresh, _calls = api
    _resolve(monkeypatch)
    status, payload = call_on(fresh, "GET", "/v1/workspaces/ws-secret/items")
    assert status == 404 and payload["error"]["code"] == "WORKSPACE_NOT_FOUND"
    assert "ws-1" not in json.dumps(payload)


def test_an_unreadable_workspace_registry_is_a_500_not_a_missing_workspace(api, monkeypatch):
    """工作空间登记表本身读不了（配置损坏、元库不可达）是服务端的故障，不能说成「工作空间不存在」。"""
    from dataswarm.knowledge.engine.common import workspace_context

    fresh, _calls = api

    def broken(workspace_id=None):
        raise workspace_context.WorkspaceContextError("invalid datasource config: permission denied")

    monkeypatch.setattr(workspace_context, "resolve", broken)
    status, payload = call_on(fresh, "GET", "/v1/workspaces/ws-1/items")
    assert status == 500 and payload["error"]["code"] == "INTERNAL_ERROR"
    assert "permission denied" not in json.dumps(payload)


def test_context_is_reset_when_the_handler_fails(api, monkeypatch):
    fresh, _calls = api
    from dataswarm.knowledge.engine.common import workspace_context

    events = []
    _resolve(monkeypatch)
    real_set, real_reset = workspace_context.set_current, workspace_context.reset
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id: events.append("set") or real_set(workspace_id))
    monkeypatch.setattr(workspace_context, "reset", lambda token: events.append("reset") or real_reset(token))

    @route("GET", "/v1/workspaces/{workspace_id}/crash", operation_id="crash", summary="crash", scope="workspace")
    def crash(req: V1Request) -> dict:
        raise RuntimeError("controller failed")

    status, _payload = call_on(fresh, "GET", "/v1/workspaces/ws-1/crash")
    assert status == 500
    assert events == ["set", "reset"]


def test_cursor_pagination_walks_every_page_once(api, monkeypatch):
    fresh, calls = api
    _resolve(monkeypatch)
    seen, token, pages = [], "", 0
    while True:
        _status, payload = call_on(fresh, "GET", f"/v1/workspaces/ws-1/items?page_size=2&page_token={token}")
        page = data_of(payload)
        seen.extend(page["items"])
        pages += 1
        token = page["next_page_token"]
        if not token:
            break
    assert seen == [f"ws-1-{index}" for index in range(5)]
    assert pages == 3 and page["total"] == 5
    assert [call["offset"] for call in calls] == [0, 2, 4]


def test_cursor_bound_to_other_filters_is_rejected(api, monkeypatch):
    fresh, _calls = api
    _resolve(monkeypatch)
    _status, payload = call_on(fresh, "GET", "/v1/workspaces/ws-1/items?page_size=2")
    token = data_of(payload)["next_page_token"]
    status, payload = call_on(fresh, "GET", f"/v1/workspaces/ws-1/items?page_size=2&kind=odd&page_token={token}")
    assert status == 400 and payload["error"]["code"] == "INVALID_PAGE_TOKEN"
    status, payload = call_on(fresh, "GET", "/v1/workspaces/ws-1/items?page_token=not-a-cursor")
    assert status == 400 and payload["error"]["code"] == "INVALID_PAGE_TOKEN"


def test_page_size_is_capped(api, monkeypatch):
    fresh, _calls = api
    _resolve(monkeypatch)
    _status, payload = call_on(fresh, "GET", "/v1/workspaces/ws-1/items?page_size=50")
    assert len(data_of(payload)["items"]) == 3


def test_unknown_write_field_is_422(api):
    fresh, calls = api
    status, payload = call_on(fresh, "POST", "/v1/things", {"name": "a", "surprise": 1}, {"Idempotency-Key": "k1"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["details"]["fields"][0]["name"] == "body.surprise"
    assert calls == []


@pytest.mark.parametrize(
    "body,expected",
    [
        ({}, "body.name"),
        ({"name": "a", "count": "3"}, "body.count"),
        ({"name": "a", "count": 9}, "body.count"),
        ({"name": ""}, "body.name"),
        ([1, 2], "body"),
    ],
)
def test_invalid_body_fields_are_422(api, body, expected):
    fresh, _calls = api
    status, payload = call_on(fresh, "POST", "/v1/things", body, {"Idempotency-Key": "k1"})
    assert status == 422
    assert expected in {item["name"] for item in payload["error"]["details"]["fields"]}


def test_malformed_json_is_400(api):
    fresh, _calls = api
    previous = router.ROUTER
    router.ROUTER = fresh
    try:
        response = router.dispatch(V1Request(method="POST", path="/v1/things", raw_body=b"{not json",
                                              headers={"idempotency-key": "k1", "content-type": "application/json"}))
    finally:
        router.ROUTER = previous
    assert response.status == 400 and response.body["error"]["code"] == "INVALID_JSON"


def test_non_json_content_type_is_415(api):
    fresh, _calls = api
    status, payload = call_on(fresh, "POST", "/v1/things", {"name": "a"},
                              {"Idempotency-Key": "k1", "Content-Type": "text/plain"})
    assert status == 415 and payload["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"


def test_body_over_the_limit_is_413(api):
    fresh, _calls = api
    status, payload = call_on(fresh, "POST", "/v1/things", {"name": "x" * (1024 * 1024 + 10)}, {"Idempotency-Key": "k1"})
    assert status == 413 and payload["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert payload["error"]["details"] == {"limit_bytes": 1024 * 1024}


def test_side_effecting_post_requires_an_idempotency_key(api):
    fresh, calls = api
    status, payload = call_on(fresh, "POST", "/v1/things", {"name": "a"})
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert calls == []


def test_same_key_and_request_replays_the_original_result(api):
    fresh, calls = api
    first = call_on(fresh, "POST", "/v1/things", {"name": "a", "count": 2}, {"Idempotency-Key": "k1"})
    second = call_on(fresh, "POST", "/v1/things", {"count": 2, "name": "a"}, {"Idempotency-Key": "k1"})
    assert first[0] == second[0] == 201
    assert first[1]["data"] == second[1]["data"] == {"name": "a", "count": 2}
    assert first[1]["request_id"] != second[1]["request_id"]
    assert calls == [{"name": "a", "count": 2}]


def test_same_key_with_another_request_is_a_conflict(api):
    fresh, calls = api
    call_on(fresh, "POST", "/v1/things", {"name": "a"}, {"Idempotency-Key": "k1"})
    status, payload = call_on(fresh, "POST", "/v1/things", {"name": "b"}, {"Idempotency-Key": "k1"})
    assert status == 409 and payload["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert calls == [{"name": "a", "count": 1}]


def test_idempotency_key_is_scoped_to_the_principal(api):
    fresh, calls = api
    call_on(fresh, "POST", "/v1/things", {"name": "a"}, {"Idempotency-Key": "k1"})
    previous = router.ROUTER
    router.ROUTER = fresh
    try:
        response = router.dispatch(V1Request(method="POST", path="/v1/things",
                                             raw_body=json.dumps({"name": "b"}).encode(),
                                             headers={"idempotency-key": "k1", "content-type": "application/json"},
                                             principal=Principal("someone-else")))
    finally:
        router.ROUTER = previous
    assert response.status == 201
    assert calls == [{"name": "a", "count": 1}, {"name": "b", "count": 1}]


def test_in_progress_key_is_reported_as_retryable(api):
    fresh, _calls = api
    with memory_store() as occupied:
        digest = router.idempotency.request_digest({
            "operation": "createThing", "path": {}, "query": {}, "body": {"name": "a", "count": 1},
        })
        occupied.begin(router.idempotency.storage_key("local-user", "", "createThing", "k1"), digest, time.time())
        status, payload = call_on(fresh, "POST", "/v1/things", {"name": "a"}, {"Idempotency-Key": "k1"})
    assert status == 409 and payload["error"]["code"] == "IDEMPOTENCY_IN_PROGRESS"
    assert payload["error"]["retryable"] is True


def test_request_digest_normalizes_binary_bodies():
    """二进制上传体按 sha256+长度归一：同字节同摘要、异字节异摘要，不序列化原始 bytes。"""
    base = {"operation": "uploadTaskPackage", "path": {"task_id": "t1"}, "query": {"token": "x"}}
    same = router.idempotency.request_digest({**base, "body": b"PK\x03\x04data"})
    same_again = router.idempotency.request_digest({**base, "body": bytearray(b"PK\x03\x04data")})
    other = router.idempotency.request_digest({**base, "body": b"PK\x03\x04other"})
    other_length = router.idempotency.request_digest({**base, "body": b"PK\x03\x04data!"})
    assert same == same_again
    assert same != other and same != other_length


def test_retryable_failure_is_not_recorded_as_the_idempotent_result(api):
    fresh, calls = api

    @route("POST", "/v1/flaky", operation_id="flaky", summary="flaky", side_effects=True, body=Obj({}))
    def flaky(req: V1Request) -> dict:
        calls.append("call")
        if len(calls) == 1:
            raise router.ApiError("SOURCE_UNAVAILABLE", "database is restarting")
        return {"ok": True}

    status, payload = call_on(fresh, "POST", "/v1/flaky", {}, {"Idempotency-Key": "k1"})
    assert status == 503 and payload["error"]["retryable"] is True
    status, payload = call_on(fresh, "POST", "/v1/flaky", {}, {"Idempotency-Key": "k1"})
    assert status == 200 and data_of(payload) == {"ok": True}
    assert calls == ["call", "call"]


def test_non_retryable_failure_is_replayed_like_a_success(api):
    fresh, calls = api
    @route("POST", "/v1/always-invalid", operation_id="alwaysInvalid", summary="invalid", side_effects=True,
           body=Obj({"name": Str(required=True)}, additional=False))
    def always_invalid(req: V1Request) -> dict:
        calls.append("call")
        raise router.ApiError("RESOURCE_ID_CONFLICT", "taken")

    first = call_on(fresh, "POST", "/v1/always-invalid", {"name": "a"}, {"Idempotency-Key": "k1"})
    second = call_on(fresh, "POST", "/v1/always-invalid", {"name": "a"}, {"Idempotency-Key": "k1"})
    assert first[0] == second[0] == 409
    assert first[1]["error"]["code"] == second[1]["error"]["code"] == "RESOURCE_ID_CONFLICT"
    assert calls == ["call"]


def test_missing_capability_is_denied_before_the_handler_runs(api):
    fresh, calls = api

    @route("GET", "/v1/admin", operation_id="admin", summary="admin", capability="workspace:admin")
    def admin(req: V1Request) -> dict:
        calls.append("admin")
        return {}

    status, payload = call_on(fresh, "GET", "/v1/admin", principal=Principal("reader", capabilities=frozenset()))
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    assert calls == []


def test_state_changing_route_cannot_rely_on_a_read_only_capability():
    with isolated_router():
        with pytest.raises(ValueError, match="read-only capability"):
            route("PATCH", "/v1/things", operation_id="patchThing", summary="patch",
                  capability="metrics:read")(lambda req: {})
        with pytest.raises(ValueError, match="read-only capability"):
            route("POST", "/v1/write-things", operation_id="writeThing", summary="write", side_effects=True,
                  capability="workspace:metadata-read", body=Obj({}))(lambda req: {})


def test_host_only_operation_needs_a_loopback_caller_and_the_instance_token(api):
    fresh, calls = api

    @route("POST", "/v1/host-only", operation_id="hostOnly", summary="host only", security="instance", body=Obj({}))
    def host_only(req: V1Request) -> dict:
        calls.append("host")
        return {}

    token = instance_token()
    remote = call_on(fresh, "POST", "/v1/host-only", {}, {"X-Jiuwen-Struct-Change-Token": token},
                     client_address="10.0.0.9")
    assert remote[0] == 403 and remote[1]["error"]["code"] == "ACCESS_DENIED"
    missing = call_on(fresh, "POST", "/v1/host-only", {}, client_address="127.0.0.1")
    assert missing[0] == 401 and missing[1]["error"]["code"] == "AUTHENTICATION_FAILED"
    wrong = call_on(fresh, "POST", "/v1/host-only", {}, {"X-Jiuwen-Struct-Change-Token": "forged"}, client_address="::1")
    assert wrong[0] == 401
    assert calls == []
    allowed = call_on(fresh, "POST", "/v1/host-only", {}, {"X-Jiuwen-Struct-Change-Token": token},
                      client_address="127.0.0.1")
    assert allowed[0] == 200 and calls == ["host"]


def test_unknown_security_mode_is_rejected_at_registration():
    with isolated_router(), pytest.raises(ValueError, match="unknown security mode"):
        route("GET", "/v1/odd", operation_id="odd", summary="odd", security="nobody")(lambda req: {})


def test_discriminated_body_selects_one_variant(api):
    fresh, _calls = api
    status, payload = call_on(fresh, "POST", "/v1/actions", {"action": "echo", "text": "hi"})
    assert status == 200 and data_of(payload) == {"got": {"action": "echo", "text": "hi"}}
    status, payload = call_on(fresh, "POST", "/v1/actions", {"action": "echo", "items": []})
    assert status == 422
    assert {item["reason"] for item in payload["error"]["details"]["fields"]} == {"missing", "unknown_field"}
    status, payload = call_on(fresh, "POST", "/v1/actions", {"action": "fly"})
    assert status == 422


def test_openapi_matches_the_registered_operations(api):
    fresh, _calls = api
    document = openapi.build_document(fresh)
    listed = sorted((method.upper(), path) for path, item in document["paths"].items() for method in item)
    assert listed == sorted((op.method, op.path) for op in fresh.operations())
    things = document["paths"]["/v1/things"]["post"]
    assert things["operationId"] == "createThing"
    assert things["x-idempotency"] == "required"
    assert things["security"] == [{"executionGrant": []}, {}]
    # 带请求体的写接口：请求体过大、格式不对的错误也列出来；有副作用的 POST 另有幂等键的 400 和 409
    assert set(things["responses"]) == {"201", "400", "404", "405", "409", "413", "415", "422", "500"}
    assert document["components"]["schemas"]["CreateThingRequest"]["additionalProperties"] is False
    items = document["paths"]["/v1/workspaces/{workspace_id}/items"]["get"]
    assert [parameter["name"] for parameter in items["parameters"]] == ["workspace_id", "kind", "page_size", "page_token"]
    assert set(items["responses"]) == {"200", "400", "404", "405", "422", "500"}
    assert items["responses"]["422"]["$ref"] == "#/components/responses/Error"
    assert [parameter["schema"]["type"] for parameter in items["parameters"] if parameter["name"] == "page_size"] == ["integer"]
    actions = document["paths"]["/v1/actions"]["post"]
    request_ref = actions["requestBody"]["content"]["application/json"]["schema"]
    assert request_ref["$ref"] == "#/components/schemas/ActRequest"
    assert set(document["components"]["schemas"]["ActRequest"]["discriminator"]["mapping"].values()) == {
        "#/components/schemas/ActRequestEcho", "#/components/schemas/ActRequestCount",
    }


def test_legacy_routes_are_collected_into_a_mapping(api):
    fresh, _calls = api
    fresh.add(router.Operation("GET", "/v1/old", "oldOne", "old", lambda req: {}, legacy=("GET /api/dataagent/old",)))
    assert openapi.legacy_mapping(fresh) == [{
        "legacy_method": "GET", "legacy_path": "/api/dataagent/old", "method": "GET", "path": "/v1/old",
        "operation_id": "oldOne", "summary": "old",
    }]


def test_error_messages_have_credentials_masked(api):
    fresh, _calls = api

    @route("GET", "/v1/leak", operation_id="leak", summary="leak")
    def leak(req: V1Request) -> dict:
        raise router.ApiError("BAD_REQUEST", "cannot connect to mysql://root:secret99@host/db password=hunter2")

    _status, payload = call_on(fresh, "GET", "/v1/leak")
    assert payload["error"]["code"] == "BAD_REQUEST"
    assert "secret99" not in payload["error"]["message"] and "hunter2" not in payload["error"]["message"]


def test_unexpected_failure_is_a_redacted_500(api):
    fresh, _calls = api

    @route("GET", "/v1/boom", operation_id="boom", summary="boom")
    def boom(req: V1Request) -> dict:
        raise RuntimeError("api_key=sk-abcdef123456")

    status, payload = call_on(fresh, "GET", "/v1/boom")
    assert status == 500
    assert payload["error"] == {"code": "INTERNAL_ERROR", "message": "处理请求时出错，详情见引擎日志", "retryable": False}
    assert "sk-abcdef" not in json.dumps(payload)


def test_route_declarations_must_be_consistent():
    with isolated_router() as fresh:
        with pytest.raises(ValueError, match="workspace-scoped"):
            route("GET", "/v1/workspaces/{workspace_id}", operation_id="a", summary="a", scope="none")(
                lambda req: {})
        with pytest.raises(ValueError, match="body declaration"):
            route("POST", "/v1/x", operation_id="b", summary="b", side_effects=True)(lambda req: {})
        with pytest.raises(ValueError, match="must start with /v1/"):
            route("GET", "/api/dataagent/x", operation_id="not-v1", summary="old path")(lambda req: {})

        @route("GET", "/v1/y", operation_id="c", summary="c")
        def first(req: V1Request) -> dict:
            return {}

        with pytest.raises(ValueError, match="already registered"):
            route("GET", "/v1/y", operation_id="d", summary="d")(lambda req: {})
        with pytest.raises(ValueError, match="operation_id already registered"):
            route("GET", "/v1/z", operation_id="c", summary="z")(lambda req: {})
        assert [op.operation_id for op in fresh.operations()] == ["c"]


def test_static_segment_wins_over_a_parameter():
    with isolated_router() as fresh:
        @route("GET", "/v1/analyses/efforts", operation_id="efforts", summary="efforts")
        def efforts(req: V1Request) -> dict:
            return {"static": True}

        @route("GET", "/v1/analyses/{analysis_id}", operation_id="one", summary="one")
        def one(req: V1Request) -> dict:
            return {"id": req.path_params["analysis_id"]}

        operation, params = fresh.match("GET", "/v1/analyses/efforts")
        assert operation.operation_id == "efforts" and params == {}
        operation, params = fresh.match("GET", "/v1/analyses/a:b")
        assert operation.operation_id == "one" and params == {"analysis_id": "a:b"}


def test_custom_verb_on_a_parameter_with_a_colon():
    with isolated_router() as fresh:
        @route("GET", "/v1/sources/{source_id}:probe", operation_id="probe", summary="probe")
        def probe(req: V1Request) -> dict:
            return {"id": req.path_params["source_id"]}

        operation, params = fresh.match("GET", "/v1/sources/a:b:probe")
        assert operation.operation_id == "probe" and params == {"source_id": "a:b"}
        with pytest.raises(router.ApiError) as missing:
            fresh.match("GET", "/v1/sources/probe")
        assert missing.value.code == "NOT_FOUND"


def test_cursor_decodes_whatever_its_payload_length():
    """游标不带 base64 填充。偏移 50、每页 50 的游标载荷是 38 字节，去掉填充后的长度不规整，也必须解得开。"""
    filters = {"kind": "all"}
    for offset in range(0, 130, 5):
        first = paging.Pager.from_request({"page_size": 50}, default_size=50, max_size=200, filters=filters)
        token = first.token_for(offset)
        again = paging.Pager.from_request(
            {"page_size": 50, "page_token": token}, default_size=50, max_size=200, filters=filters,
        )
        assert (again.offset, again.page_size) == (offset, 50), token
        assert "=" not in token


def test_handler_can_pick_the_success_status_of_one_response(api):
    """有时同步完成、有时转后台的接口：声明的是 202，同步完成的那一次回 200。"""
    fresh, _calls = api

    @route(
        "POST", "/v1/jobs", operation_id="startJob", summary="start", success_status=202,
        body=Obj({"sync": Bool(default=False)}, additional=False), response=Obj({"state": Str()}),
    )
    def start_job(req: V1Request) -> dict:
        if req.body["sync"]:
            req.response_status = 200
        return {"state": "done" if req.body["sync"] else "queued"}

    status, payload = call_on(fresh, "POST", "/v1/jobs", {"sync": True})
    assert (status, data_of(payload)) == (200, {"state": "done"})
    status, payload = call_on(fresh, "POST", "/v1/jobs", {})
    assert (status, data_of(payload)) == (202, {"state": "queued"})


def test_success_status_outside_2xx_is_a_server_bug(api):
    fresh, _calls = api

    @route("GET", "/v1/odd", operation_id="odd", summary="odd")
    def odd(req: V1Request) -> dict:
        req.response_status = 404
        return {}

    status, payload = call_on(fresh, "GET", "/v1/odd")
    assert status == 500 and payload["error"]["code"] == "INTERNAL_ERROR"


def test_business_failure_with_an_unregistered_code_keeps_the_code_in_details():
    """业务层自己的失败码没有登记时不能变成 500：响应用通用码，业务码放进 details 供排查。"""
    with pytest.raises(router.ApiError) as caught:
        mapping.check({"ok": False, "error": "binding was removed", "error_code": "SOURCE_BINDING_REMOVED"})
    assert (caught.value.code, caught.value.status) == ("BAD_REQUEST", 400)
    assert caught.value.details == {"business_code": "SOURCE_BINDING_REMOVED"}
    with pytest.raises(router.ApiError) as registered:
        mapping.check({"ok": False, "error": "taken", "error_code": "RESOURCE_ID_CONFLICT", "source_id": "a"})
    assert (registered.value.code, registered.value.details) == ("RESOURCE_ID_CONFLICT", {"source_id": "a"})


def test_an_action_on_a_parameter_wins_over_the_bare_parameter_regardless_of_order():
    """编号里可以带冒号：先登记 /{id} 再登记 /{id}:probe 时，a:b:probe 仍然落到动作接口上。"""
    with isolated_router() as fresh:
        @route("GET", "/v1/sources/{source_id}", operation_id="one", summary="one")
        def one(req: V1Request) -> dict:
            return {"id": req.path_params["source_id"]}

        @route("GET", "/v1/sources/{source_id}:probe", operation_id="probe", summary="probe")
        def probe(req: V1Request) -> dict:
            return {"probe": req.path_params["source_id"]}

        assert fresh.match("GET", "/v1/sources/a:b:probe")[0].operation_id == "probe"
        assert fresh.match("GET", "/v1/sources/a:b:probe")[1] == {"source_id": "a:b"}
        assert fresh.match("GET", "/v1/sources/a:b")[0].operation_id == "one"


class _BrokenStore:
    """An idempotency store whose disk is unavailable."""

    def __init__(self, broken: str, claimed: bool = True) -> None:
        self.broken = broken
        self.claimed = claimed
        self.released: list[str] = []

    def _fail(self, stage: str) -> None:
        if stage == self.broken:
            raise OSError("disk full")

    def get(self, key: str) -> Record | None:
        self._fail("get")
        return None

    def begin(self, key: str, digest: str, now: float) -> bool:
        self._fail("begin")
        return self.claimed

    def finish(self, key: str, digest: str, status: int, body: dict) -> None:
        self._fail("finish")

    def release(self, key: str, digest: str) -> None:
        self.released.append(key)


def test_idempotency_store_outage_refuses_the_write_before_it_runs(api, monkeypatch):
    """读不了幂等记录就不执行写操作：没有记录，重试可能把它再做一遍。回答 503，可以重试。"""
    fresh, calls = api
    monkeypatch.setattr(router, "get_store", lambda: _BrokenStore("begin"))
    status, payload = call_on(fresh, "POST", "/v1/things", {"name": "x"}, {"Idempotency-Key": "k"})
    assert status == 503 and payload["error"]["code"] == "IDEMPOTENCY_STORE_UNAVAILABLE"
    assert payload["error"]["retryable"] is True and calls == []


def test_an_occupied_key_whose_record_cannot_be_read_is_neither_replayed_nor_rerun(api, monkeypatch):
    """键已经被占用、上一次的结果却读不出来：不猜，也不重新执行写操作。"""
    fresh, calls = api
    monkeypatch.setattr(router, "get_store", lambda: _BrokenStore("get", claimed=False))
    status, payload = call_on(fresh, "POST", "/v1/things", {"name": "x"}, {"Idempotency-Key": "k"})
    assert status == 503 and payload["error"]["code"] == "IDEMPOTENCY_STORE_UNAVAILABLE"
    assert calls == []


def test_a_result_that_cannot_be_recorded_is_still_returned(api, monkeypatch):
    """写操作成功、结果却没记下来：仍然回答成功，并放弃占用，之后同一把键的重试会重新执行。"""
    fresh, calls = api
    store = _BrokenStore("finish")
    monkeypatch.setattr(router, "get_store", lambda: store)
    status, payload = call_on(fresh, "POST", "/v1/things", {"name": "x"}, {"Idempotency-Key": "k"})
    assert status == 201 and data_of(payload) == {"name": "x", "count": 1}
    assert calls == [{"name": "x", "count": 1}] and len(store.released) == 1


def test_a_rejection_that_cannot_be_recorded_keeps_its_own_error(api, monkeypatch):
    """接口按契约拒绝，而这个失败没记下来：调用方拿到的仍是原来的错误，不是存储故障。"""
    fresh, _calls = api

    @route("POST", "/v1/refusals", operation_id="refuse", summary="refuse", side_effects=True, body=Obj({}))
    def refuse(req: V1Request) -> dict:
        raise ApiError(VALIDATION_FAILED.code, "名称重复")

    store = _BrokenStore("finish")
    monkeypatch.setattr(router, "get_store", lambda: store)
    status, payload = call_on(fresh, "POST", "/v1/refusals", {}, {"Idempotency-Key": "k"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "名称重复" and len(store.released) == 1


def test_stored_results_hold_plain_json_values(tmp_path):
    """业务数据里的数值库标量在写出响应时会被转换；存下来的结果也要能原样重放。"""
    import numpy

    store = FileIdempotencyStore(tmp_path / "idempotency")
    body = {"request_id": "req_1", "trace_id": "tr_1", "data": {"score": numpy.float32(0.5), "rank": numpy.int64(3)}}
    assert store.begin("k", "d", 1.0)
    store.finish("k", "d", 200, body)
    record = store.get("k")
    assert record is not None and record.state == "done" and record.body is not None
    replayed = record.body
    assert type(replayed["data"]["score"]) is float and replayed["data"] == {"score": 0.5, "rank": 3}


def test_a_record_that_cannot_be_read_is_not_mistaken_for_an_absent_one(tmp_path):
    """记录文件在、却读不出来：不能当成「没有记录」，否则带同一个键的写操作会再做一遍。"""
    store = FileIdempotencyStore(tmp_path / "idempotency")
    store.directory.mkdir(parents=True)
    store._path("k").mkdir()  # 目录占着记录文件的位置，读它一定失败
    with pytest.raises(OSError):
        store.get("k")
    assert store.get("missing") is None
