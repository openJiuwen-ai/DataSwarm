# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎的请求处理器基类：负责 JSON 的读入和写出。

数据域的各个接口模块（数据源、SQL、库表、看板、指标、语义、术语、知识、分析、工作空间、巡检）
只用到处理器的四个成员：写出 JSON、读取请求体、解析查询参数、按名字取查询参数。
它们都定义在这里，处理器继承这个类之后，接口模块就能直接使用。
"""

from __future__ import annotations

import datetime
import decimal
import json
import numbers
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import unquote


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

    def _read_body_json(self) -> dict:
        """Read the request body and parse it as a JSON object.

        Returns:
            The parsed object; an empty object when the body is empty.

        Raises:
            ValueError: The body is not a JSON object or ``Content-Length`` is not a number.
        """
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        return json.loads(raw) if raw else {}

    @staticmethod
    def _parse_query(query: str) -> dict[str, str]:
        """Parse a query string into a dictionary (later keys overwrite earlier ones)."""
        parsed: dict[str, str] = {}
        if not query:
            return parsed
        for pair in query.split("&"):
            if "=" in pair:
                key, value = pair.split("=", 1)
            else:
                key, value = pair, ""
            parsed[unquote(key)] = unquote(value)
        return parsed

    @classmethod
    def _query_arg(cls, parsed, key: str) -> str | None:
        """Return the value of a query parameter of a parsed URL, or ``None`` when it is absent."""
        return cls._parse_query(parsed.query).get(key)
