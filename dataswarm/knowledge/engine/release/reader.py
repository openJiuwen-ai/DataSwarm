# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release 内容的进程内读取器（消费读切 Release 的公共底座）。

`service.load_release_content` 每次都读对象文件并重算摘要；消费读接口按行取
某个分节，经这里按 ``(workspace_id, release_id)`` 缓存解析结果（内容不可变，
digest 相同即同一份）。缓存有界：超过上限丢弃最旧的条目，下次访问重新加载。

Release 内容不可变，所以缓存没有失效问题——只有元库被整体删除重建（测试/删
工作空间）才会换内容，调用方拿的是值拷贝（行 dict 不修改）就不受影响。
"""

from __future__ import annotations

import threading
from typing import Any

from . import protocol, service

_MAX_CACHED = 8

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


def load(workspace_id: str, release_id: str) -> dict[str, Any]:
    """Return the parsed content document of one release (cached).

    Raises:
        KeyError: The release does not belong to this workspace.
        objects.ObjectStoreError: The object is missing or its digest does not match.
    """
    from ..common import workspace_context
    if workspace_id != (workspace_context.current_workspace().workspace_id or "default"):
        raise KeyError(release_id)
    key = (workspace_id, release_id)
    with _LOCK:
        cached = _CACHE.get(key)
    if cached is None:
        cached, _ = service.load_release_content(release_id)
        with _LOCK:
            if len(_CACHE) >= _MAX_CACHED and key not in _CACHE:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = cached
    # Only immutable content is cached. Source addresses and refs may change on rebind.
    from . import binding_store
    refs = binding_store.list_refs(workspace_id, release_id)
    if cached.get("entities") or cached.get("relations"):
        # Snapshot identity is not pinned. A compatible refresh must not mark saved mappings stale.
        from ..semantic import repository
        snapshots = {name: repository.latest_published_snapshot(name, join_overlay_rows=[])
                     for name in {row["source_name"] for row in refs}}
        for row in refs:
            snapshot = snapshots[row["source_name"]]
            if snapshot and int(snapshot.scope.get("binding_generation") or 1) == row["resolved_generation"]:
                row["resolved_snapshot_id"] = snapshot.snapshot_id
    return {"assets": protocol.runtime_assets(cached, workspace_id=workspace_id, binding_refs=refs)}


def rows(workspace_id: str, release_id: str, section: str) -> list[dict[str, Any]]:
    """Return the rows of one content section; an absent section is empty."""
    return list(load(workspace_id, release_id).get("assets", {}).get(section) or [])


def forget_workspace(workspace_id: str) -> None:
    """Drop cached entries of one workspace (元库被销毁重建时调用)."""
    with _LOCK:
        for key in [key for key in _CACHE if key[0] == workspace_id]:
            _CACHE.pop(key, None)


def current_rows(section: str, live_loader) -> list[dict[str, Any]]:
    """Read one semantic row section through the same source contract.

    The caller supplies only the live-table loader; the selection between the
    pinned Release content and live rows is centralized here.  Domain conversion
    remains the caller's normal row-to-model path.
    """
    from . import context

    pin = context.current()
    if pin is not None:
        return rows(pin[0], pin[1], section)
    return list(live_loader() or [])
