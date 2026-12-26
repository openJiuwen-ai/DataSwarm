# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""在引擎进程内部调用 ``/v1`` 接口。

和 :class:`dataswarm.knowledge.client.engine_client.HttpTransport` 的调用形状完全一样，只是不经过网络：
请求直接交给 :func:`dataswarm.knowledge.service.v1.router.dispatch`。所以身份、校验、幂等和 envelope
在进程内调用和 HTTP 调用里是同一套逻辑，契约测试据此核对两种方式给出同一个结果。

只在引擎进程里使用。AgentServer 一侧的代码不能用它——那等于在本地执行引擎的代码。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .request import LOCAL_PRINCIPAL, Principal, V1Request
from .router import dispatch


class LocalTransport:
    """把一次调用直接交给 ``/v1`` 的分发函数。"""

    def __init__(self, *, principal: Principal = LOCAL_PRINCIPAL) -> None:
        """Build a transport that calls as ``principal`` (the personal local user by default)."""
        self.principal = principal

    def send(self, method: str, target: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, dict[str, Any], Mapping[str, str]]:
        """Deliver one request without leaving the process.

        Args:
            method: HTTP method, upper-case.
            target: Path with its query string.
            body: Encoded request body, or ``None`` for a request without one.
            headers: Request headers.

        Returns:
            The status code, the response body and the response headers (names in lower case).
        """
        split = urlsplit(target)
        response = dispatch(V1Request(
            method=method.upper(),
            path=split.path,
            query=dict(parse_qs(split.query, keep_blank_values=True)),
            headers={str(key).lower(): str(value) for key, value in headers.items()},
            raw_body=body or b"",
            principal=self.principal,
        ))
        if response.stream is not None:
            response.stream.close()
            raise RuntimeError("SSE 流式接口只能经 HTTP 调用")
        return response.status, response.body, {key.lower(): value for key, value in response.headers.items()}


__all__ = ["LocalTransport"]
