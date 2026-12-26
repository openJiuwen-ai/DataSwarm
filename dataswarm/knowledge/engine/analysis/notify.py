# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Coalesced, best-effort analysis invalidation for in-process SSE subscribers."""

from __future__ import annotations

import logging
from collections import deque
from threading import Condition, Lock, Thread
from time import monotonic
from typing import Any

logger = logging.getLogger(__name__)
_condition = Condition()
_pending: dict[tuple[str, str, str], dict[str, Any]] = {}
_started = False

_subscribers_lock = Lock()
_subscribers: dict[int, AnalysisSubscription] = {}
_next_subscriber_id = 0


class AnalysisSubscription:
    """One bounded event queue for a workspace/session subscriber."""

    def __init__(self, workspace_id: str, session_id: str, *, max_events: int = 32) -> None:
        self.workspace_id = workspace_id
        self.session_id = session_id
        self._max_events = max(1, int(max_events))
        self._condition = Condition()
        self._events: deque[dict[str, Any]] = deque()
        self._closed = False

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def offer(self, payload: dict[str, Any]) -> None:
        """Queue one event, dropping the oldest when the consumer falls behind."""
        with self._condition:
            if self._closed:
                return
            while len(self._events) >= self._max_events:
                self._events.popleft()
            self._events.append(dict(payload))
            self._condition.notify()

    def wait(self, timeout: float) -> dict[str, Any] | None:
        """Return the next event, or None when the timeout elapsed or the queue closed."""
        with self._condition:
            if not self._events and not self._closed:
                self._condition.wait(timeout=timeout)
            if self._events:
                return self._events.popleft()
            return None

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


def subscribe(workspace_id: str, session_id: str, *, max_events: int = 32) -> AnalysisSubscription:
    """Register a bounded invalidation queue for one workspace/session pair."""
    global _next_subscriber_id
    subscription = AnalysisSubscription(workspace_id, session_id, max_events=max_events)
    with _subscribers_lock:
        _next_subscriber_id += 1
        _subscribers[_next_subscriber_id] = subscription
    return subscription


def unsubscribe(subscription: AnalysisSubscription | None) -> None:
    """Remove and close a subscription; safe to call more than once."""
    if subscription is None:
        return
    with _subscribers_lock:
        for key, current in list(_subscribers.items()):
            if current is subscription:
                _subscribers.pop(key, None)
    subscription.close()


def publish(state: dict[str, Any], owner_session_id: str = "") -> None:
    """Enqueue identifiers only; never hold a database lock while doing IO."""
    global _started
    session_id = owner_session_id or str(state.get("session_id") or "")
    workspace_id = str(state.get("workspace_id") or "")
    analysis_id = str(state.get("analysis_id") or "")
    if not session_id or not workspace_id or not analysis_id:
        return
    payload = {
        "session_id": session_id,
        "workspace_id": workspace_id,
        "analysis_id": analysis_id,
        "revision": int(state.get("revision", 0)),
    }
    with _condition:
        key = (session_id, workspace_id, analysis_id)
        previous = _pending.get(key)
        if previous is None or previous["revision"] <= payload["revision"]:
            _pending[key] = payload
        if len(_pending) > 128:
            _pending.pop(next(iter(_pending)))
        if not _started:
            _started = True
            Thread(target=_deliver, name="analysis-notify", daemon=True).start()
        _condition.notify()


def _dispatch_batch(batch: list[dict[str, Any]]) -> None:
    """Send one coalesced batch to matching subscribers without blocking the publisher."""
    with _subscribers_lock:
        targets = list(_subscribers.values())
    for payload in batch:
        for subscription in targets:
            if subscription.workspace_id != payload["workspace_id"] or subscription.session_id != payload["session_id"]:
                continue
            try:
                subscription.offer(payload)
            except Exception:
                logger.debug("analysis subscriber delivery failed", exc_info=True)


def _deliver() -> None:
    while True:
        with _condition:
            _condition.wait_for(lambda: bool(_pending))
            # Combine bursts of mutations into a single invalidation per analysis.
            deadline = monotonic() + 0.08
            while (remaining := deadline - monotonic()) > 0:
                _condition.wait(timeout=remaining)
            batch = list(_pending.values())
            _pending.clear()
        _dispatch_batch(batch)
