# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release 内容对象存储的兼容包装：默认走个人版文件适配，可注入企业对象存储适配。"""

from __future__ import annotations

from pathlib import Path

from ..storage.object_store import (
    LocalObjectStore,
    ObjectStore,
    ObjectStoreError,
    get_object_store,
    object_root,
    set_object_store,
    use_object_store,
)

_default = LocalObjectStore()


def object_path(digest: str) -> Path:
    """Return the legacy local path of one object (personal adapter diagnostics/tests)."""
    return _default.path(digest)


def write_object(digest: str, data: bytes) -> None:
    """Persist ``data`` at the address of ``digest`` through the configured object store."""
    get_object_store().put(digest, data)


def read_object(digest: str) -> bytes:
    """Return bytes stored at ``digest`` through the configured object store."""
    return get_object_store().get(digest)


def has_object(digest: str) -> bool:
    """Return whether the object addressed by ``digest`` is present."""
    return get_object_store().exists(digest)


def delete_object(digest: str) -> None:
    """Delete the object addressed by ``digest`` through the configured object store."""
    get_object_store().delete(digest)


def list_object_keys() -> list[str]:
    """Return stored object keys through the configured object store (when supported)."""
    return get_object_store().list_keys()


def list_objects() -> list[tuple[str, float]]:
    """Return stored object keys with mtime through the configured object store (when supported)."""
    return get_object_store().list_objects()


__all__ = [
    "LocalObjectStore",
    "ObjectStore",
    "ObjectStoreError",
    "delete_object",
    "get_object_store",
    "has_object",
    "list_object_keys",
    "list_objects",
    "object_path",
    "object_root",
    "read_object",
    "set_object_store",
    "use_object_store",
    "write_object",
]
