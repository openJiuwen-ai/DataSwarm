# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""WebSocket client for the Gateway web-channel protocol, for backend services.

Backend services (for example inspection runs) use it to create chat sessions,
send messages and collect the agent's reply over one shared connection.

Protocol:
    - handshake ``ws://<gateway>/ws?user_id=<id>``; the connection is ready on
      the first ``connection.ack`` event;
    - request ``{"type": "req", "id", "method", "params"}`` answered by
      ``{"type": "res", "id", "ok", "payload", "error", "code"}``;
    - events ``{"type": "event", "event", "payload"}``; stream events carry
      ``payload.session_id``.

Connection handling:
    - ``connect()`` is idempotent and shared by concurrent callers;
    - every request has a timeout; a lost connection fails the requests still
      waiting with :class:`GatewayDisconnectedError` (safe to retry);
    - after an unexpected close the client reconnects with backoff
      (1 s doubling to 16 s for five attempts, then every 2 s) until ``close()``.

Authentication: the client identifies itself with ``user_id``. Deployments
that guard the handshake pass the credential as extra headers, for example
``Authorization``; ``from_environment`` reads it from
``JIUWENSWARM_GATEWAY_AUTHORIZATION``.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Self
from urllib.parse import urlencode, urlparse, urlunparse

logger = logging.getLogger(__name__)

READY_EVENT = "connection.ack"
DEFAULT_WS_PATH = "/ws"
DEFAULT_USER_ID = "dataswarm-service"
_AUTHORIZATION_ENV = "JIUWENSWARM_GATEWAY_AUTHORIZATION"
_WS_PATH_ENV = "JIUWENSWARM_GATEWAY_WS_PATH"


def gateway_base_url() -> str:
    """Base URL of the local Gateway WebChannel, or ``""`` when no address is configured."""
    gateway = os.environ.get("GATEWAY_URL", "").strip()
    if gateway:
        return gateway.rstrip("/")
    port = (os.environ.get("WEB_PORT") or os.environ.get("JIUWENSWARM_WEB_PORT") or "").strip()
    return f"http://127.0.0.1:{port}" if port else ""

EventHandler = Callable[[dict[str, Any]], None]


class GatewayError(Exception):
    """A request the Gateway rejected or could not answer."""

    def __init__(self, message: str, *, code: str = "", retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class GatewayDisconnectedError(GatewayError):
    """The connection closed before the answer arrived; the call may be retried."""

    def __init__(self, message: str = "gateway connection closed") -> None:
        super().__init__(message, code="WS_DISCONNECTED", retryable=True)


class GatewayTimeoutError(GatewayError):
    """No answer within the timeout."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="TIMEOUT", retryable=True)


def reconnect_delay(attempt: int) -> float:
    """Seconds to wait before reconnect attempt ``attempt`` (1-based)."""
    return min(2.0 ** (attempt - 1), 30.0) if attempt <= 5 else 2.0


@dataclass
class ChatOutcome:
    """Result of one ``chat.send`` turn.

    ``status`` is ``final`` (the agent answered), ``error`` (the turn failed)
    or ``timeout`` (no final answer in time). ``events`` lists the names of the
    last 40 events received for the session, for diagnostics.
    """

    status: str
    session_id: str
    final: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    deltas: int = 0
    events: list[str] = field(default_factory=list)

    @property
    def content(self) -> str:
        return str((self.final or {}).get("content") or "")


class GatewayWsClient:
    """One shared Gateway connection with request correlation and reconnect."""

    def __init__(
        self,
        url: str,
        *,
        user_id: str = DEFAULT_USER_ID,
        headers: Mapping[str, str] | None = None,
        request_timeout: float = 15.0,
        connect_timeout: float = 15.0,
        reconnect: bool = True,
    ) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"ws", "wss"}:
            raise ValueError(f"gateway url must use ws:// or wss://: {url}")
        query = urlencode({"user_id": user_id})
        self._url = urlunparse(parsed._replace(query=f"{parsed.query}&{query}" if parsed.query else query))
        self._headers = dict(headers or {})
        self._request_timeout = request_timeout
        self._connect_timeout = connect_timeout
        self._reconnect = reconnect
        self._state = "idle"
        self._ws: Any = None
        self._ready = asyncio.Event()
        self._connect_task: asyncio.Task | None = None
        self._reader: asyncio.Task | None = None
        self._send_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future] = {}
        self._handlers: dict[str, set[EventHandler]] = {}
        self._sequence = itertools.count(1)
        self._prefix = uuid.uuid4().hex[:8]
        self._attempts = 0

    @classmethod
    def from_environment(cls, *, user_id: str = DEFAULT_USER_ID, **kwargs: Any) -> GatewayWsClient:
        """Client for the local Gateway configured in the environment.

        Raises:
            GatewayError: no Gateway address is configured.
        """
        base = gateway_base_url()
        if not base:
            raise GatewayError("gateway address not configured", code="NOT_CONFIGURED")
        parsed = urlparse(base)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        path = os.environ.get(_WS_PATH_ENV, "").strip() or DEFAULT_WS_PATH
        headers = dict(kwargs.pop("headers", None) or {})
        authorization = os.environ.get(_AUTHORIZATION_ENV, "").strip()
        if authorization and "Authorization" not in headers:
            headers["Authorization"] = authorization
        url = urlunparse((scheme, parsed.netloc, path, "", "", ""))
        return cls(url, user_id=user_id, headers=headers, **kwargs)

    @property
    def state(self) -> str:
        """``idle``, ``connecting``, ``ready``, ``reconnecting`` or ``closed``."""
        return self._state

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def connect(self) -> None:
        """Open the connection and wait for ``connection.ack``; returns at once when ready."""
        if self._state == "closed":
            raise GatewayError("client closed", code="CLOSED")
        if self._ready.is_set():
            return
        if self._connect_task is None or self._connect_task.done():
            self._connect_task = asyncio.create_task(self._open())
        try:
            await asyncio.wait_for(asyncio.shield(self._connect_task), self._connect_timeout)
        except TimeoutError:
            raise GatewayTimeoutError(f"gateway not ready within {self._connect_timeout}s") from None
        except GatewayError:
            raise
        except Exception as exc:
            if self._state == "connecting":
                self._state = "idle"
            raise GatewayDisconnectedError(f"gateway unreachable: {exc}") from exc

    async def _open(self) -> None:
        from websockets.asyncio.client import connect

        self._state = "reconnecting" if self._attempts else "connecting"
        ws = await connect(self._url, additional_headers=self._headers, max_size=8 * 2**20, open_timeout=None)
        try:
            while True:
                frame = _decode(await ws.recv())
                if frame is None:
                    continue
                if frame.get("type") == "event" and frame.get("event") == READY_EVENT:
                    break
                self._dispatch(frame)
        except BaseException:
            await ws.close()
            raise
        self._ws = ws
        self._attempts = 0
        self._state = "ready"
        self._ready.set()
        self._reader = asyncio.create_task(self._read(ws))

    async def _read(self, ws: Any) -> None:
        try:
            async for raw in ws:
                frame = _decode(raw)
                if frame is not None:
                    self._dispatch(frame)
        except Exception:
            logger.debug("[gateway-client] connection lost", exc_info=True)
        finally:
            self._connection_lost(ws)

    def _connection_lost(self, ws: Any) -> None:
        if self._ws is not ws:
            return
        self._ws = None
        self._ready.clear()
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(GatewayDisconnectedError())
        if self._state == "closed":
            return
        if not self._reconnect:
            self._state = "idle"
            return
        self._state = "reconnecting"
        self._connect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        while self._state != "closed":
            self._attempts += 1
            await asyncio.sleep(reconnect_delay(self._attempts))
            try:
                await self._open()
                logger.info("[gateway-client] reconnected: %s", self._url)
                return
            except asyncio.CancelledError:
                raise
            except Exception:  # keep retrying until the Gateway is back or the client is closed
                logger.info("[gateway-client] reconnect attempt %d failed", self._attempts, exc_info=True)

    def _dispatch(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "res":
            future = self._pending.pop(str(frame.get("id")), None)
            if future is None or future.done():
                return
            if frame.get("ok"):
                future.set_result(frame.get("payload") or {})
            else:
                code = str(frame.get("code") or "")
                future.set_exception(GatewayError(str(frame.get("error") or "request failed"), code=code))
        elif kind == "event":
            for handler in list(self._handlers.get(str(frame.get("event")), ())) + list(self._handlers.get("*", ())):
                try:
                    handler(frame)
                except Exception:
                    logger.warning("[gateway-client] event handler failed: %s", frame.get("event"), exc_info=True)

    def on(self, event: str, handler: EventHandler) -> Callable[[], None]:
        """Call ``handler(frame)`` for each ``event`` frame (``"*"`` for all); returns the unsubscribe."""
        self._handlers.setdefault(event, set()).add(handler)

        def off() -> None:
            handlers = self._handlers.get(event)
            if handlers is not None:
                handlers.discard(handler)
                if not handlers:
                    self._handlers.pop(event, None)

        return off

    async def request(
        self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float | None = None
    ) -> Any:
        """Send one request and return the response payload.

        Raises:
            GatewayError: the Gateway answered ``ok: false``.
            GatewayTimeoutError: no answer within ``timeout`` seconds.
            GatewayDisconnectedError: the connection closed first.
        """
        await self.connect()
        request_id = f"ds-{self._prefix}-{next(self._sequence)}"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        frame = {"type": "req", "id": request_id, "method": method, "params": dict(params or {})}
        limit = self._request_timeout if timeout is None else timeout
        try:
            async with self._send_lock:
                ws = self._ws
                if ws is None:
                    raise GatewayDisconnectedError()
                await ws.send(json.dumps(frame, ensure_ascii=False))
            return await asyncio.wait_for(future, limit)
        except TimeoutError:
            raise GatewayTimeoutError(f"{method} not answered within {limit}s") from None
        except GatewayError:
            raise
        except Exception as exc:
            raise GatewayDisconnectedError(f"{method} not sent: {exc}") from exc
        finally:
            self._pending.pop(request_id, None)

    async def create_session(self, params: Mapping[str, Any] | None = None, *, timeout: float = 60.0) -> str:
        """Create a chat session and return its id."""
        payload = await self.request("session.create", params, timeout=timeout)
        session_id = str((payload or {}).get("session_id") or "")
        if not session_id:
            raise GatewayError("session.create returned no session_id", code="BAD_RESPONSE")
        return session_id

    async def run_chat(
        self,
        session_id: str,
        content: str,
        *,
        mode: str = "agent",
        workspace_id: str = "",
        timeout: float = 300.0,
        extra_params: Mapping[str, Any] | None = None,
    ) -> ChatOutcome:
        """Send one message to ``session_id`` and wait for the agent's final answer or error.

        Only events whose ``payload.session_id`` equals ``session_id`` count, so
        several chats can run on one connection at the same time.
        """
        outcome = ChatOutcome(status="timeout", session_id=session_id)
        done = asyncio.get_running_loop().create_future()

        def mine(frame: dict[str, Any]) -> dict[str, Any] | None:
            payload = frame.get("payload")
            return payload if isinstance(payload, dict) and payload.get("session_id") == session_id else None

        def on_event(frame: dict[str, Any]) -> None:
            payload = mine(frame)
            if payload is None:
                return
            event = str(frame.get("event"))
            outcome.events = [*outcome.events[-39:], event]
            if event == "chat.delta":
                outcome.deltas += 1
            elif event in {"chat.final", "chat.error"} and not done.done():
                done.set_result((event, payload))

        unsubscribe = [self.on("*", on_event)]
        try:
            params: dict[str, Any] = {"session_id": session_id, "content": content, "mode": mode}
            if workspace_id:
                params["workspace_id"] = workspace_id
            params.update(extra_params or {})
            await self.request("chat.send", params)
            with contextlib.suppress(TimeoutError):
                event, payload = await asyncio.wait_for(_until_disconnect(self, done), timeout)
                outcome.status = "final" if event == "chat.final" else "error"
                if event == "chat.final":
                    outcome.final = payload
                else:
                    outcome.error = payload
        finally:
            for off in unsubscribe:
                off()
        return outcome

    async def close(self) -> None:
        """Close the connection and stop reconnecting."""
        self._state = "closed"
        self._ready.clear()
        for task in (self._connect_task, self._reader):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        ws, self._ws = self._ws, None
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(GatewayDisconnectedError("client closed"))
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()


async def _until_disconnect(client: GatewayWsClient, done: asyncio.Future) -> tuple[str, dict[str, Any]]:
    """Wait for ``done``; raise :class:`GatewayDisconnectedError` if the connection drops first.

    Stream events are delivered to the connection that sent the request, so a
    reply cannot be collected after a reconnect.
    """
    while not done.done():
        if not client._ready.is_set():
            raise GatewayDisconnectedError("connection closed while waiting for the reply")
        await asyncio.wait({done}, timeout=0.2)
    return done.result()


def _decode(raw: Any) -> dict[str, Any] | None:
    try:
        frame = json.loads(raw)
    except (TypeError, ValueError):
        logger.debug("[gateway-client] ignored non-JSON frame")
        return None
    return frame if isinstance(frame, dict) else None


__all__ = [
    "ChatOutcome",
    "GatewayDisconnectedError",
    "GatewayError",
    "GatewayTimeoutError",
    "GatewayWsClient",
    "reconnect_delay",
]
