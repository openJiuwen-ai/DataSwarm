# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎的请求处理器基类：负责 JSON 的写出。

``/v1`` 接口自己读请求、解析参数（见 ``v1/http.py`` 和 ``v1/router.py``）。这里只剩下引擎级
的几个回应（健康检查、未登记地址的 404、设置页预检被拒绝时的 403）共用的写出方法，以及把业务模块
产生的值转成 JSON 能接受的值的 :func:`json_safe`。
"""

from __future__ import annotations

import datetime
import decimal
import json
import numbers
from http.server import BaseHTTPRequestHandler
from typing import Any


def json_safe(value: Any) -> Any:
    """Convert values that JSON cannot represent directly (dates, decimals, bytes, other numeric types)
    into plain values.

    Args:
        value: A value produced by a business module.

    Returns:
        A value that ``json.dumps`` accepts, or the original value when no conversion is needed.
    """
    if value is None:
        return None
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, datetime.timedelta):
        return str(value)
    # 向量分数这类数值来自数值库，不是内置的 int/float；原样返回会被 JSON 编码当成循环引用。
    if isinstance(value, numbers.Integral) and not isinstance(value, int):
        return int(value)
    if isinstance(value, numbers.Real) and not isinstance(value, (int, float)):
        return float(value)
    return value


class EngineRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler base for the data knowledge engine."""

    def _write_json(self, status: int, payload: dict, headers: dict[str, str] | None = None) -> None:
        """Write a JSON response.

        Args:
            status: HTTP status code.
            payload: Response body, serialized as JSON.
            headers: Extra response headers.
        """
        data = json.dumps(payload, ensure_ascii=False, default=json_safe).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
