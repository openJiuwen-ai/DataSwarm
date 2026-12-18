# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Instance administration, independent of any active chat or data workspace."""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import urlsplit

from ..engine.common.settings_store import Conflict, ConnectionFailed
from ..engine.metrics import embedding_config
from ..engine.semantic import graph_config

EMBED_API = "/api/dataagent/metrics/embedding-config"
API = "/api/dataagent/semantic/graph-config"


def is_route(path: str) -> bool:
    """Keep configuration JSON outside the general data CORS policy."""
    return path.rstrip("/") in {API, API + "/test", EMBED_API, EMBED_API + "/test"}


def _allowed_request(handler: Any) -> bool:
    """Check destination and browser origin. A sandbox origin is not an identity."""
    from .__main__ import is_loopback

    headers = handler.headers
    if len(headers.get_all("Host", [])) != 1 or len(headers.get_all("Origin", [])) > 1:
        return False
    host = headers["Host"].lower()
    origin = headers.get("Origin")
    try:
        public = urlsplit(os.getenv("DATASWARM_ENGINE_PUBLIC_URL", ""))
    except ValueError:
        return False
    if public.scheme == "https" and host and host == public.netloc.lower():
        return origin in (None, "null", "https://" + host)
    port = handler.server.server_address[1]
    local = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}
    return is_loopback(handler.client_address[0]) and host in local and origin in (None, "null", "http://" + host)


def end_headers(handler: Any) -> None:
    """Include CORS on errors so the sandbox can display validation failures."""
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Vary", "Origin")
    if handler.headers.get("Origin") == "null" and _allowed_request(handler):
        handler.send_header("Access-Control-Allow-Origin", "null")


def preflight(handler: Any, path: str) -> None:
    """Only permit JSON headers and methods used by the settings pages."""
    headers = handler.headers
    methods = ("POST",) if path.rstrip("/").endswith("/test") else ("GET", "POST")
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


def handle(handler: Any, path: str, method: str) -> None:
    """Read, test or update configuration without serving plugin files."""
    path = path.rstrip("/")
    config = embedding_config if path.startswith(EMBED_API) else graph_config
    test_only = path.endswith("/test")

    def error(code: int, detail: str) -> None:
        handler._write_json(code, {"detail": detail})

    try:
        if not _allowed_request(handler):
            return error(403, "请从本机或已配置的知识服务 HTTPS 地址访问")
        if method == "GET" and not test_only:
            handler._write_json(200, config.load().public())
            return
        if method != "POST":
            return error(405, "不支持该方法")
        if handler.headers.get_content_type() != "application/json":
            return error(415, "请求必须使用 JSON")
        try:
            size = int(handler.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                return error(413, "配置请求大小不合法")
            body = json.loads(handler.rfile.read(size))
            if not isinstance(body, dict):
                return error(400, "需要 JSON 对象")
        except (ValueError, RecursionError):
            return error(400, "配置请求格式错误")
        handler._write_json(200, config.apply(body, test_only=test_only))
    except Conflict as exc:
        error(409, str(exc))
    except ConnectionFailed as exc:
        error(422, str(exc))
    except (OSError, json.JSONDecodeError, UnicodeError):
        error(500, "知识服务无法读写配置，请检查数据目录权限及文件格式")
    except ValueError as exc:
        error(400, str(exc))
