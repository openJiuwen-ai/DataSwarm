# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一客户端的契约：进程内调用和 HTTP 调用走同一个 ``/v1``，得到同一个结果。"""

from __future__ import annotations

import json
import threading

import pytest

from dataswarm.knowledge.client.engine_client import (
    EngineError,
    EngineUnavailable,
    HttpTransport,
    KnowledgeEngineClient,
)
from dataswarm.knowledge.service import __main__ as service
from dataswarm.knowledge.service.v1 import router as v1_router
from dataswarm.knowledge.service.v1.idempotency import MemoryIdempotencyStore
from dataswarm.knowledge.service.v1.local import LocalTransport

pytestmark = pytest.mark.usefixtures("clean_workspaces")


@pytest.fixture
def clients():
    """HTTP 客户端连到一个临时端口上的引擎，进程内客户端直接调用分发函数。"""
    server = service.create_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    service.install_handler(server)
    v1_router.set_store(MemoryIdempotencyStore())
    yield (
        KnowledgeEngineClient(HttpTransport(f"http://127.0.0.1:{server.server_address[1]}")),
        KnowledgeEngineClient(LocalTransport()),
    )
    v1_router.set_store(None)
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


#: (方法, 路径, 查询参数, 请求体, 额外请求头)：每一条都分别经两种 transport 发一次
REQUESTS = [
    ("GET", "/v1/workspaces", None, None, None),
    ("GET", "/v1/workspaces", {"page_size": 1}, None, None),
    ("GET", "/v1/workspaces:current", {"include_sources": False}, None, None),
    ("GET", "/v1/workspaces/default-ws:probe", None, None, None),
    ("PATCH", "/v1/workspaces/default-ws", None, {"description": "两种调用方式改出同一个结果"}, None),
    ("GET", "/v1/workspaces/does-not-exist:probe", None, None, None),
    ("GET", "/v1/workspaces", {"workspace_id": "old-style"}, None, None),
    ("GET", "/v1/workspaces", {"page_size": "abc"}, None, None),
    ("GET", "/v1/does-not-exist", None, None, None),
    ("PUT", "/v1/workspaces", None, {}, None),
    ("POST", "/v1/workspaces", None, {"name": "x", "colour": "red"}, None),
    ("POST", "/v1/workspaces", None, {"name": "没有幂等键"}, None),
]


@pytest.mark.parametrize("method,path,query,body,headers", REQUESTS)
def test_http_and_in_process_calls_agree(clients, method, path, query, body, headers):
    http_client, local_client = clients
    outcomes = []
    for client in (http_client, local_client):
        try:
            outcomes.append(("ok", client.call(method, path, query=query, body=body, headers=headers,
                                               idempotency_key="same-key-for-both")))
        except EngineError as error:
            outcomes.append(("error", error.status, error.code, error.message, error.retryable, error.details))
    http_outcome, local_outcome = outcomes
    assert http_outcome == local_outcome


def test_success_returns_data_and_errors_carry_stable_information(clients):
    http_client, _local_client = clients
    page = http_client.get("/v1/workspaces")
    assert {"items", "next_page_token", "total"} <= set(page) and "request_id" not in page
    with pytest.raises(EngineError) as rejected:
        http_client.post("/v1/workspaces", {"name": "x", "colour": "red"})
    error = rejected.value
    assert (error.status, error.code, error.retryable) == (422, "VALIDATION_FAILED", False)
    assert error.details["fields"] == [{"name": "body.colour", "reason": "unknown_field", "message": "接口不接受这个字段"}]
    assert error.request_id.startswith("req_") and error.operation == "POST /v1/workspaces"
    with pytest.raises(EngineError) as missing:
        http_client.post("/v1/workspaces", {"name": "x", "colour": "red"})
    assert (missing.value.status, missing.value.code) == (422, "VALIDATION_FAILED")


def test_a_post_gets_a_fresh_idempotency_key_unless_one_is_given():
    seen = []

    class Recording:
        def send(self, method, target, body, headers):
            seen.append(headers.get("Idempotency-Key"))
            return 200, {"request_id": "req_x", "trace_id": "tr_x", "data": {"ok": True}}, {}

    client = KnowledgeEngineClient(Recording())
    client.post("/v1/things", {})
    client.post("/v1/things", {})
    client.post("/v1/things", {}, idempotency_key="chosen-by-caller")
    client.patch("/v1/things/1", {})
    assert len(seen[0]) == 32 and len(seen[1]) == 32 and seen[0] != seen[1]
    assert seen[2] == "chosen-by-caller" and seen[3] is None


def test_list_helpers_walk_every_page(clients):
    http_client, local_client = clients
    first = http_client.list("/v1/workspaces", page_size=1)
    everything = list(http_client.iter_items("/v1/workspaces", page_size=1))
    assert everything[:1] == first["items"] and len(everything) == first["total"]
    assert everything == list(local_client.iter_items("/v1/workspaces", page_size=2))


def test_only_v1_may_be_called(clients):
    http_client, _local_client = clients
    with pytest.raises(ValueError, match="only /v1"):
        http_client.get("/api/dataagent/workspaces")


def test_unreachable_engine_is_reported_as_unavailable():
    # 先占住一个端口再放开，拿到一个确定没有服务在听的端口
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    client = KnowledgeEngineClient(HttpTransport(f"http://127.0.0.1:{port}", timeout=2))
    with pytest.raises(EngineUnavailable):
        client.get("/v1/workspaces")


def test_base_url_must_be_an_origin():
    with pytest.raises(ValueError, match="origin"):
        HttpTransport("http://127.0.0.1:30003/api")
    with pytest.raises(ValueError, match="origin"):
        HttpTransport("ftp://127.0.0.1")


def test_a_reply_that_is_not_an_envelope_is_an_error():
    class Garbled:
        def send(self, method, target, body, headers):
            return 502, {}, {}

    with pytest.raises(EngineError) as error:
        KnowledgeEngineClient(Garbled()).get("/v1/workspaces")
    assert (error.value.status, error.value.code) == (502, "BAD_RESPONSE")


def test_trace_id_and_static_headers_are_sent():
    seen = {}

    class Recording:
        def send(self, method, target, body, headers):
            seen.update(target=target, headers=dict(headers), body=json.loads(body) if body else None)
            return 200, {"request_id": "req_x", "trace_id": "tr_x", "data": {}}, {}

    transport = Recording()
    transport.headers = {"X-Jiuwen-Struct-Change-Token": "instance-token"}
    client = KnowledgeEngineClient(transport, trace_id="turn-7")
    client.call("POST", "/v1/workspaces/ws-1/analysis-sessions/s1:view", body={"analysis_id": "a1"},
                headers=transport.headers)
    assert seen["target"] == "/v1/workspaces/ws-1/analysis-sessions/s1:view"
    assert seen["headers"]["X-Trace-Id"] == "turn-7"
    assert seen["headers"]["X-Jiuwen-Struct-Change-Token"] == "instance-token"
    assert seen["headers"]["Content-Type"] == "application/json" and seen["body"] == {"analysis_id": "a1"}
