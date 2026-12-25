# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一的知识引擎客户端：DataSwarm 里需要调用引擎的代码都经这里走正式的 ``/v1`` 接口。

这个文件只依赖标准库，也不引用引擎的业务代码，AgentServer 侧的适配代码可以直接使用。
调用方只和 :class:`KnowledgeEngineClient` 打交道，不自己拼地址、解析 envelope 或者判断状态码：

- 成功时直接拿到 envelope 里的 ``data``；
- 失败时抛出 :class:`EngineError`，带着稳定的错误码、HTTP 状态、能否重试和请求编号；
- 引擎连不上时抛出 :class:`EngineUnavailable`。

怎么连到引擎由 transport 决定。本机和企业远程都用 :class:`HttpTransport`：个人版本机连回环地址，
企业远程连引擎服务并带上工作负载身份和执行授权。两种部署调用的是同一套接口。
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

#: 个人版本机上知识引擎的默认地址
DEFAULT_BASE_URL = "http://127.0.0.1:30003"
#: 单次请求的默认超时（秒）
DEFAULT_TIMEOUT_SECONDS = 30.0

AUTHORIZATION_HEADER = "Authorization"
IDEMPOTENCY_HEADER = "Idempotency-Key"
TRACE_HEADER = "X-Trace-Id"

Query = Mapping[str, str | int | bool | None | list[str]]
Reply = tuple[int, dict[str, Any], Mapping[str, str]]

#: 连接阶段的这些失败说明请求可能根本没有到达引擎
_CONNECTION_FAILURES = (OSError, http.client.HTTPException, socket.timeout)


class EngineError(Exception):
    """引擎按契约拒绝了请求，或者处理失败。

    Attributes:
        status: HTTP 状态码。
        code: 稳定错误码；不要依赖 ``message`` 的文字来判断是哪种失败。
        message: 给调用方看的说明。
        retryable: 原样重试是否有意义。
        details: 调用方可见的补充信息，例如校验失败的字段。
        request_id: 这次请求的编号，排查问题时提供给维护者。
        trace_id: 链路编号。
        operation: 请求的方法和路径，便于定位是哪一次调用。
    """

    def __init__(self, status: int, code: str, message: str, *, retryable: bool = False,
                 details: dict[str, Any] | None = None, request_id: str = "", trace_id: str = "",
                 operation: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = dict(details or {})
        self.request_id = request_id
        self.trace_id = trace_id
        self.operation = operation


class EngineUnavailable(Exception):
    """连不上引擎，或者引擎没有在规定时间内回答；请求可能根本没有被执行。"""


class Transport:
    """把一次请求送到引擎，带回状态码、响应体和响应头。"""

    def send(self, method: str, target: str, body: bytes | None, headers: Mapping[str, str]) -> Reply:
        """Deliver one request.

        Args:
            method: HTTP method, upper-case.
            target: Path with its query string, for example ``/v1/workspaces?page_size=50``.
            body: Encoded request body, or ``None`` for a request without one.
            headers: Request headers, including ``Content-Type`` when there is a body.

        Returns:
            The status code, the decoded JSON object and the response headers (names in lower case).
        """
        raise NotImplementedError


def decode_reply(raw: bytes) -> dict[str, Any]:
    """Return the JSON object in ``raw``, or ``{}`` when the body is empty or not a JSON object."""
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


@dataclass
class HttpTransport(Transport):
    """通过 HTTP 调用引擎。个人版本机和企业远程都是它，只是地址、超时和固定的请求头不同。

    Attributes:
        base_url: 引擎的地址，例如 ``http://127.0.0.1:30003``；不带路径。
        timeout: 单次请求的超时秒数。
        headers: 每个请求都带上的请求头，例如实例令牌或者 ``Authorization``。
        tls: 企业远程部署用的 TLS 设置（证书校验、客户端证书）。
    """

    base_url: str = DEFAULT_BASE_URL
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    headers: dict[str, str] = field(default_factory=dict)
    tls: ssl.SSLContext | None = None

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.path not in ("", "/"):
            raise ValueError(f"knowledge engine base url must be an http(s) origin: {self.base_url!r}")
        self.base_url = self.base_url.rstrip("/")

    def send(self, method: str, target: str, body: bytes | None, headers: Mapping[str, str]) -> Reply:
        """Deliver one request over a fresh HTTP(S) connection.

        Raises:
            EngineUnavailable: The connection could not be established or failed while waiting.
        """
        parts = urlsplit(self.base_url)
        host = parts.hostname or ""
        try:
            if parts.scheme == "https":
                connection: http.client.HTTPConnection = http.client.HTTPSConnection(
                    host, parts.port or 443, timeout=self.timeout, context=self.tls
                )
            else:
                connection = http.client.HTTPConnection(host, parts.port or 80, timeout=self.timeout)
        except (OSError, ValueError) as exc:
            raise EngineUnavailable(f"knowledge engine address is unusable: {exc}") from exc
        try:
            connection.request(method, target, body=body, headers=dict(headers))
            response = connection.getresponse()
            raw = response.read()
        except _CONNECTION_FAILURES as exc:
            raise EngineUnavailable(f"knowledge engine is unreachable at {self.base_url}: {exc}") from exc
        finally:
            connection.close()
        return response.status, decode_reply(raw), {key.lower(): value for key, value in response.getheaders()}


def _text(value: Any) -> str:
    return str(value).strip()


def unwrap(status: int, answer: dict[str, Any], operation: str) -> dict[str, Any]:
    """Return ``data`` of a success envelope.

    Raises:
        EngineError: ``answer`` is an error envelope, or the status is not a success.
    """
    error = answer.get("error")
    if isinstance(error, dict):
        details = error.get("details")
        raise EngineError(
            status, _text(error.get("code")) or "UNKNOWN", _text(error.get("message")),
            retryable=error.get("retryable") is True, details=details if isinstance(details, dict) else None,
            request_id=_text(answer.get("request_id")), trace_id=_text(answer.get("trace_id")), operation=operation,
        )
    if not 200 <= status < 300:
        raise EngineError(status, "BAD_RESPONSE", "知识引擎返回了意料之外的响应", operation=operation)
    data = answer.get("data")
    if not isinstance(data, dict):
        raise EngineError(status, "BAD_RESPONSE", "知识引擎的响应里没有数据", operation=operation)
    return data


def resource_path(prefix: str, resource_id: str, suffix: str = "") -> str:
    """Return ``<prefix>/<resource_id><suffix>`` with the id encoded as one path segment.

    Args:
        prefix: The collection path, for example ``/v1/workspaces``.
        resource_id: The id of one resource.
        suffix: What follows the id, for example ``/data-sources`` or ``:probe``.
    """
    return f"{prefix}/{quote(str(resource_id), safe='')}{suffix}"


class KnowledgeEngineClient:
    """正式 ``/v1`` 接口的客户端：处理 envelope、幂等键和错误，不含任何业务判断。"""

    def __init__(self, transport: Transport | None = None, *, trace_id: str = "") -> None:
        """Build a client on top of ``transport``.

        Args:
            transport: How requests reach the engine; the default is HTTP to the local engine.
            trace_id: A trace id attached to every request, to correlate the calls of one turn.
        """
        self.transport = transport if transport is not None else HttpTransport()
        self.trace_id = trace_id

    def call(self, method: str, path: str, *, query: Query | None = None, body: Any = None,
             idempotency_key: str | None = None, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Call one ``/v1`` operation and return the ``data`` of the success envelope.

        Args:
            method: HTTP method.
            path: Operation path, starting with ``/v1``.
            query: Query parameters; members that are ``None`` are left out.
            body: JSON-serializable request body; ``None`` sends no body.
            idempotency_key: The ``Idempotency-Key`` of a ``POST``. A fresh key is generated when it is
                not given, so that a retried call never reuses the key of an earlier request by accident.
            headers: Extra request headers.

        Returns:
            ``data`` of the success envelope.

        Raises:
            EngineError: The engine rejected the request or failed to serve it.
            EngineUnavailable: The engine could not be reached.
        """
        method = method.upper()
        if not path.startswith("/v1/"):
            raise ValueError(f"only /v1 operations may be called, got {path!r}")
        target = path
        given = {key: item for key, item in (query or {}).items() if item is not None}
        if given:
            target += "?" + urlencode(given, doseq=True)
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request_headers = {"Accept": "application/json"}
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
        if method == "POST":
            key = "" if idempotency_key is None else _text(idempotency_key)
            request_headers[IDEMPOTENCY_HEADER] = key or uuid.uuid4().hex
        if self.trace_id:
            request_headers[TRACE_HEADER] = self.trace_id
        request_headers.update({key: value for key, value in (headers or {}).items()})
        status, answer, _response_headers = self.transport.send(method, target, payload, request_headers)
        return unwrap(status, answer, f"{method} {path}")

    def get(self, path: str, *, headers: Mapping[str, str] | None = None, **query: Any) -> dict[str, Any]:
        """Call a ``GET`` operation; keyword arguments become query parameters."""
        return self.call("GET", path, query=query, headers=headers)

    def post(self, path: str, body: Any = None, *, idempotency_key: str | None = None,
             headers: Mapping[str, str] | None = None, **query: Any) -> dict[str, Any]:
        """Call a ``POST`` operation; keyword arguments other than the named ones become query parameters."""
        return self.call("POST", path, query=query or None, body=body, idempotency_key=idempotency_key,
                         headers=headers)

    def patch(self, path: str, body: Any, *, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Call a ``PATCH`` operation."""
        return self.call("PATCH", path, body=body, headers=headers)

    def put(self, path: str, body: Any, *, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Call a ``PUT`` operation."""
        return self.call("PUT", path, body=body, headers=headers)

    def delete(self, path: str, *, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Call a ``DELETE`` operation."""
        return self.call("DELETE", path, headers=headers)

    def list(self, path: str, *, page_size: int | None = None, **filters: Any) -> dict[str, Any]:
        """Read one page of a list operation.

        Args:
            path: The list operation path.
            page_size: Rows per page; the operation's default when not given.
            **filters: The list's filter parameters.

        Returns:
            The page: ``items``, ``next_page_token`` and the list's extra members (such as ``total``).
        """
        return self.call("GET", path, query={**filters, "page_size": page_size})

    def iter_pages(self, path: str, *, page_size: int | None = None, **filters: Any) -> Iterator[dict[str, Any]]:
        """Yield every page of a list operation, following ``next_page_token``.

        Yields:
            Each page as returned by :meth:`list`.
        """
        page_token = ""
        while True:
            page = self.call("GET", path, query={**filters, "page_size": page_size, "page_token": page_token or None})
            yield page
            page_token = _text(page.get("next_page_token"))
            if not page_token:
                return

    def iter_items(self, path: str, *, page_size: int | None = None, **filters: Any) -> Iterator[dict[str, Any]]:
        """Yield every row of a list operation, page after page.

        Yields:
            Each member of ``items``.
        """
        for page in self.iter_pages(path, page_size=page_size, **filters):
            yield from page.get("items") or []


__all__ = [
    "AUTHORIZATION_HEADER",
    "DEFAULT_BASE_URL",
    "DEFAULT_TIMEOUT_SECONDS",
    "IDEMPOTENCY_HEADER",
    "TRACE_HEADER",
    "EngineError",
    "EngineUnavailable",
    "HttpTransport",
    "KnowledgeEngineClient",
    "Transport",
    "decode_reply",
    "resource_path",
    "unwrap",
]
