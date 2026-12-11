# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Coalesced, best-effort analysis invalidation after state commits."""

from __future__ import annotations

import http.client
import json
import logging
import os
from threading import Condition, Thread
from time import monotonic
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)
NOTIFY_PATH = "/internal/analysis/notify"
_condition = Condition()
_pending: dict[tuple[str, str, str], dict[str, Any]] = {}
_started = False


def publish(state: dict[str, Any], owner_session_id: str = "") -> None:
    """Enqueue identifiers only; never hold a database lock while doing network IO."""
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
        for payload in batch:
            try:
                send(payload)
            except Exception:
                logger.debug("analysis notification unavailable; saved state retained", exc_info=True)


def send(payload: dict[str, Any]) -> bool:
    """Relay a bounded invalidation to the authenticated Gateway loopback endpoint."""
    from dataswarm.knowledge.service.internal_auth import get_struct_change_token

    parsed = urlparse(resolve_notify_url())
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return False
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=0.5)
    try:
        connection.request(
            "POST",
            parsed.path or NOTIFY_PATH,
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Jiuwen-Struct-Change-Token": get_struct_change_token()},
        )
        response = connection.getresponse()
        response.read()
        return 200 <= response.status < 300
    finally:
        connection.close()


def resolve_notify_url() -> str:
    """Address of the gateway endpoint that relays analysis updates to the session UI.

    The gateway address comes from the environment only: ``ANALYSIS_NOTIFY_URL`` for the full
    URL, ``GATEWAY_URL`` for the gateway base, or the gateway port in ``WEB_PORT`` /
    ``JIUWENSWARM_WEB_PORT``. None of them set means no notification is sent.
    """
    explicit = os.environ.get("ANALYSIS_NOTIFY_URL", "").strip()
    if explicit:
        return explicit
    gateway = os.environ.get("GATEWAY_URL", "").strip()
    if not gateway:
        port = (os.environ.get("WEB_PORT") or os.environ.get("JIUWENSWARM_WEB_PORT") or "").strip()
        gateway = f"http://127.0.0.1:{port}" if port else ""
    return gateway.rstrip("/") + NOTIFY_PATH if gateway else ""
