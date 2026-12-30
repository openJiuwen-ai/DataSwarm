# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release 导出制品的受控下载通道（非 ``/v1``：HMAC 短期凭证即鉴权）。

``/v1/artifacts/{artifact_id}``` 返回制品元数据和短期下载凭证（token，默认 5 分钟）；
浏览器下载制品字节走本路径：``GET /download/artifacts/{artifact_id}?token=...``。
凭证校验复用 ``tasks.service.verify_artifact_download``（HMAC + 过期 + sha256），
响应不暴露对象存储地址。企业预签名下载代理随 G11 接入；本路径是个人形态的默认实现。
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

ROUTE_PREFIX = "/download/artifacts/"


def is_route(path: str) -> bool:
    """Return whether ``path`` is an artifact download route."""
    return path.startswith(ROUTE_PREFIX)


def _write_json(handler: Any, status: int, payload: dict[str, str]) -> None:
    handler._write_json(status, payload)


def handle(handler: Any, path: str, method: str) -> None:
    """Serve one controlled artifact download; the token is the authorization.

    Args:
        handler: The ``EngineRequestHandler`` serving the connection.
        path: Request path (``/download/artifacts/{artifact_id}``).
        method: Request method, upper-case.
    """
    if method != "GET":
        _write_json(handler, 405, {"error": "method_not_allowed"})
        return
    artifact_id = path[len(ROUTE_PREFIX):].strip("/")
    token = str((parse_qs(urlparse(str(handler.path)).query).get("token") or [""])[0])
    if not artifact_id or not token:
        _write_json(handler, 400, {"error": "invalid_request", "detail": "缺少制品编号或下载凭证"})
        return
    from ..engine.tasks import service as task_service

    try:
        data = task_service.verify_artifact_download(artifact_id, token)
    except PermissionError:
        _write_json(handler, 403, {"error": "download_forbidden", "detail": "下载凭证无效或已过期"})
        return
    except task_service.ArtifactExpiredError:
        _write_json(handler, 410, {"error": "artifact_expired", "detail": "制品已过期，需要重新导出"})
        return
    except task_service.ArtifactNotFoundError:
        _write_json(handler, 404, {"error": "artifact_not_found"})
    except Exception:  # 兜底不暴露内部细节：未知异常一律按制品不存在处理
        logger.warning("[artifact-download] 制品 %r 读取失败", artifact_id, exc_info=True)
        _write_json(handler, 404, {"error": "artifact_not_found"})
        return
    handler.send_response(200)
    handler.send_header("Content-Type", "application/zip")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Content-Disposition", f'attachment; filename="release-{artifact_id}.zip"')
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(data)