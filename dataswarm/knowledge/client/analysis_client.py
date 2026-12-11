# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Authenticated local transport; never fall back to executing engine code."""
from __future__ import annotations

import http.client
import json
import os
from urllib.parse import urlparse

from ..service.internal_auth import get_struct_change_token

SESSION_PATH = "/internal/analysis/session"
TOKEN_HEADER = "X-Jiuwen-Struct-Change-Token"


class AnalysisClient:
    """Call the execution owner, with no automatic retry of unknown outcomes."""

    def call(self, operation: str, **arguments) -> dict:
        target = urlparse(os.environ.get("DATASWARM_ENGINE_URL", "http://127.0.0.1:30003"))
        if target.scheme != "http" or target.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("knowledge service must be configured as a loopback HTTP address")
        connection = http.client.HTTPConnection(target.hostname, target.port or 30003, timeout=1800)
        try:
            connection.request("POST", SESSION_PATH,
                body=json.dumps({"operation": operation, **arguments}, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", TOKEN_HEADER: get_struct_change_token()})
            response = connection.getresponse()
            result = json.loads(response.read())
            if response.status != 200:
                detail = result.get("detail") or result.get("error") or "knowledge service request failed"
                if response.status in {400, 403, 404, 409}:
                    raise ValueError(detail)
                raise RuntimeError(detail)
            return result
        finally:
            connection.close()
