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

#: 企业只读消费主体的基线能力：可读知识、管理自己的会话、发起分析；不含任何编辑、发布、导入或管理能力。
READONLY_CONSUMER_CAPABILITIES = frozenset({
    "analysis:read", "analysis:run",
    "dashboard:read", "glossary:read", "inspection:read", "knowledge:read", "metrics:read",
    "release:read", "semantic:read", "session:manage", "session:read", "source:read",
    "workspace:metadata-read", "workspace:read",
})


def readonly_consumer() -> Principal:
    """Return an enterprise read-only consumer principal for capability-separation tests."""
    return Principal("enterprise-reader", kind="enterprise", capabilities=READONLY_CONSUMER_CAPABILITIES)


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
        raw = b"" if body is None else (
            bytes(body) if isinstance(body, (bytes, bytearray))
            else json.dumps(body, ensure_ascii=False).encode("utf-8"))
        request_headers = (
            {"content-type": "application/zip"} if isinstance(body, (bytes, bytearray))
            else {"content-type": "application/json"}) if body is not None else {}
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


def import_release_package(package: dict[str, Any] | bytes, *, key: str = "import-package",
                           content_digest: str = "", workspace_id: str = "",
                           run_worker: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the G8 async import flow for ``package`` and return (task, release view).

    Creates the task, uploads the ZIP, finalizes it and (by default) runs one worker pass.
    The caller inspects the returned task for failures instead of expecting a synchronous Release.
    """
    from urllib.parse import quote

    from dataswarm.knowledge.engine.common import workspace_context
    from dataswarm.knowledge.engine.release import archive
    from dataswarm.knowledge.engine.tasks import worker

    if not workspace_id:
        try:
            workspace_id = workspace_context.current_workspace().workspace_id
        except Exception:  # noqa: BLE001 - 未进入请求上下文时按默认工作空间发起
            workspace_id = "default"
    data = package if isinstance(package, bytes) else archive.package_release(package)
    body: dict[str, Any] = {"size_bytes": len(data)}
    if content_digest:
        body["content_digest"] = content_digest
    status, payload = call("POST", f"/v1/workspaces/{workspace_id}/releases:import",
                           body, {"Idempotency-Key": key})
    assert status == 202, payload
    created = data_of(payload)
    upload = created["upload"]
    status, payload = call("POST", f"/v1/tasks/{upload['task_id']}:upload?token={quote(upload['token'])}",
                           data, {"Content-Type": "application/zip", "Idempotency-Key": f"{key}-upload"})
    assert status == 200, payload
    status, _payload = call("POST", f"/v1/tasks/{upload['task_id']}:finalize", {},
                            {"Idempotency-Key": f"{key}-finalize"})
    assert status in (202, 422), _payload
    if run_worker:
        worker.run_once(owner=f"test-{key}")
    status, payload = call("GET", f"/v1/tasks/{upload['task_id']}")
    assert status == 200, payload
    return data_of(payload), created


def unbind_release(release_id: str, reason: str) -> None:
    """Simulate a confirmed physical event without mutating the installed content or pointer."""
    from dataswarm.knowledge.engine.common.meta_db import _connect, _exec
    conn = _connect()
    try:
        cursor = _exec(conn, "UPDATE dw_workspace_release_bindings SET status='unbound',reason_detail=?,"
                       "reason_code='PHYSICAL_REFERENCE_UNAVAILABLE' WHERE release_id=?", (reason, release_id))
        assert cursor.rowcount == 1
        conn.commit()
    finally:
        conn.close()
