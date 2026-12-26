# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HTTP 层和 ``/v1`` 分发之间的适配。

只做翻译：把 ``http.server`` 的请求读成 :class:`V1Request`，把 :class:`V1Response` 写回连接。
身份、校验、幂等和 envelope 都在 :mod:`router` 里，这里不重复任何判断。
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..handler_base import json_safe
from .errors import INVALID_CONTENT_LENGTH, PAYLOAD_TOO_LARGE, ApiError
from .request import LOCAL_PRINCIPAL, V1Request, V1Response, new_request_id
from .router import ABSOLUTE_MAX_BODY_BYTES, dispatch, error_response

logger = logging.getLogger(__name__)

#: ``/v1`` 接受的请求方法
METHODS = ("GET", "POST", "PATCH", "PUT", "DELETE")

_DISCONNECTED = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


def is_route(path: str) -> bool:
    """Return whether ``path`` belongs to the formal ``/v1`` API."""
    return path == "/v1" or path.startswith("/v1/")


def build_request(handler: Any, method: str, raw_body: bytes = b"") -> V1Request:
    """Read one HTTP request into a :class:`V1Request` (the body must already have been read).

    Args:
        handler: The ``BaseHTTPRequestHandler`` serving the connection.
        method: The request method, upper-case.
        raw_body: The request body that was read from the connection.
    """
    split = urlsplit(handler.path)
    headers: dict[str, str] = {}
    for key, value in handler.headers.items():
        # 同名请求头出现多次时不悄悄合并：拼在一起，交给按请求头做安全判断的接口去拒绝
        name, item = str(key).lower(), str(value)
        headers[name] = f"{headers[name]}, {item}" if name in headers else item
    address = getattr(handler, "client_address", None) or ("",)
    server = getattr(getattr(handler, "server", None), "server_address", None)
    return V1Request(
        method=method,
        path=split.path,
        query=dict(parse_qs(split.query, keep_blank_values=True)),
        headers=headers,
        raw_body=raw_body,
        principal=LOCAL_PRINCIPAL,
        request_id=new_request_id(),
        client_address=str(address[0]) or "",
        local_port=int(server[1]) if isinstance(server, tuple) and len(server) > 1 else 0,
    )


def sse_frame(event: str, payload: dict[str, Any]) -> str:
    """Serialize one Server-Sent Event frame.

    Args:
        event: Event name the browser listens for.
        payload: JSON-serializable event data.
    """
    data = json.dumps(payload, ensure_ascii=False, default=json_safe, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n"


def write_event_stream(handler: Any, response: V1Response) -> None:
    """Write an SSE response until the stream ends or the client disconnects.

    Args:
        handler: The request handler.
        response: The response carrying ``stream``.
    """
    handler.send_response(response.status)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "keep-alive")
    handler.send_header("X-Accel-Buffering", "no")
    for key, value in response.headers.items():
        handler.send_header(key, value)
    handler.end_headers()
    try:
        for frame in response.stream.frames:
            chunk = ": ping\n\n" if frame is None else sse_frame(frame[0], frame[1])
            handler.wfile.write(chunk.encode("utf-8"))
            handler.wfile.flush()
    except _DISCONNECTED:
        pass
    finally:
        response.stream.close()
        handler.close_connection = True


def write_response(handler: Any, response: V1Response) -> None:
    """Write ``response`` back on the connection.

    Args:
        handler: The request handler.
        response: The response to write.
    """
    if response.stream is not None:
        write_event_stream(handler, response)
        return
    data = json.dumps(response.body, ensure_ascii=False, default=json_safe).encode("utf-8")
    handler.send_response(response.status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Request-Id", str(response.body.get("request_id", "")))
    for key, value in response.headers.items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(data)


def content_length(handler: Any) -> int:
    """Return the declared body length of the request.

    Raises:
        ApiError: ``INVALID_CONTENT_LENGTH`` when the header is not a non-negative integer.
    """
    raw = str(handler.headers.get("Content-Length") or "0").strip()
    try:
        length = int(raw)
    except ValueError as exc:
        raise ApiError(INVALID_CONTENT_LENGTH.code) from exc
    if length < 0:
        raise ApiError(INVALID_CONTENT_LENGTH.code)
    return length


def handle(handler: Any, method: str) -> None:
    """Serve an HTTP request that addresses the ``/v1`` API.

    Args:
        handler: The ``BaseHTTPRequestHandler`` serving the connection.
        method: The request method, upper-case.
    """
    request = V1Request(method=method, path=str(getattr(handler, "path", "")))
    try:
        length = content_length(handler)
        if length > ABSOLUTE_MAX_BODY_BYTES:
            # 不读取请求体：连接上还留着未读的字节，只能关闭
            handler.close_connection = True
            raise ApiError(
                PAYLOAD_TOO_LARGE.code,
                f"请求体超过上限（{ABSOLUTE_MAX_BODY_BYTES} 字节）",
                {"limit_bytes": ABSOLUTE_MAX_BODY_BYTES},
            )
        request = build_request(handler, method, handler.rfile.read(length) if length else b"")
        response = dispatch(request)
    except _DISCONNECTED:
        handler.close_connection = True
        return
    except ApiError as error:
        response = error_response(request, error)
    write_response(handler, response)


__all__ = ["METHODS", "build_request", "content_length", "handle", "is_route", "write_response"]
