# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-change notices: the Gateway route and the DataSwarm sender."""

from __future__ import annotations

import json
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dataswarm.knowledge.service import gateway_notify
from jiuwenswarm.gateway.channel_manager.web import struct_change_http

TOKEN = "test-token"
HEADERS = {"X-Jiuwen-Struct-Change-Token": TOKEN}
WORKSPACE_CHANGE = {
    "session_id": "owner",
    "kind": "workspace_change",
    "type": "workspace.changed",
    "workspace_id": "bank",
    "action": "select",
}


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr("dataswarm.knowledge.service.internal_auth.get_struct_change_token", lambda: TOKEN)


@pytest.fixture
def channel(token, monkeypatch):
    monkeypatch.setattr(struct_change_http, "_session_exists", lambda session_id: session_id == "owner")
    fake = Mock()
    fake._clients_for_session.return_value = {object(), object()}
    fake.send_session_event = AsyncMock()
    return fake


def _client(channel) -> TestClient:
    app = FastAPI()
    struct_change_http.attach_struct_change_routes(app, channel)
    return TestClient(app, client=("127.0.0.1", 12345))


def test_workspace_change_is_relayed_unchanged_as_struct_change_event(channel):
    response = _client(channel).post(
        struct_change_http.STRUCT_CHANGE_NOTIFY_PATH, json=WORKSPACE_CHANGE, headers=HEADERS
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "delivered": 2}
    channel.send_session_event.assert_awaited_once_with("owner", "chat.struct_change", WORKSPACE_CHANGE)


@pytest.mark.parametrize(
    ("body", "status", "error"),
    [
        ({**WORKSPACE_CHANGE, "kind": "table_change"}, 400, "invalid_kind"),
        ({**WORKSPACE_CHANGE, "session_id": " "}, 400, "session_id_required"),
        ({**WORKSPACE_CHANGE, "session_id": "unknown"}, 404, "session_not_found"),
        (["not", "an", "object"], 400, "invalid_payload"),
    ],
)
def test_invalid_notices_are_rejected(channel, body, status, error):
    response = _client(channel).post(struct_change_http.STRUCT_CHANGE_NOTIFY_PATH, json=body, headers=HEADERS)
    assert (response.status_code, response.json()) == (status, {"error": error})
    channel.send_session_event.assert_not_awaited()


def test_caller_must_be_local_and_hold_the_internal_token(channel):
    app = FastAPI()
    struct_change_http.attach_struct_change_routes(app, channel)
    path = struct_change_http.STRUCT_CHANGE_NOTIFY_PATH
    local = TestClient(app, client=("127.0.0.1", 12345))
    assert local.post(path, json=WORKSPACE_CHANGE).status_code == 401
    assert (
        local.post(path, json=WORKSPACE_CHANGE, headers={**HEADERS, "X-Jiuwen-Struct-Change-Token": "x"}).status_code
        == 401
    )
    assert local.post(path, content=b"x" * (64 * 1024 + 1), headers=HEADERS).status_code == 413
    assert local.post(path, content="invalid", headers=HEADERS).status_code == 400
    outsider = TestClient(app, client=("10.0.0.5", 12345))
    assert outsider.post(path, json=WORKSPACE_CHANGE, headers=HEADERS).status_code == 403
    channel.send_session_event.assert_not_awaited()


def test_failed_delivery_reports_send_failed(channel):
    channel.send_session_event.side_effect = RuntimeError("socket closed")
    response = _client(channel).post(
        struct_change_http.STRUCT_CHANGE_NOTIFY_PATH, json=WORKSPACE_CHANGE, headers=HEADERS
    )
    assert (response.status_code, response.json()) == (500, {"error": "send_failed"})


def test_real_gateway_delivers_workspace_change_to_the_owning_session_only(token, monkeypatch):
    from agent_gateway.channel_manager.base import RobotMessageRouter
    from agent_gateway.channel_manager.web import web_channel_app
    from agent_gateway.channel_manager.web.web_connect import WebChannel, WebChannelConfig

    from jiuwenswarm.extensions.dataswarm_gateway.extension import install_http_routes

    monkeypatch.setattr(web_channel_app, "register_http_routes", web_channel_app.register_http_routes)
    install_http_routes()
    monkeypatch.setattr(struct_change_http, "_session_exists", lambda _: True)
    channel = WebChannel(WebChannelConfig(enabled=True, path="/events"), RobotMessageRouter())
    channel.on_message(lambda _: False)

    async def ping(ws, req_id, params, session_id):
        await channel.send_response(ws, req_id, ok=True, payload={})

    channel.register_method("test.ping", ping)
    app = web_channel_app.build_web_channel_app(channel)
    with TestClient(app, client=("127.0.0.1", 12345)) as client, ExitStack() as stack:
        # The WebSocket handshake starts extensions that hold the install report lock on Windows.
        stack.callback(client.portal.call, channel.stop)
        owner = stack.enter_context(client.websocket_connect("/events?user_id=u1&session_id=owner"))
        other = stack.enter_context(client.websocket_connect("/events?user_id=u1&session_id=other"))
        assert client.post("/internal/analysis/notify", json={}, headers=HEADERS).status_code == 404
        for socket in (owner, other):
            socket.send_json({"type": "req", "id": "ping", "method": "test.ping", "params": {}})
            assert _response(socket, "ping")["ok"]
        response = client.post(struct_change_http.STRUCT_CHANGE_NOTIFY_PATH, json=WORKSPACE_CHANGE, headers=HEADERS)
        assert response.json() == {"ok": True, "delivered": 1}
        assert owner.receive_json() == {"type": "event", "event": "chat.struct_change", "payload": WORKSPACE_CHANGE}
        other.send_json({"type": "req", "id": "after", "method": "test.ping", "params": {}})
        skipped: list[dict] = []
        assert _response(other, "after", skipped)["ok"]
        assert all(item.get("event") != "chat.struct_change" for item in skipped)


def _response(socket, req_id: str, skipped: list | None = None) -> dict:
    for _ in range(10):
        frame = socket.receive_json()
        if frame.get("type") == "res" and frame.get("id") == req_id:
            return frame
        if skipped is not None:
            skipped.append(frame)
    raise AssertionError(f"no response for {req_id}")


@pytest.fixture
def gateway(monkeypatch, token):
    """A local stand-in for the Gateway that records notices and answers like the real route."""
    received: list[tuple[str, str | None, dict]] = []
    reply = {"status": 200, "body": {"ok": True, "delivered": 1}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers.get("X-Jiuwen-Struct-Change-Token"), body))
            data = json.dumps(reply["body"]).encode("utf-8")
            self.send_response(reply["status"])
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for key in ("GATEWAY_URL", "JIUWENSWARM_WEB_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WEB_PORT", str(server.server_port))
    try:
        yield received, reply
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_sender_posts_the_workspace_change_with_the_internal_token(gateway):
    received, _ = gateway
    assert gateway_notify.notify_workspace_change("owner", "bank", action="select") == 1
    assert received == [(gateway_notify.STRUCT_CHANGE_NOTIFY_PATH, TOKEN, WORKSPACE_CHANGE)]


def test_sender_includes_the_workspace_name_when_known(gateway):
    received, _ = gateway
    gateway_notify.notify_workspace_change("owner", "bank", action="create", name="银行")
    assert received[0][2] == {**WORKSPACE_CHANGE, "action": "create", "name": "银行"}


def test_sender_reports_rejection_as_not_delivered(gateway):
    _, reply = gateway
    reply.update(status=404, body={"error": "session_not_found"})
    assert gateway_notify.notify_workspace_change("owner", "bank", action="select") is None


def test_sender_needs_a_local_gateway_address(monkeypatch, token):
    connection = Mock()
    monkeypatch.setattr(gateway_notify.http.client, "HTTPConnection", connection)
    for key in ("GATEWAY_URL", "WEB_PORT", "JIUWENSWARM_WEB_PORT"):
        monkeypatch.delenv(key, raising=False)
    assert gateway_notify.notify_workspace_change("owner", "bank", action="select") is None
    monkeypatch.setenv("GATEWAY_URL", "http://10.0.0.5:30000")
    assert gateway_notify.notify_workspace_change("owner", "bank", action="select") is None
    connection.assert_not_called()


def test_sender_skips_incomplete_notices(monkeypatch, token):
    monkeypatch.setattr(gateway_notify, "_post", Mock(side_effect=AssertionError("must not post")))
    assert gateway_notify.notify_workspace_change("", "bank", action="select") is None
    assert gateway_notify.notify_workspace_change("owner", "", action="select") is None
    assert gateway_notify.notify_workspace_change("owner", "bank", action=" ") is None


def test_unreachable_gateway_is_not_an_error(monkeypatch, token):
    monkeypatch.setenv("GATEWAY_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(gateway_notify, "_TIMEOUT_SECONDS", 0.2)
    assert gateway_notify.notify_workspace_change("owner", "bank", action="select") is None
