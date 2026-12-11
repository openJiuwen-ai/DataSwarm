# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据知识引擎允许浏览器直接访问（第 3 步的补充）：监听地址可以配置，名单里的页面来源可以跨域访问。

这里在测试进程里用一个临时端口启动引擎的服务部分（不执行启动任务），
通过 HTTP 访问它，核对跨域的响应头和浏览器的预检请求。
"""

from __future__ import annotations

import threading
import urllib.error
import urllib.request

import pytest

from dataswarm.knowledge.service import __main__ as service

PAGE_ORIGIN = "http://127.0.0.1:16173"


@pytest.fixture
def engine_url():
    """在本机的一个临时端口上启动引擎的服务部分。"""
    server = service.create_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    service.install_handler(server)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def restore_cors_origins():
    """用例里改了跨域名单时，结束后恢复默认名单。"""
    yield
    service.configure_cors_origins(",".join(service.DEFAULT_CORS_ORIGINS))


def _request(url: str, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, object, str]:
    """发一个请求，返回状态码、响应头和响应体的文本。"""
    request = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.headers, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read().decode("utf-8")


def test_default_host_is_loopback_and_follows_the_environment(monkeypatch):
    monkeypatch.delenv("DATASWARM_ENGINE_HOST", raising=False)
    assert service.default_host() == "127.0.0.1"
    monkeypatch.setenv("DATASWARM_ENGINE_HOST", "0.0.0.0")
    assert service.default_host() == "0.0.0.0"


@pytest.mark.parametrize(
    "bound,client,allowed",
    [
        ("127.0.0.1", "127.0.0.1", True),
        ("127.0.0.1", "10.0.0.5", False),
        ("0.0.0.0", "10.0.0.5", True),
    ],
)
def test_health_check_is_local_only_unless_the_engine_is_exposed(bound, client, allowed):
    assert service.health_check_allowed(client, bound) is allowed


def test_page_origin_gets_cors_headers(engine_url):
    status, headers, _ = _request(f"{engine_url}/healthz", headers={"Origin": PAGE_ORIGIN})
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == "*"
    assert "Origin" in headers.get("Vary", "")


def test_every_page_origin_is_allowed_by_default(engine_url):
    status, headers, _ = _request(f"{engine_url}/healthz", headers={"Origin": "http://other.example:8080"})
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == "*"


def test_requests_without_a_page_origin_are_unchanged(engine_url):
    status, headers, _ = _request(f"{engine_url}/healthz")
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") is None


def test_preflight_from_a_page_origin_is_answered(engine_url):
    status, headers, _ = _request(
        f"{engine_url}/healthz",
        method="OPTIONS",
        headers={
            "Origin": PAGE_ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert status == 204
    assert headers.get("Access-Control-Allow-Origin") == "*"
    assert "POST" in headers.get("Access-Control-Allow-Methods", "")
    assert headers.get("Access-Control-Allow-Headers") == "content-type"


def test_preflight_without_a_page_origin_is_rejected(engine_url):
    status, headers, body = _request(f"{engine_url}/healthz", method="OPTIONS")
    assert status == 403
    assert headers.get("Access-Control-Allow-Origin") is None
    assert "origin is not allowed" in body


def test_preflight_from_an_origin_outside_a_configured_list_is_rejected(engine_url, restore_cors_origins):
    service.configure_cors_origins("http://10.0.0.9:16173")
    status, _, body = _request(
        f"{engine_url}/healthz",
        method="OPTIONS",
        headers={"Origin": "http://other.example:8080", "Access-Control-Request-Method": "POST"},
    )
    assert status == 403
    assert "origin is not allowed" in body


def test_configured_origins_replace_the_default_list(engine_url, restore_cors_origins):
    service.configure_cors_origins("http://10.0.0.9:16173/")
    assert service.cors_allow_origin("http://10.0.0.9:16173") == "http://10.0.0.9:16173"
    status, headers, _ = _request(f"{engine_url}/healthz", headers={"Origin": "http://10.0.0.9:16173"})
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == "http://10.0.0.9:16173"
    assert service.cors_allow_origin(PAGE_ORIGIN) == ""
    assert service.cors_allow_origin(None) == ""


def test_every_origin_can_be_allowed(restore_cors_origins):
    service.configure_cors_origins("*")
    assert service.cors_allow_origin("http://anything.example") == "*"
