# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Instance administration, independent of any active chat or data workspace."""
from __future__ import annotations

import hmac
import json
import os
import secrets
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

from ..engine.common.paths import get_user_workspace_dir
from ..engine.common.settings_store import Conflict, ConnectionFailed
from ..engine.metrics import embedding_config
from ..engine.semantic import graph_config

EMBED_PAGE = "/settings/embedding/"
EMBED_API = "/api/dataagent/metrics/embedding-config"
PAGE = "/settings/knowledge-graph/"
API = "/api/dataagent/semantic/graph-config"
_ASSETS = {"": ("index.html", "text/html"), "settings.css": ("settings.css", "text/css"),
           "settings.js": ("settings.js", "text/javascript")}
_ROOT = Path(__file__).resolve().parents[2] / "extension"


def is_route(path: str) -> bool:
    """Keep all management routes outside the generic data CORS policy."""
    return path.startswith((PAGE, EMBED_PAGE)) or path.rstrip("/") in {
        API, API + "/test", EMBED_API, EMBED_API + "/test"
    }


def _admin_key(domain: str) -> str:
    """A dedicated credential never grants access to internal analysis operations."""
    configured = os.getenv(f"DATASWARM_{domain.upper()}_ADMIN_TOKEN", "").strip()
    if configured:
        return configured
    path = get_user_workspace_dir() / "config" / f"{domain}-settings.token"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_text(encoding="utf-8").strip()
    token = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(token)
    return token


def _trusted_origin(handler: Any) -> bool:
    host = handler.headers.get("Host", "").lower()
    origin = handler.headers.get("Origin")
    public = urlsplit(os.getenv("DATASWARM_ENGINE_PUBLIC_URL", ""))
    if public.scheme == "https" and host and host == public.netloc.lower():
        return not origin or origin.lower() == "https://" + host
    from .__main__ import is_loopback

    port = handler.server.server_address[1]
    local = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}
    return is_loopback(handler.client_address[0]) and host in local and (
        not origin or origin.lower() == "http://" + host)


def handle(handler: Any, path: str, method: str) -> None:
    """Serve same-origin static assets and authenticated JSON with no credential echo."""
    config: ModuleType
    if path.startswith((EMBED_PAGE, EMBED_API)):
        domain, page, api, config = "embedding", EMBED_PAGE, EMBED_API, embedding_config
    else:
        domain, page, api, config = "graph", PAGE, API, graph_config

    def error(code: int, detail: str) -> None:
        handler._write_json(code, {"detail": detail})

    try:
        if not _trusted_origin(handler):
            return error(403, "请从本机或已配置的知识服务 HTTPS 地址访问")
        if path.startswith(page):
            asset = _ASSETS.get(path[len(page):])
            if not asset or method != "GET":
                return error(404, "页面不存在")
            if path == page:
                _admin_key(domain)
            name, mime = asset
            data = (_ROOT / f"{domain}_settings" / name).read_bytes()
            handler.send_response(200)
            handler.send_header("Content-Type", mime + "; charset=utf-8")
            handler.send_header("Content-Length", str(len(data)))
            handler.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                                "base-uri 'none'; object-src 'none'; form-action 'none'")
            handler.send_header("Referrer-Policy", "no-referrer")
            handler.end_headers()
            handler.wfile.write(data)
            return
        token = _admin_key(domain)
        supplied = handler.headers.get("Authorization", "")
        if not token or not hmac.compare_digest(supplied.encode(), ("Bearer " + token).encode()):
            return error(403, "请提供本实例对应的管理令牌")
        if method == "GET" and path.rstrip("/") == api:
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
        handler._write_json(200, config.apply(body, test_only=path.rstrip("/") == api + "/test"))
    except Conflict as exc:
        error(409, str(exc))
    except ConnectionFailed as exc:
        error(422, str(exc))
    except (OSError, json.JSONDecodeError, UnicodeError):
        error(500, "知识服务无法读写配置，请检查数据目录权限及文件格式")
    except ValueError as exc:
        error(400, str(exc))
