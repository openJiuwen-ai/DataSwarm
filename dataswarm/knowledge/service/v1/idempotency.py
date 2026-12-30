# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""有副作用的 ``POST`` 的幂等记录。

调用方在 ``Idempotency-Key`` 请求头里带一个键。路由用「调用主体 + 工作空间 + 接口 + 键」找到记录：

- 没有记录：登记「处理中」，执行接口，把结果（状态码和响应体）存下来；
- 有记录且请求摘要相同、已经完成：原样返回上一次的结果，不再执行接口；
- 有记录且请求摘要不同：409 ``IDEMPOTENCY_CONFLICT``。

记录至少保留 24 小时。个人版本机用数据目录里的文件保存；企业多副本共用元数据库时换成
数据库实现，路由这一侧不用改。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ...engine.common.atomic_json import write_json_atomic
from ..handler_base import json_safe
from .errors import IDEMPOTENCY_CONFLICT, IDEMPOTENCY_IN_PROGRESS, IDEMPOTENCY_KEY_REQUIRED, ApiError

#: 幂等记录的保留时间
RETENTION_SECONDS = 24 * 3600
#: 「处理中」的登记超过这个时间还没有结果，视为登记它的进程已经不在了
STALE_SECONDS = 15 * 60
_MIN_KEY_LENGTH = 1
_MAX_KEY_LENGTH = 200


@dataclass(frozen=True)
class Record:
    """一条幂等记录。

    Attributes:
        digest: 请求的规范化摘要。
        state: ``in_progress`` 或 ``done``。
        status: 上一次响应的状态码（仅 ``done``）。
        body: 上一次响应的 JSON 对象（仅 ``done``）。
        created_at: 登记时间（Unix 时间戳）。
    """

    digest: str
    state: str
    created_at: float
    status: int = 0
    body: dict[str, Any] | None = None


class IdempotencyStore(Protocol):
    """幂等记录的保存位置。"""

    def get(self, key: str) -> Record | None:
        """Return the record stored under ``key``, or ``None``."""

    def begin(self, key: str, digest: str, now: float) -> bool:
        """Claim ``key`` for ``digest``.

        Returns:
            Whether the caller now owns the key (no record, or only a stale ``in_progress`` one).
        """

    def finish(self, key: str, digest: str, status: int, body: dict[str, Any]) -> None:
        """Store the final response of a claimed key."""

    def release(self, key: str, digest: str) -> None:
        """Drop an ``in_progress`` claim so that the request can be retried."""


def plain_body(body: dict[str, Any]) -> dict[str, Any]:
    """Return ``body`` with only plain JSON values.

    Business data can carry numbers from numeric libraries, dates or decimals. The HTTP layer converts them
    when it writes a response; a stored result must be convertible the same way when it is replayed.

    Args:
        body: The success or error envelope to store.

    Returns:
        The same content made of plain types.
    """
    return json.loads(json.dumps(body, ensure_ascii=False, default=json_safe))


class MemoryIdempotencyStore:
    """进程内的幂等记录，供进程内调用方和测试使用。"""

    def __init__(self) -> None:
        self._records: dict[str, Record] = {}

    def get(self, key: str) -> Record | None:
        return self._records.get(key)

    def begin(self, key: str, digest: str, now: float) -> bool:
        current = self._records.get(key)
        if current is not None and not (current.state == "in_progress" and now - current.created_at > STALE_SECONDS):
            return False
        self._records[key] = Record(digest, "in_progress", now)
        return True

    def finish(self, key: str, digest: str, status: int, body: dict[str, Any]) -> None:
        created = self._records[key].created_at if key in self._records else time.time()
        self._records[key] = Record(digest, "done", created, status, plain_body(body))

    def release(self, key: str, digest: str) -> None:
        current = self._records.get(key)
        if current is not None and current.state == "in_progress" and current.digest == digest:
            del self._records[key]


class FileIdempotencyStore:
    """数据目录里的幂等记录，一个键一个文件。

    登记用 ``O_EXCL`` 创建文件，多个线程或进程同时带同一个键来时只有一个能登记成功；
    结果用原子写落盘，读的一方不会读到写了一半的内容。
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._last_sweep = 0.0

    def _path(self, key: str) -> Path:
        return self.directory / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")

    def get(self, key: str) -> Record | None:
        try:
            payload = json.loads(self._path(key).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except OSError:
            # 文件在却读不了：不知道这个键上一次的结果，不能当成「没有记录」
            raise
        except ValueError:
            return None
        try:
            state = str(payload["state"])
            created_at = float(payload["created_at"])
            if state == "in_progress" and time.time() - created_at > STALE_SECONDS:
                return None
            return Record(str(payload["digest"]), state, created_at, int(payload.get("status") or 0),
                          payload.get("body") if state == "done" else None)
        except (KeyError, TypeError, ValueError):
            return None

    def begin(self, key: str, digest: str, now: float) -> bool:
        self._sweep(now)
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            current = self.get(key)
            if current is None:
                write_json_atomic(path, _in_progress(digest, now))
                return True
            return False
        except OSError:
            # 数据目录写不进去时无法保证幂等：把错误交给路由，由它拒绝这次写请求（503），不执行
            raise
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(_in_progress(digest, now)))
        return True

    def finish(self, key: str, digest: str, status: int, body: dict[str, Any]) -> None:
        current = self.get(key)
        created_at = current.created_at if current else time.time()
        write_json_atomic(self._path(key), {
            "digest": digest, "state": "done", "created_at": created_at, "status": status, "body": plain_body(body),
        })

    def release(self, key: str, digest: str) -> None:
        current = self.get(key)
        if current is not None and current.state == "in_progress" and current.digest == digest:
            try:
                self._path(key).unlink()
            except OSError:
                pass

    def _sweep(self, now: float) -> None:
        if now - self._last_sweep < 300:
            return
        self._last_sweep = now
        try:
            entries = list(self.directory.glob("*.json"))
        except OSError:
            return
        for entry in entries:
            try:
                if now - entry.stat().st_mtime > RETENTION_SECONDS:
                    entry.unlink()
            except OSError:
                continue


def _in_progress(digest: str, now: float) -> dict[str, Any]:
    return {"digest": digest, "state": "in_progress", "created_at": now}


def request_digest(parts: dict[str, Any]) -> str:
    """Return the canonical digest of the parts of a request that define its meaning.

    Binary upload bodies are digested by sha256 + length instead of their ``repr``：
    同样的 ZIP 字节得到同样的摘要，不同字节不碰撞，也不把整包内容拼进摘要文本。
    """
    normalized = dict(parts)
    body = normalized.get("body")
    if isinstance(body, (bytes, bytearray)):
        normalized["body"] = {
            "binary_sha256": hashlib.sha256(body).hexdigest(),
            "binary_bytes": len(body),
        }
    text = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def storage_key(principal_id: str, workspace_id: str, operation_id: str, idempotency_key: str) -> str:
    """Return the key a record is stored under."""
    return json.dumps([principal_id, workspace_id, operation_id, idempotency_key], ensure_ascii=False)


def validate_key(value: str) -> str:
    """Return the cleaned ``Idempotency-Key`` header.

    Raises:
        ApiError: ``IDEMPOTENCY_KEY_REQUIRED`` when the header is missing or not a usable key.
    """
    key = value.strip()
    if not (_MIN_KEY_LENGTH <= len(key) <= _MAX_KEY_LENGTH) or not key.isprintable():
        raise ApiError(IDEMPOTENCY_KEY_REQUIRED.code)
    return key


__all__ = [
    "IDEMPOTENCY_CONFLICT",
    "IDEMPOTENCY_IN_PROGRESS",
    "FileIdempotencyStore",
    "IdempotencyStore",
    "MemoryIdempotencyStore",
    "Record",
    "request_digest",
    "storage_key",
    "validate_key",
]
