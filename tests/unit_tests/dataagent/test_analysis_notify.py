# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Commit notifications, bounded subscriber queues and the SSE event stream."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import notify, task_store
from dataswarm.knowledge.service.v1.http import sse_frame, write_response
from dataswarm.knowledge.service.v1.request import V1Request, V1Response


def _payload(analysis_id: str = "a", session_id: str = "s", workspace_id: str = "w", revision: int = 1) -> dict:
    return {"analysis_id": analysis_id, "session_id": session_id, "workspace_id": workspace_id, "revision": revision}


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
    with pytest.raises(ValueError), task_store.mutate("push-check") as state:
        state["value"] = "rollback"
        raise ValueError("rollback")
    assert len(publications) == 2
    assert task_store.get("push-check")["value"] == "saved"

    def fail_publish(*_args, **_kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(notify, "publish", fail_publish)
    with task_store.mutate("push-check") as state:
        state["value"] = "still committed"
    assert task_store.get("push-check")["value"] == "still committed"


def test_dispatch_batch_stays_within_workspace_and_session():
    matching = notify.subscribe("w", "s")
    other_session = notify.subscribe("w", "other")
    other_workspace = notify.subscribe("w2", "s")
    try:
        notify._dispatch_batch([_payload()])
        assert matching.wait(0.1) == _payload()
        assert other_session.wait(0.05) is None
        assert other_workspace.wait(0.05) is None
    finally:
        for subscription in (matching, other_session, other_workspace):
            notify.unsubscribe(subscription)


def test_subscription_queue_is_bounded_and_drops_oldest():
    subscription = notify.subscribe("w", "s", max_events=2)
    try:
        for revision in (1, 2, 3):
            subscription.offer(_payload(revision=revision))
        assert subscription.wait(0.1) == _payload(revision=2)
        assert subscription.wait(0.1) == _payload(revision=3)
        assert subscription.wait(0.01) is None
    finally:
        notify.unsubscribe(subscription)


def test_unsubscribe_closes_queue_and_wakes_waiters():
    subscription = notify.subscribe("w", "s")
    notify.unsubscribe(subscription)
    assert subscription.closed is True
    assert subscription.wait(0.01) is None
    notify.unsubscribe(subscription)  # idempotent


def test_publish_reaches_subscriber_with_coalesced_revision():
    subscription = notify.subscribe("w-live", "s-live")
    try:
        notify.publish({"analysis_id": "a-live", "session_id": "s-live", "workspace_id": "w-live", "revision": 1})
        notify.publish({"analysis_id": "a-live", "session_id": "s-live", "workspace_id": "w-live", "revision": 2})
        event = subscription.wait(2.0)
        assert event is not None
        assert event["analysis_id"] == "a-live"
        assert event["revision"] == 2
    finally:
        notify.unsubscribe(subscription)


def test_sse_frame_formats_event_and_json_payload():
    frame = sse_frame("invalidate", {"analysis_id": "a", "revision": 3})
    assert frame == 'event: invalidate\ndata: {"analysis_id":"a","revision":3}\n\n'


class _Writer:
    def __init__(self):
        self.data: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.data.append(data)

    def flush(self) -> None:
        pass


class _Handler:
    def __init__(self):
        self.wfile = _Writer()
        self.headers: dict[str, str] = {}
        self.sent_headers: list[tuple[str, str]] = []
        self.status = 0
        self.close_connection = False
        self.json_response = None
        self.query = {"session_id": "s-1"}

    def _query_arg(self, parsed, key):
        return self.query.get(key)

    def _write_json(self, status, payload):
        self.status = status
        self.json_response = payload

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.sent_headers.append((key, value))

    def end_headers(self):
        pass


def test_sse_route_streams_sync_and_invalidations(monkeypatch):
    from dataswarm.knowledge.service.v1.domains.analysis import stream_analysis_events

    handler = _Handler()
    events = [_payload(session_id="s-1", revision=4)]
    unsubscribed = []
    subscribed = []
    fake_sub = SimpleNamespace(
        closed=False,
        wait=lambda timeout: events.pop(0) if events else setattr(fake_sub, "closed", True) or None,
    )
    monkeypatch.setattr(notify, "subscribe", lambda workspace_id, session_id: subscribed.append(
        (workspace_id, session_id)) or fake_sub)
    monkeypatch.setattr(notify, "unsubscribe", lambda subscription: unsubscribed.append(subscription))
    monkeypatch.setattr(task_store, "list_states", lambda **kwargs: [{"analysis_id": "a-1", "revision": 2}])
    request = V1Request(
        method="GET",
        path="/v1/workspaces/w-1/analyses:events",
        workspace_id="w-1",
        params={"session_id": "s-1"},
    )
    stream = stream_analysis_events(request)
    write_response(handler, V1Response(200, {}, headers={"X-Request-Id": "req-stream"}, stream=stream))
    body = b"".join(handler.wfile.data).decode("utf-8")
    assert handler.status == 200
    assert subscribed == [("w-1", "s-1")]
    assert "event: sync" in body
    sync_line = next(line for line in body.splitlines() if line.startswith("event: sync"))
    assert sync_line == "event: sync"
    sync_payload = json.loads(body[body.index("event: sync") :].split("data: ", 1)[1].split("\n\n", 1)[0])
    assert sync_payload == {
        "session_id": "s-1",
        "workspace_id": "w-1",
        "analyses": [{"analysis_id": "a-1", "revision": 2}],
    }
    assert "event: invalidate" in body
    assert '"revision":4' in body
    assert ("Content-Type", "text/event-stream; charset=utf-8") in handler.sent_headers
    assert ("X-Request-Id", "req-stream") in handler.sent_headers
    assert handler.close_connection is True
    assert unsubscribed == [fake_sub]


def test_sse_route_requires_session_id():
    from dataswarm.knowledge.service.v1 import registry
    from dataswarm.knowledge.service.v1.router import dispatch

    registry.load()
    missing = dispatch(V1Request(method="GET", path="/v1/workspaces/w-1/analyses:events"))
    assert missing.status == 422
    assert missing.body["error"]["code"] == "VALIDATION_FAILED"
    empty = dispatch(V1Request(
        method="GET", path="/v1/workspaces/w-1/analyses:events", query={"session_id": [""]},
    ))
    assert empty.status == 422
    assert empty.body["error"]["code"] == "VALIDATION_FAILED"
