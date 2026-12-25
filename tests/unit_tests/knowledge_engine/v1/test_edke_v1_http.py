# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""经真实 HTTP 访问引擎的 ``/v1`` 接口：入口接线、响应头、方法和请求体上限。

在测试进程里用一个临时端口启动引擎的服务部分（不执行启动任务），核对 HTTP 层和进程内
分发得到同一个 envelope。
"""

from __future__ import annotations

import http.client
import json
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

from dataswarm.knowledge.service import __main__ as service
from dataswarm.knowledge.service.v1 import router as v1_router
from dataswarm.knowledge.service.v1.idempotency import MemoryIdempotencyStore
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call

pytestmark = pytest.mark.usefixtures("clean_workspaces")


@pytest.fixture
def engine_url():
    server = service.create_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    service.install_handler(server)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _idempotency_in_memory():
    v1_router.set_store(MemoryIdempotencyStore())
    yield
    v1_router.set_store(None)


def _request(url: str, method: str = "GET", body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, Any, dict[str, str]]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw, status, info = response.read().decode("utf-8"), response.status, dict(response.headers)
    except urllib.error.HTTPError as exc:
        raw, status, info = exc.read().decode("utf-8"), exc.code, dict(exc.headers)
    return status, (json.loads(raw) if raw else None), info


def test_v1_is_served_over_http_with_the_same_envelope_as_in_process(engine_url):
    status, payload, headers = _request(f"{engine_url}/v1/workspaces")
    assert status == 200
    assert set(payload) == {"request_id", "trace_id", "data"}
    assert headers["Content-Type"].startswith("application/json")
    assert headers["X-Request-Id"] == payload["request_id"]
    assert headers["Cache-Control"] == "no-store"
    in_process = call("GET", "/v1/workspaces")[1]
    assert in_process["data"] == payload["data"]


def test_unknown_v1_path_is_an_error_envelope(engine_url):
    status, payload, _headers = _request(f"{engine_url}/v1/semantic/anything")
    assert status == 404
    assert payload["error"]["code"] == "NOT_FOUND"


def test_unsupported_method_on_v1_is_405(engine_url):
    status, payload, headers = _request(f"{engine_url}/v1/workspaces", "PUT", {})
    assert status == 405 and payload["error"]["code"] == "METHOD_NOT_ALLOWED"
    status, payload, _headers = _request(f"{engine_url}/v1/workspaces", "PATCH", {})
    assert status == 405
    assert headers.get("Allow") == "GET, POST"


def test_patch_reaches_the_v1_router(engine_url):
    """PATCH 是 /v1 的方法（旧接口没有）；地址存在但方法不对时由 /v1 回 405，并列出可用方法。"""
    status, payload, headers = _request(f"{engine_url}/v1/workspaces/default-ws", "POST", {})
    assert status == 405
    assert payload["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert set(headers["Allow"].split(", ")) == {"PATCH", "DELETE"}


def test_trace_id_header_is_echoed(engine_url):
    status, payload, _headers = _request(f"{engine_url}/v1/workspaces", headers={"X-Trace-Id": "caller-trace-42"})
    assert status == 200 and payload["trace_id"] == "caller-trace-42"


def test_preflight_allows_the_methods_and_headers_v1_needs(engine_url):
    request = urllib.request.Request(f"{engine_url}/v1/workspaces", method="OPTIONS", headers={
        "Origin": "http://127.0.0.1:5173",
        "Access-Control-Request-Method": "PATCH",
        "Access-Control-Request-Headers": "content-type, idempotency-key",
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        assert response.status == 204
        assert "PATCH" in response.headers["Access-Control-Allow-Methods"]
        assert "idempotency-key" in response.headers["Access-Control-Allow-Headers"].lower()
        assert response.headers["Access-Control-Allow-Origin"] == "*"


def test_unknown_body_field_over_http(engine_url):
    status, payload, _headers = _request(
        f"{engine_url}/v1/workspaces", "POST", {"name": "x", "colour": "red"}, {"Idempotency-Key": "k-http"},
    )
    assert status == 422
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["details"]["fields"][0] == {
        "name": "body.colour", "reason": "unknown_field", "message": "接口不接受这个字段",
    }


def test_missing_idempotency_key_over_http(engine_url):
    status, payload, _headers = _request(f"{engine_url}/v1/workspaces", "POST", {"name": "x"})
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_default_idempotency_store_serves_real_writes(engine_url):
    """进程里用的是数据目录下的文件存储（其余用例换成了内存存储）：带副作用的第一笔写入必须能落盘并重放。"""
    v1_router.set_store(None)
    key = {"Idempotency-Key": "default-store-1"}
    first = _request(f"{engine_url}/v1/workspaces", "POST", {"name": "默认存储"}, key)
    assert first[0] == 201, first[1]
    again = _request(f"{engine_url}/v1/workspaces", "POST", {"name": "默认存储"}, key)
    assert again[0] == 201 and again[2].get("Idempotency-Replayed") == "true"
    assert again[1]["data"] == first[1]["data"]
    conflict = _request(f"{engine_url}/v1/workspaces", "POST", {"name": "另一个"}, key)
    assert conflict[0] == 409 and conflict[1]["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_malformed_json_over_http(engine_url):
    connection = http.client.HTTPConnection("127.0.0.1", int(engine_url.rsplit(":", 1)[1]), timeout=20)
    try:
        connection.request("POST", "/v1/workspaces", body=b"{not json",
                           headers={"Content-Type": "application/json", "Idempotency-Key": "k"})
        response = connection.getresponse()
        assert response.status == 400
        assert json.loads(response.read())["error"]["code"] == "INVALID_JSON"
    finally:
        connection.close()


def test_declared_body_larger_than_the_absolute_limit_is_refused_without_reading(engine_url):
    connection = http.client.HTTPConnection("127.0.0.1", int(engine_url.rsplit(":", 1)[1]), timeout=20)
    try:
        # 只声明一个超长的 Content-Length，不发送请求体：服务端必须直接回 413，而不是等着读
        connection.putrequest("POST", "/v1/workspaces")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Idempotency-Key", "k")
        connection.putheader("Content-Length", str(65 * 1024 * 1024))
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 413
        assert json.loads(response.read())["error"]["code"] == "PAYLOAD_TOO_LARGE"
    finally:
        connection.close()


def test_healthz_is_untouched(engine_url):
    status, payload, _headers = _request(f"{engine_url}/healthz")
    assert status == 200 and payload == {"ok": True, "service": "dataswarm-knowledge"}
