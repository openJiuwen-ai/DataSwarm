# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据知识引擎的进程入口（第 3 步）：监听本机端口，把请求分发给引擎里的模块。

这里在测试进程里用一个临时端口启动引擎的服务部分（不执行启动任务），
通过 HTTP 访问它，核对健康检查、路由分发和只读的规定。
"""

from __future__ import annotations

import dataclasses
import json
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.service import __main__ as service
from dataswarm.knowledge.service.v1 import router
from dataswarm.knowledge.service.v1.request import V1Request
from tests.unit_tests.knowledge_engine.v1.edke_helpers import memory_store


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


def _request(url: str, method: str = "GET", body: dict | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw, status = response.read().decode("utf-8"), response.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read().decode("utf-8"), exc.code
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, raw


def test_default_port_is_30003():
    assert service.DEFAULT_PORT == 30003
    assert service.DEFAULT_HOST == "127.0.0.1"


@pytest.mark.parametrize(
    "address,allowed",
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("127.5.4.3", True),
        ("10.0.0.5", False),
        ("192.168.1.2", False),
        ("::ffff:10.0.0.5", False),
    ],
)
def test_health_check_is_limited_to_loopback_clients(address, allowed):
    assert service.is_loopback(address) is allowed


def test_health_check_answers(engine_url):
    status, payload = _request(f"{engine_url}/healthz")
    assert status == 200
    assert payload["ok"] is True


def test_unknown_path_is_a_json_404(engine_url):
    status, payload = _request(f"{engine_url}/api/unknown")
    assert status == 404
    assert payload == {"error": "not_found"}


def _one_workspace(monkeypatch, workspace_id: str = "ws-1") -> list[str]:
    """测试进程的数据目录是空的：替身出唯一的工作空间 ``workspace_id``，并记下工作空间上下文的进入和恢复。"""
    context = workspace_context.WorkspaceContext(workspace_id, workspace_id, "", "sqlite:///unused.db")
    events: list[str] = []
    real_set, real_reset = workspace_context.set_current, workspace_context.reset

    def resolve(requested=None):
        if requested not in (None, workspace_id):
            raise workspace_context.WorkspaceNotFound(f"unknown workspace_id {requested!r} (available: {workspace_id})")
        return context

    monkeypatch.setattr(workspace_context, "resolve", resolve)
    monkeypatch.setattr(workspace_context, "set_current",
                        lambda requested: events.append(f"set {requested}") or real_set(requested))
    monkeypatch.setattr(workspace_context, "reset", lambda token: events.append("reset") or real_reset(token))
    return events


def _serve_with(monkeypatch, method: str, path: str, handler) -> None:
    """把一个已登记接口的处理函数换成 ``handler``：请求经过 HTTP 和路由之后到达它。"""
    for operation, pattern, count in router.ROUTER._routes:
        if (operation.method, operation.path) == (method, path):
            replacement = dataclasses.replace(operation, handler=handler)
            routes = [(replacement if item is operation else item, *rest) for item, *rest in router.ROUTER._routes]
            monkeypatch.setattr(router.ROUTER, "_routes", routes)
            return
    raise AssertionError(f"{method} {path} 没有登记")


def test_data_requests_reach_the_registered_handlers(engine_url, monkeypatch):
    """数据域的请求交给登记的接口处理；工作空间标识取自地址，不在进程里。"""
    seen = []

    def read(req: V1Request) -> dict:
        seen.append(("read", req.path_params["workspace_id"], req.params["include_sources"]))
        return {"handled_by": "engine"}

    def write(req: V1Request) -> dict:
        seen.append(("write", req.path_params["workspace_id"], dict(req.body)))
        return {"handled_by": "engine", "body": dict(req.body)}

    _one_workspace(monkeypatch)
    _serve_with(monkeypatch, "GET", "/v1/workspaces/{workspace_id}:context", read)
    _serve_with(monkeypatch, "POST", "/v1/workspaces/{workspace_id}:select", write)
    with memory_store():
        status, payload = _request(f"{engine_url}/v1/workspaces/ws-1:context?include_sources=false")
        assert status == 200 and payload["data"] == {"handled_by": "engine", "workspace_id": "ws-1"}

        status, payload = _request(f"{engine_url}/v1/workspaces/ws-1:select", "POST", {"session_id": "s-1"})
        assert status == 200
        assert payload["data"] == {"handled_by": "engine", "body": {"session_id": "s-1"}, "workspace_id": "ws-1"}
    assert seen == [("read", "ws-1", False), ("write", "ws-1", {"session_id": "s-1"})]


def test_workspace_context_is_taken_from_the_path_and_restored(engine_url, monkeypatch):
    """需要工作空间的请求：分发之前按地址里的标识设置工作空间，处理完之后恢复。"""
    events = _one_workspace(monkeypatch)
    seen = []

    def delete(req: V1Request) -> dict:
        seen.append((req.path_params["workspace_id"], workspace_context.current_workspace().workspace_id))
        return {"version_id": req.path_params["version_id"]}

    _serve_with(monkeypatch, "DELETE", "/v1/workspaces/{workspace_id}/knowledge/documents/{version_id}", delete)
    status, payload = _request(f"{engine_url}/v1/workspaces/ws-1/knowledge/documents/dv-1", "DELETE")
    assert status == 200 and payload["data"] == {"version_id": "dv-1", "workspace_id": "ws-1"}
    assert seen == [("ws-1", "ws-1")] and events == ["set ws-1", "reset"]


def test_workspace_comes_from_the_path_never_from_an_earlier_request(engine_url, monkeypatch):
    """地址里的工作空间不存在时由引擎报告原因，不会去读别的请求留下的状态。"""
    events = _one_workspace(monkeypatch)
    status, payload = _request(f"{engine_url}/v1/workspaces/ws-other:context")
    assert status == 404 and payload["error"]["code"] == "WORKSPACE_NOT_FOUND"
    assert "ws-1" not in json.dumps(payload)  # 说明里不列出别的工作空间
    assert events == ["set ws-other"]  # 没有进入成功，也就没有东西要恢复


def test_unexpected_handler_failure_becomes_a_500_and_the_engine_keeps_serving(engine_url, monkeypatch):
    """接口意外出错：返回 500，工作空间的上下文仍然被恢复，引擎继续处理后面的请求。"""
    events = _one_workspace(monkeypatch)

    def broken(req: V1Request) -> dict:
        raise RuntimeError("controller failed api_key=sk-abcdef123456")

    _serve_with(monkeypatch, "GET", "/v1/workspaces/{workspace_id}:context", broken)
    status, payload = _request(f"{engine_url}/v1/workspaces/ws-1:context")
    assert status == 500
    assert payload["error"]["code"] == "INTERNAL_ERROR"
    assert "sk-abcdef123456" not in json.dumps(payload)  # 出错的原因写进日志，不回给调用方
    assert events == ["set ws-1", "reset"]
    # 之后引擎照常处理请求
    status, _payload = _request(f"{engine_url}/healthz")
    assert status == 200


def test_methods_outside_the_formal_api_are_rejected(engine_url):
    """/v1 以外的地址只提供 GET、POST、DELETE；/v1 地址上没有登记的方法得到 405。"""
    status, _payload = _request(f"{engine_url}/embed", "PUT", {})
    assert status == 501

    status, payload = _request(f"{engine_url}/v1/settings/graph", "DELETE")
    assert status == 405 and payload["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_fix_execution_is_not_offered(engine_url, monkeypatch):
    """产品对用户的数据库只读：引擎不提供「执行修复」，请求会得到说明。"""
    _one_workspace(monkeypatch)
    status, payload = _request(
        f"{engine_url}/v1/workspaces/ws-1/inspection-fix-plans/run-1:execute",
        "POST",
        {"confirm_item_uids": ["a"], "plan_path": "p.json"},
    )
    assert status == 403
    assert payload["error"]["code"] == "ACCESS_DENIED"
    assert "只读" in payload["error"]["message"]


def test_inspection_routes_are_handled_by_the_engine(engine_url, monkeypatch):
    """巡检的请求带着地址里的工作空间和批次号到达引擎里巡检的处理代码。"""
    from dataswarm.knowledge.engine.governance import inspection_api

    _one_workspace(monkeypatch)
    seen = []
    monkeypatch.setattr(inspection_api, "fix_plan", lambda run_id: seen.append(run_id) or {"run_id": run_id})
    status, payload = _request(f"{engine_url}/v1/workspaces/ws-1/inspection-fix-plans/run-1")
    assert status == 200  # 请求到达了引擎里巡检的处理代码
    assert payload["data"]["fix_plan"] == {"run_id": "run-1"} and seen == ["run-1"]


@pytest.mark.parametrize("method, path, body", [
    ("GET", "/api/dataagent/workspaces", None),
    ("POST", "/api/dataagent/datasource/create", {"name": "orders"}),
    ("GET", "/api/dataagent/metrics/v2/health", None),
    ("GET", "/api/inspection/runs", None),
    ("POST", "/internal/analysis/session", {}),
], ids=["workspaces", "datasource", "metrics", "inspection", "analysis_session"])
def test_old_unversioned_addresses_are_gone(engine_url, method, path, body):
    """旧的未版本化地址已经下线：引擎回答 404，请求不会到达任何处理代码。"""
    status, payload = _request(f"{engine_url}{path}", method, body)
    assert status == 404 and payload == {"error": "not_found"}

