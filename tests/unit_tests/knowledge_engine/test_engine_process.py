# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据知识引擎的进程入口（第 3 步）：监听本机端口，把请求分发给引擎里的模块。

这里在测试进程里用一个临时端口启动引擎的服务部分（不执行启动任务），
通过 HTTP 访问它，核对健康检查、路由分发和只读的规定。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

from dataswarm.knowledge.service import __main__ as service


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


def _request(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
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


def test_data_requests_reach_the_engine_controllers(engine_url, monkeypatch):
    """数据域的请求交给引擎里对应的模块处理；工作空间标识在请求上，不在进程里。"""
    from dataswarm.knowledge.service import dispatch

    seen = []

    def handle(handler, parsed):
        seen.append((parsed.path, handler._query_arg(parsed, "workspace_id")))
        handler._write_json(200, {"ok": True, "handled_by": "engine", "body": handler._read_body_json()})

    monkeypatch.setattr(dispatch.workspace_ctrl, "handle_get", handle)
    monkeypatch.setattr(dispatch.workspace_ctrl, "handle_post", handle)

    status, payload = _request(f"{engine_url}/api/dataagent/workspaces?workspace_id=ws-1")
    assert status == 200 and payload["handled_by"] == "engine"
    assert seen == [("/api/dataagent/workspaces", "ws-1")]

    status, payload = _request(f"{engine_url}/api/dataagent/workspaces", "POST", {"name": "订单"})
    assert status == 200 and payload["body"] == {"name": "订单"}


def test_delete_requests_reach_the_engine_controllers(engine_url, monkeypatch):
    """需要工作空间的请求：分发之前按请求上的标识设置工作空间，处理完之后恢复。"""
    from dataswarm.knowledge.service import dispatch

    events = []
    context = dispatch.workspace_context.WorkspaceContext("ws-1", "ws-1", "", "")
    monkeypatch.setattr(dispatch.workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(
        dispatch.workspace_context, "set_current", lambda workspace_id: events.append(f"set {workspace_id}") or "token"
    )
    monkeypatch.setattr(dispatch.workspace_context, "reset", lambda token: events.append("reset"))

    def handle_delete(handler, parsed):
        events.append(f"handle {parsed.path}")
        handler._write_json(200, {"ok": True})

    monkeypatch.setattr(dispatch.knowledge_api, "handle_delete", handle_delete)
    status, payload = _request(f"{engine_url}/api/dataagent/knowledge/documents/x?workspace_id=ws-1", "DELETE")
    assert status == 200 and payload == {"ok": True}
    assert events == ["set ws-1", "handle /api/dataagent/knowledge/documents/x", "reset"]


def test_unexpected_controller_failure_becomes_a_500_and_the_engine_keeps_serving(engine_url, monkeypatch):
    """控制器意外出错：返回 500，工作空间的上下文仍然被恢复，引擎继续处理后面的请求。"""
    from dataswarm.knowledge.service import dispatch

    events = []
    context = dispatch.workspace_context.WorkspaceContext("ws-1", "ws-1", "", "")
    monkeypatch.setattr(dispatch.workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(dispatch.workspace_context, "set_current", lambda workspace_id: "token")
    monkeypatch.setattr(dispatch.workspace_context, "reset", lambda token: events.append("reset"))

    def broken(handler, parsed):
        raise RuntimeError("controller failed api_key=sk-abcdef123456")

    monkeypatch.setattr(dispatch.knowledge_api, "handle_get", broken)
    status, payload = _request(f"{engine_url}/api/dataagent/knowledge/assets?workspace_id=ws-1")
    assert status == 500
    assert payload["error"] == "internal_error"
    assert "sk-abcdef123456" not in json.dumps(payload)  # 出错的原因写进日志，不回给调用方
    assert events == ["reset"]
    # 之后引擎照常处理请求
    status, _ = _request(f"{engine_url}/healthz")
    assert status == 200


def test_methods_the_engine_does_not_serve_are_rejected(engine_url):
    """引擎只提供 GET、POST、DELETE；其他方法得到「不支持」。"""
    status, _ = _request(f"{engine_url}/api/dataagent/workspaces", "PUT", {})
    assert status == 501
    status, payload = _request(f"{engine_url}/api/inspection/runs", "DELETE")
    assert status == 405 and payload["error"] == "method_not_allowed"


def test_missing_workspace_is_reported_as_400(engine_url):
    """需要工作空间却没有提供的请求，由引擎报告原因，不会去读别的请求留下的状态。"""
    status, payload = _request(f"{engine_url}/api/dataagent/knowledge/documents", "POST", {})
    assert status == 400
    assert payload["error"] == "WORKSPACE_CONTEXT_ERROR"


def test_fix_execution_is_not_offered(engine_url, tmp_path):
    """产品对用户的数据库只读：引擎不提供「执行修复」，请求会得到说明。"""
    run_dir = tmp_path / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    status, payload = _request(
        f"{engine_url}/api/inspection/fix/execute",
        "POST",
        {"run_id": "run-1", "confirm_item_uids": ["a"], "plan_path": "p.json"},
    )
    assert status == 403
    assert payload["error"] == "read_only"
    assert "只读" in payload["detail"]


def test_inspection_routes_are_handled_by_the_engine(engine_url):
    status, payload = _request(f"{engine_url}/api/inspection/fix/plan")
    assert status == 400  # 缺少 run_id：请求到达了引擎里巡检的处理代码
    assert payload["error"] == "run_id_required"
