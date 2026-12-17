# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Commit notifications, production port resolution and authenticated WS relay."""

from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dataswarm.knowledge.engine.analysis import notify, task_store
from jiuwenswarm.gateway.channel_manager.web import analysis_http


@pytest.mark.parametrize(
    "env,expected",
    [
        # 没有任何配置时不推算网关端口，也就不发通知
        ({}, ""),
        ({"WEB_PORT": "27123"}, "http://127.0.0.1:27123/internal/analysis/notify"),
        ({"JIUWENSWARM_WEB_PORT": "31234"}, "http://127.0.0.1:31234/internal/analysis/notify"),
        (
            {"WEB_PORT": "27123", "JIUWENSWARM_WEB_PORT": "31234"},
            "http://127.0.0.1:27123/internal/analysis/notify",
        ),
        (
            {"WEB_PORT": "27123", "GATEWAY_URL": "http://localhost:28123"},
            "http://localhost:28123/internal/analysis/notify",
        ),
        ({"ANALYSIS_NOTIFY_URL": "http://127.0.0.1:29123/custom"}, "http://127.0.0.1:29123/custom"),
    ],
)
def test_notification_uses_production_instance_config(monkeypatch, env, expected):
    for key in ("WEB_PORT", "JIUWENSWARM_WEB_PORT", "GATEWAY_URL", "ANALYSIS_NOTIFY_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert notify.resolve_notify_url() == expected


def test_no_notification_without_a_configured_gateway(monkeypatch):
    """没有配置网关地址时不发通知，也不尝试连接；分析结果照常保存。"""
    for key in ("WEB_PORT", "JIUWENSWARM_WEB_PORT", "GATEWAY_URL", "ANALYSIS_NOTIFY_URL"):
        monkeypatch.delenv(key, raising=False)
    connection = Mock()
    monkeypatch.setattr(notify.http.client, "HTTPConnection", connection)
    assert notify.send({"analysis_id": "a", "session_id": "s", "workspace_id": "w", "revision": 1}) is False
    connection.assert_not_called()


def test_only_committed_changes_publish_and_notification_failure_does_not_undo_commit(monkeypatch, semantic_db):
    monkeypatch.setattr(task_store, "_ensure", lambda: None)
    publications = []

    def published(state, owner):
        # This separate connection can already read the committed revision.
        publications.append((task_store.get(state["analysis_id"])["revision"], owner))

    monkeypatch.setattr(notify, "publish", published)
    task_store.create({"analysis_id": "push-check", "workspace_id": "default", "revision": 0}, "owner")
    with task_store.mutate("push-check") as state:
        state["value"] = "saved"
    assert publications == [(0, "owner"), (1, "owner")]
    with pytest.raises(ValueError):
        with task_store.mutate("push-check") as state:
            state["value"] = "rollback"
            raise ValueError("rollback")
    assert len(publications) == 2
    assert task_store.get("push-check")["value"] == "saved"
    monkeypatch.setattr(notify, "publish", Mock(side_effect=OSError("unavailable")))
    with task_store.mutate("push-check") as state:
        state["value"] = "still committed"
    assert task_store.get("push-check")["value"] == "still committed"


def test_gateway_relay_validates_origin_token_and_sends_only_identifiers(monkeypatch):
    monkeypatch.setattr("dataswarm.knowledge.service.internal_auth.get_struct_change_token", lambda: "test-token")
    monkeypatch.setattr(analysis_http, "_session_exists", lambda _: True)
    channel = Mock()
    channel._clients_for_session.return_value = {object()}
    channel.send_session_event = AsyncMock()
    app = FastAPI()
    analysis_http.attach_analysis_routes(app, channel)
    client = TestClient(app, client=("127.0.0.1", 12345))
    payload = {"session_id": "owner", "workspace_id": "space", "analysis_id": "a", "revision": 4}
    headers = {"X-Jiuwen-Struct-Change-Token": "test-token"}
    assert client.post(analysis_http.NOTIFY_PATH, json=payload).status_code == 401
    response = client.post(analysis_http.NOTIFY_PATH, json={**payload, "secret": "excluded"}, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "delivered": 1}
    channel.send_session_event.assert_awaited_once_with("owner", "chat.analysis_updated", payload)
    assert client.post(analysis_http.NOTIFY_PATH, json={**payload, "revision": -1}, headers=headers).status_code == 400
    assert client.post(analysis_http.NOTIFY_PATH, content="invalid", headers=headers).status_code == 400
    outsider = TestClient(app, client=("10.0.0.5", 12345))
    assert outsider.post(analysis_http.NOTIFY_PATH, json=payload, headers=headers).status_code == 403


def test_publish_coalesces_revisions_without_business_payload(monkeypatch):
    monkeypatch.setattr(notify, "_pending", {})
    monkeypatch.setattr(notify, "_started", True)
    for revision in (1, 3, 2):
        notify.publish(
            {
                "analysis_id": "a",
                "session_id": "s",
                "workspace_id": "w",
                "revision": revision,
                "tasks": {"private": "not transmitted"},
            }
        )
    assert list(notify._pending.values()) == [
        {"analysis_id": "a", "session_id": "s", "workspace_id": "w", "revision": 3}
    ]


def test_notification_http_transport_works_on_an_arbitrary_production_port(monkeypatch):
    import json
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(
                (
                    self.path,
                    self.headers.get("X-Jiuwen-Struct-Change-Token"),
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.delenv("ANALYSIS_NOTIFY_URL", raising=False)
    monkeypatch.delenv("GATEWAY_URL", raising=False)
    monkeypatch.setenv("WEB_PORT", str(server.server_port))
    monkeypatch.setattr("dataswarm.knowledge.service.internal_auth.get_struct_change_token", lambda: "test-token")
    payload = {"analysis_id": "a", "session_id": "s", "workspace_id": "w", "revision": 5}
    try:
        assert notify.send(payload)
        assert received == [(notify.NOTIFY_PATH, "test-token", payload)]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_gateway_websocket_receives_notification_only_for_owning_session(monkeypatch):
    """The route is mounted the way the Gateway mounts it: through the extension's route wrapper."""
    from contextlib import ExitStack

    from agent_gateway.channel_manager.base import RobotMessageRouter
    from agent_gateway.channel_manager.web import web_channel_app
    from agent_gateway.channel_manager.web.web_connect import WebChannel, WebChannelConfig
    from agent_gateway.extensions_v2.assembly import get_gateway_assembly, shutdown_gateway_extensions

    from jiuwenswarm.extensions.dataswarm_gateway.extension import install_http_routes

    # Restore the Gateway's own register_http_routes after the test.
    monkeypatch.setattr(web_channel_app, "register_http_routes", web_channel_app.register_http_routes)
    install_http_routes()
    install_http_routes()  # idempotent: the routes are attached once
    monkeypatch.setattr("dataswarm.knowledge.service.internal_auth.get_struct_change_token", lambda: "test-token")
    monkeypatch.setattr(analysis_http, "_session_exists", lambda _: True)
    channel = WebChannel(WebChannelConfig(enabled=True, path="/production-events"), RobotMessageRouter())
    channel.on_message(lambda _: False)

    async def ping(ws, req_id, params, session_id):
        await channel.send_response(ws, req_id, ok=True, payload={"session_id": session_id})

    channel.register_method("test.ping", ping)
    app = web_channel_app.build_web_channel_app(channel)
    assert [getattr(route, "path", None) for route in app.routes].count(analysis_http.NOTIFY_PATH) == 1
    owns_extensions = get_gateway_assembly() is None
    with TestClient(app, client=("127.0.0.1", 12345)) as client, ExitStack() as cleanup:
        if owns_extensions:
            # A direct TestClient bypasses WebChannel.stop(), which normally releases the install lock.
            cleanup.callback(client.portal.call, shutdown_gateway_extensions)
        with client.websocket_connect("/production-events?user_id=u1&session_id=owner") as owner:
            with client.websocket_connect("/production-events?user_id=u1&session_id=other") as other:
                for socket in (owner, other):
                    socket.send_json({"type": "req", "id": "ping", "method": "test.ping", "params": {}})
                    assert _response(socket, "ping")["ok"]
                payload = {"session_id": "owner", "workspace_id": "space", "analysis_id": "a", "revision": 7}
                response = client.post(
                    analysis_http.NOTIFY_PATH, json=payload, headers={"X-Jiuwen-Struct-Change-Token": "test-token"}
                )
                assert response.json() == {"ok": True, "delivered": 1}
                frame = owner.receive_json()
                assert frame == {"type": "event", "event": "chat.analysis_updated", "payload": payload}
                # The other session sees its own response and never the analysis event.
                other.send_json({"type": "req", "id": "after", "method": "test.ping", "params": {}})
                skipped: list[dict] = []
                assert _response(other, "after", skipped)["ok"]
                assert all(item.get("event") != "chat.analysis_updated" for item in skipped)


def _response(socket, req_id: str, skipped: list | None = None) -> dict:
    """Read frames until the response to ``req_id``; protocol events such as client.declarations are skipped."""
    for _ in range(10):
        frame = socket.receive_json()
        if frame.get("type") == "res" and frame.get("id") == req_id:
            return frame
        if skipped is not None:
            skipped.append(frame)
    raise AssertionError(f"no response for {req_id}")
