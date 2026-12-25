# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 列表接口的游标分页。

请求带 ``page_size`` 和 ``page_token``，响应带 ``items`` 和 ``next_page_token``；
``next_page_token`` 为空表示已经到最后一页。

游标是不透明的：里面记着下一页的偏移、这一轮每页的条数和筛选条件的摘要。调用方不需要
（也不应该）解读它；带着上一页的游标却换了筛选条件时，服务端返回 400 ``INVALID_PAGE_TOKEN``，
避免前后两页的口径对不上。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Callable, Sequence
from typing import Any

from .errors import INVALID_PAGE_TOKEN, ApiError

DEFAULT_PAGE_SIZE = 50


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


class Pager:
    """一次列表请求的分页参数；处理函数用它切出当前页并组装响应。"""

    def __init__(self, offset: int, page_size: int, fingerprint: str = "") -> None:
        self.offset = offset
        self.page_size = page_size
        self.fingerprint = fingerprint

    @classmethod
    def from_request(cls, query: dict[str, Any], *, default_size: int, max_size: int,
                     filters: dict[str, Any] | None = None) -> Pager:
        """Build the pager of one request.

        Args:
            query: Validated query parameters; only ``page_size`` and ``page_token`` are read.
            default_size: Page size when the caller did not ask for one.
            max_size: Largest page size the operation allows.
            filters: The other filter parameters of this request, bound into the cursor.

        Raises:
            ApiError: ``INVALID_PAGE_TOKEN`` when the cursor cannot be used with this request.
        """
        wanted = query.get("page_size")
        # 超过上限的每页条数按上限处理，不拒绝：调用方不必知道每个列表的上限
        page_size = max(1, min(int(wanted) if wanted is not None else default_size, max_size))
        token = query.get("page_token") or ""
        fingerprint = _fingerprint(filters or {})
        if not token:
            return cls(0, page_size, fingerprint)
        try:
            # token_for 去掉了 base64 的填充，这里补回来：载荷长度不是 3 的倍数时缺了它就解不开
            padded = token.encode("ascii") + b"=" * (-len(token) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
            offset, size, bound = int(decoded["o"]), int(decoded["n"]), str(decoded["f"])
        except (KeyError, ValueError, TypeError, UnicodeError, binascii.Error) as exc:
            raise ApiError(INVALID_PAGE_TOKEN.code, details={}) from exc
        if offset < 0 or size < 1 or bound != fingerprint:
            raise ApiError(INVALID_PAGE_TOKEN.code)
        return cls(offset, size, fingerprint)

    def token_for(self, offset: int) -> str:
        """Return the cursor that starts at ``offset`` for the next request."""
        payload = json.dumps({"o": offset, "n": self.page_size, "f": self.fingerprint},
                             ensure_ascii=False, separators=(",", ":"))
        return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")

    def page(self, items: Sequence[Any], *, total: int | None = None, **extra: Any) -> dict[str, Any]:
        """Assemble the page that starts at this pager's offset.

        Args:
            items: The slice that belongs to the current page (already cut by the caller, or the
                full list when the caller could not cut it server-side).
            total: Total number of matching rows across all pages, when known.
            **extra: Other members of the response, for example status counters.

        Returns:
            ``{"items": [...], "next_page_token": ...}`` plus ``total`` and ``extra``.
        """
        # 调用方可以多给一行（page_size + 1）让这里判断还有没有下一页；多出的行不返回
        window = list(items)[: self.page_size]
        end = self.offset + len(window)
        has_more = end < total if total is not None else len(items) > self.page_size
        result: dict[str, Any] = {"items": window, "next_page_token": self.token_for(end) if has_more else ""}
        if total is not None:
            result["total"] = total
        result.update(extra)
        return result

    def slice(self, rows: Sequence[Any]) -> list[Any]:
        """Cut the rows of the current page out of a full list (``page_size + 1`` rows)."""
        return list(rows[self.offset : self.offset + self.page_size + 1])


def paginate(full: Sequence[Any], pager: Pager, **extra: Any) -> dict[str, Any]:
    """Page a list that is already fully loaded."""
    return pager.page(pager.slice(full), total=len(full), **extra)


def offset_page(store_page: Callable[[int, int], dict[str, Any]], pager: Pager, **extra: Any) -> dict[str, Any]:
    """Page through a store that takes a 1-based ``page`` and a ``page_size`` and returns ``total``.

    Args:
        store_page: Called with ``(page, page_size)``; returns a dict holding the rows and ``total``.
        pager: The request's pager.
        **extra: Other members of the response.
    """
    if pager.offset % pager.page_size:
        return _fallback(store_page, pager, extra)
    page = pager.offset // pager.page_size + 1
    result = store_page(page, pager.page_size)
    return pager.page(_rows_of(result), total=int(result.get("total", 0)), **{**extra, **_counters(result)})


def _rows_of(result: dict[str, Any]) -> list[Any]:
    for key in ("rows", "items", "assets", "terms", "metrics", "groups", "documents", "sources", "dashboards",
                "dimensions", "releases", "runs", "findings"):
        if isinstance(result.get(key), list):
            return result[key]
    raise ValueError("store page has no row list")


_COUNTER_KEYS = ("status_counts", "type_counts", "pending_count", "filtered_total", "total_groups")


def _counters(result: dict[str, Any]) -> dict[str, Any]:
    return {key: result[key] for key in _COUNTER_KEYS if key in result}


def _fallback(store_page: Callable[[int, int], dict[str, Any]], pager: Pager, extra: dict[str, Any]) -> dict[str, Any]:
    """Gather every page when the offset does not line up with a stored page boundary."""
    rows: list[Any] = []
    total = 0
    counters: dict[str, Any] = {}
    page = 1
    while True:
        result = store_page(page, max(pager.page_size, 100))
        counters = _counters(result)
        total = int(result.get("total", 0))
        rows.extend(_rows_of(result))
        if len(rows) >= pager.offset + pager.page_size + 1 or len(rows) >= total or not _rows_of(result):
            break
        page += 1
    return pager.page(pager.slice(rows), total=total, **{**extra, **counters})
