# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""在测试进程里直接调用 ``/v1`` 接口的助手。

不启动 HTTP 服务：请求对象直接交给路由的分发函数，和 HTTP 层走的是同一段逻辑
（身份、校验、幂等、envelope）。幂等记录放在内存里，不写数据目录。
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

from dataswarm.knowledge.service.v1 import registry, router
from dataswarm.knowledge.service.v1.idempotency import MemoryIdempotencyStore
from dataswarm.knowledge.service.v1.request import LOCAL_PRINCIPAL, Principal, V1Request
from dataswarm.knowledge.service.v1.router import Router


@contextlib.contextmanager
def memory_store() -> Iterator[MemoryIdempotencyStore]:
    """Keep idempotency records in memory for the duration of a test."""
    store = MemoryIdempotencyStore()
    router.set_store(store)
    try:
        yield store
    finally:
        router.set_store(None)


@contextlib.contextmanager
def isolated_router() -> Iterator[Router]:
    """Replace the global router with an empty one, for framework-level tests."""
    fresh = Router()
    previous = router.ROUTER
    router.ROUTER = fresh
    try:
        yield fresh
    finally:
        router.ROUTER = previous


def call(method: str, path: str, body: Any = None, headers: dict[str, str] | None = None,
        client_address: str = "", local_port: int = 0) -> tuple[int, dict[str, Any]]:
    """Call one ``/v1`` operation in process.

    Args:
        method: HTTP method.
        path: Path, optionally with a query string.
        body: JSON-serializable request body; ``None`` sends no body.
        headers: Extra request headers (names are case-insensitive).
        client_address: The caller's network address; host-only operations need a loopback address.
        local_port: The server's listening port; the instance settings check the Host header against it.

    Returns:
        The HTTP status and the parsed response body.
    """
    registry.load()
    return call_on(router.ROUTER, method, path, body, headers, client_address=client_address, local_port=local_port)


def instance_token() -> str:
    """Return the instance token of the test process (host-only operations check it)."""
    from dataswarm.knowledge.service.internal_auth import get_struct_change_token

    return get_struct_change_token()


def call_on(target: Router, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None,
            principal: Principal | None = None, client_address: str = "", local_port: int = 0
) -> tuple[int, dict[str, Any]]:
    """Call one operation on ``target`` instead of the global router.

    Args:
        target: The router that serves the call.
        method: HTTP method.
        path: Path, optionally with a query string.
        body: JSON-serializable request body; ``None`` sends no body.
        headers: Extra request headers (names are case-insensitive).
        principal: The identity of the caller; the default is the personal local user.
        client_address: The caller's network address; host-only operations need a loopback address.
        local_port: The server's listening port; the instance settings check the Host header against it.
    """
    previous = router.ROUTER
    router.ROUTER = target
    try:
        split = urlsplit(path)
        raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request_headers = {"content-type": "application/json"} if body is not None else {}
        request_headers.update({key.lower(): value for key, value in (headers or {}).items()})
        response = router.dispatch(V1Request(
            method=method.upper(),
            path=split.path,
            query=dict(parse_qs(split.query, keep_blank_values=True)),
            headers=request_headers,
            raw_body=raw,
            principal=principal or LOCAL_PRINCIPAL,
            client_address=client_address,
            local_port=local_port,
        ))
    finally:
        router.ROUTER = previous
    return response.status, response.body


def data_of(payload: dict[str, Any]) -> dict[str, Any]:
    """Return ``payload['data']`` of a success envelope, failing the test on an error envelope."""
    assert "error" not in payload, payload
    return payload["data"]
