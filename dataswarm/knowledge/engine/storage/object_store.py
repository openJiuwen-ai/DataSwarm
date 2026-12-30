# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""内容寻址对象存储端口与个人版文件适配。

Release 内容按逻辑 digest 寻址；同一份内容跨工作空间、跨重复发布只存一份。
个人版落数据目录文件系统（写入临时文件后原子改名）；企业部署把同一接口换成
共享对象存储适配（设计 04 §1）。对象存储故障不会使 Release 永久 invalid。
"""

from __future__ import annotations

import os
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from ..common.paths import get_user_workspace_dir

_ENV_OBJECT_DIR = "JIUWENSWARM_RELEASE_OBJECT_DIR"


class ObjectStoreError(RuntimeError):
    """对象存储读写失败（磁盘不可用、对象缺失或内容损坏等）。"""


class ObjectStore(ABC):
    """Content-addressed object store port shared by local and enterprise adapters."""

    @abstractmethod
    def put(self, digest: str, data: bytes) -> None:
        """Persist canonical bytes under the logical ``digest`` (idempotent, atomic)."""

    @abstractmethod
    def get(self, digest: str) -> bytes:
        """Return bytes stored for ``digest``; raise :class:`ObjectStoreError` when unavailable."""

    @abstractmethod
    def exists(self, digest: str) -> bool:
        """Return whether the object addressed by ``digest`` exists."""

    def delete(self, digest: str) -> None:
        """Remove the object addressed by ``digest`` (best-effort for cleanup jobs)."""
        raise NotImplementedError(f"{type(self).__name__} does not support delete")

    def list_keys(self) -> list[str]:
        """List stored object keys (optional; used by orphan cleanup where supported)."""
        raise NotImplementedError(f"{type(self).__name__} does not support list_keys")

    def list_objects(self) -> list[tuple[str, float]]:
        """List stored object keys with their last-modified unix timestamps, when supported."""
        return [(key, 0.0) for key in self.list_keys()]


def object_root() -> Path:
    """Return the personal object root (env override wins)."""
    configured = os.environ.get(_ENV_OBJECT_DIR, "").strip()
    if configured:
        return Path(configured)
    return Path(get_user_workspace_dir()) / "release-objects"


class LocalObjectStore(ObjectStore):
    """个人版本机文件适配：``<root>/<digest[:2]>/<digest>.json``。"""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root

    def root(self) -> Path:
        return self._root if self._root is not None else object_root()

    def path(self, digest: str) -> Path:
        return self.root() / digest[:2] / f"{digest}.json"

    def put(self, digest: str, data: bytes) -> None:
        target = self.path(digest)
        if target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-", suffix=".json")
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(data)
                os.replace(tmp_name, target)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as exc:
            raise ObjectStoreError(f"Release 内容对象写入失败: {type(exc).__name__}") from exc

    def get(self, digest: str) -> bytes:
        target = self.path(digest)
        try:
            return target.read_bytes()
        except FileNotFoundError as exc:
            raise ObjectStoreError("Release 内容对象缺失，元数据与对象存储不一致") from exc
        except OSError as exc:
            raise ObjectStoreError(f"Release 内容对象读取失败: {type(exc).__name__}") from exc

    def exists(self, digest: str) -> bool:
        return self.path(digest).exists()

    def delete(self, digest: str) -> None:
        target = self.path(digest)
        try:
            target.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ObjectStoreError(f"Release 内容对象删除失败: {type(exc).__name__}") from exc

    def list_keys(self) -> list[str]:
        return [key for key, _mtime in self.list_objects()]

    def list_objects(self) -> list[tuple[str, float]]:
        root = self.root()
        if not root.exists():
            return []
        out: list[tuple[str, float]] = []
        for path in root.glob("*/*.json"):
            if path.name.startswith("."):
                continue
            try:
                out.append((path.stem, path.stat().st_mtime))
            except OSError:
                continue
        return sorted(out)


_local_store = LocalObjectStore()
_store: ObjectStore | None = None
_lock = Lock()


def get_object_store() -> ObjectStore:
    """Return the configured object store, or the personal local adapter by default."""
    with _lock:
        return _store or _local_store


def set_object_store(store: ObjectStore | None) -> None:
    """Install a process-wide object store adapter (enterprise adapters and tests)."""
    global _store
    with _lock:
        _store = store


@contextmanager
def use_object_store(store: ObjectStore | None) -> Iterator[None]:
    """Temporarily switch the object store, restoring the previous adapter on exit."""
    global _store
    with _lock:
        previous = _store
        _store = store
    try:
        yield
    finally:
        with _lock:
            _store = previous


__all__ = [
    "LocalObjectStore",
    "ObjectStore",
    "ObjectStoreError",
    "get_object_store",
    "object_root",
    "set_object_store",
    "use_object_store",
]
