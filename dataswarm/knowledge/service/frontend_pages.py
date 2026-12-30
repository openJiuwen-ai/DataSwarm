# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Serve the built DataSwarm SPA for the business-page iframes from the knowledge engine.

The business pages and the data APIs share this runtime/origin: pages fetched from
``/embed`` call ``/v1/*`` directly without CORS. The plugin only contributes
menu entries and the host-managed ``Iframe`` URL; it does not host or bundle the SPA.
"""
from __future__ import annotations

import logging
import mimetypes
import os
from pathlib import Path
from typing import Any
from urllib.parse import unquote

logger = logging.getLogger(__name__)

EMBED_PATH = "/embed"
_SPA_PREFIXES = (
    "/embed",
    "/data-management",
    "/data-source",
    "/dataagent/metrics-v2",
    "/dataagent/glossary",
    "/dataagent/knowledge",
    "/dataagent/semantic-browser",
    "/dataagent/releases",
)
_FALLBACK_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".icns": "image/icns",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".wasm": "application/wasm",
}


def _dist_root() -> Path | None:
    """Locate the built product frontend directory without reading outside it."""
    configured = os.getenv("DATASWARM_FRONTEND_DIST", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
    else:
        candidate = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    return candidate if candidate.is_dir() else None


def _is_spa_path(path: str) -> bool:
    return any(prefix == path or path.startswith(prefix + "/") for prefix in _SPA_PREFIXES) or path == EMBED_PATH + "/"


def _safe_file(root: Path, path: str) -> Path | None:
    """Resolve a URL path under the dist root, rejecting traversal and absolute escapes."""
    relative = unquote(path).lstrip("/")
    if not relative or "\\" in relative or "\x00" in relative:
        return None
    parts = relative.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    candidate = (root / Path(*parts)).resolve()
    root_resolved = root.resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def is_route(path: str) -> bool:
    """Return whether GET path is an SPA entry/route or a published SPA asset."""
    if path in {EMBED_PATH, EMBED_PATH + "/"} or _is_spa_path(path):
        return True
    if path.startswith(("/v1/", "/internal/", "/healthz", "/ws")):
        return False
    if path.startswith(("/assets/", "/third-party/")):
        return True
    root = _dist_root()
    return root is not None and _safe_file(root, path) is not None


def _content_type(file: Path) -> str:
    suffix = file.suffix.lower()
    if suffix in _FALLBACK_TYPES:
        return _FALLBACK_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(file.name)
    return guessed or "application/octet-stream"


def _send_bytes(handler: Any, status: int, payload: bytes, content_type: str, *, cache_control: str) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(payload)))
    handler.send_header("Cache-Control", cache_control)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(payload)


def _not_found(handler: Any, detail: str) -> None:
    handler._write_json(404, {"error": "not_found", "detail": detail})


def handle(handler: Any, path: str, method: str) -> None:
    """Serve the SPA shell at /embed and static files from the release dist directory."""
    if method != "GET":
        handler.send_response(405)
        handler.send_header("Allow", "GET")
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return
    root = _dist_root()
    if root is None:
        handler._write_json(503, {"error": "frontend_dist_missing", "detail": "frontend dist is not available"})
        return
    if _is_spa_path(path):
        index = root / "index.html"
        if not index.is_file():
            handler._write_json(503, {"error": "frontend_dist_missing", "detail": "index.html is not available"})
            return
        _send_bytes(handler, 200, index.read_bytes(), "text/html; charset=utf-8", cache_control="no-store")
        return
    file = _safe_file(root, path)
    if file is None:
        _not_found(handler, "asset not found")
        return
    cache = "public, max-age=31536000, immutable" if path.startswith("/assets/") else "no-store"
    _send_bytes(handler, 200, file.read_bytes(), _content_type(file), cache_control=cache)
