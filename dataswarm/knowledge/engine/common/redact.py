# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hide credentials in text that is written to logs or returned in error details.

The engine deals with two kinds of secrets: data source connection strings and the API keys
and tokens of model endpoints. Everything else is left as written.
"""

from __future__ import annotations

import re
from typing import Any

# 连接串里 ``scheme://user:password@host`` 的用户名和密码
_URL_USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@]*@", re.IGNORECASE)

# ``api_key=...``、``"password": "..."``、``X-...-Token: ...``：键名本身就是密钥的名字。
# 键名后面必须紧跟边界，所以 ``max_tokens``、``token_count`` 这类普通字段不会被误伤。
_SECRET_KEY = re.compile(
    r"(\b[\w.-]*(?:api[_-]?key|token|secret|passw(?:or)?d|pwd))(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)",
    re.IGNORECASE,
)
_BEARER = re.compile(r"\b(Bearer)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_PREFIXED_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_MASK = "***"


def mask_sensitive(text: Any) -> str:
    """Mask credentials in ``text`` and return the result.

    Covered: connection-string userinfo (``mysql://user:password@host``), secret-bearing
    ``key=value`` and JSON pairs, ``Bearer`` tokens and ``sk-`` prefixed API keys.
    Args:
        text: Any value; ``None`` yields an empty string, anything else is masked as its string form.

    Returns:
        The masked string.
    """
    if text is None:
        return ""
    masked = str(text)
    masked = _URL_USERINFO.sub(rf"\1{_MASK}@", masked)
    masked = _SECRET_KEY.sub(rf"\1\2{_MASK}", masked)
    masked = _BEARER.sub(rf"\1 {_MASK}", masked)
    return _PREFIXED_KEY.sub(_MASK, masked)
