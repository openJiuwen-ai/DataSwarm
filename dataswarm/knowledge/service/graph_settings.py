# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""实例设置接口（图谱、向量）的跨域处理：这些页面在宿主沙箱里，不走普通的数据接口跨域策略。

接口本身在 ``/v1/settings/*``（见 :mod:`v1.domains.settings`）；这里只负责核对请求来自哪个页面、
给沙箱页面带上去掉缓存和 sniff 保护的响应头，以及回应浏览器的预检请求。
"""

from __future__ import annotations

from typing import Any

from .v1.domains.settings import origin_allowed as request_allowed


def _allowed_request(handler: Any) -> bool:
    """Check destination and browser origin. A sandbox origin is not an identity."""
    headers = handler.headers
    hosts = headers.get_all("Host", [])
    origins = headers.get_all("Origin", [])
    return request_allowed(
        "".join(hosts) if len(hosts) == 1 else ", ".join(hosts),
        origins[0] if len(origins) == 1 else ", ".join(origins),
        handler.client_address[0],
        handler.server.server_address[1],
    )


def end_headers(handler: Any) -> None:
    """Include CORS on errors so the sandbox can display validation failures.

    ``Cache-Control`` is written by the ``/v1`` layer for every response and is not repeated here.
    """
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Vary", "Origin")
    if handler.headers.get("Origin") == "null" and _allowed_request(handler):
        handler.send_header("Access-Control-Allow-Origin", "null")


def preflight(handler: Any, path: str, *, methods: tuple[str, ...] = ("GET", "POST")) -> None:
    """Only permit JSON headers and methods used by the settings pages."""
    headers = handler.headers
    if path.rstrip("/").endswith((":test", "/test")):
        methods = ("POST",)
    requested = {
        key.strip().lower()
        for value in headers.get_all("Access-Control-Request-Headers", [])
        for key in value.split(",")
    }
    if (
        not _allowed_request(handler)
        or headers.get("Origin") != "null"
        or headers.get("Access-Control-Request-Method") not in methods
        or requested - {"content-type"}
    ):
        handler._write_json(403, {"detail": "不允许该配置请求"})
        return
    handler.send_response(204)
    handler.send_header("Access-Control-Allow-Methods", ", ".join(methods))
    handler.send_header("Access-Control-Allow-Headers", "Content-Type")
    handler.end_headers()
