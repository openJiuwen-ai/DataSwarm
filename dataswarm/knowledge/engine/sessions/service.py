# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""产品会话绑定的业务规则（设计《02-EDKE接口与执行上下文》§3.2）。

- 创建时可以带 release（立即固定），也可以不带（纯对话用；知识消费请求会被拒绝，
  直到一次性补绑定）——个人版没有发布过任何 Release 时不影响 agent 对话。
- 绑定一旦成立不可改：同 ID 同绑定幂等返回；同 ID 换绑定是冲突。
- 关闭幂等，墓碑保留：关闭后的同 ID 创建/补绑一律拒绝，不复活、不重绑。
"""

from __future__ import annotations

import threading
from typing import Any

from ..common import workspace_context
from ..common.meta_db import _connect, _exec, _is_sqlite_conn, _now
from . import store

_write_lock = threading.Lock()


class SessionNotFound(KeyError):
    """会话不存在或不属于当前工作空间。"""


class SessionClosedError(ValueError):
    """会话已关闭：墓碑命中，不能复活或重绑。"""


class BindingMismatchError(ValueError):
    """请求的 Release 与会话已固定的版本不一致。"""


class SessionUnboundError(ValueError):
    """会话未固定任何 Release，不能消费知识。"""


class ReleaseUnavailableError(ValueError):
    """目标 Release 不存在或已失效。"""

    def __init__(self, release_id: str, reason: str) -> None:
        super().__init__(f"Release {release_id} {reason}")
        self.release_id = release_id
        self.reason = reason


def _workspace_id() -> str:
    return workspace_context.current_workspace().workspace_id


def _check_release(release_id: str) -> dict[str, Any]:
    """Return the release row of the current workspace, or raise :class:`ReleaseUnavailableError`."""
    from ..release import binding_store, install_store

    workspace_id = _workspace_id()
    installed = install_store.get(workspace_id, release_id)
    if installed is None:
        raise ReleaseUnavailableError(release_id, "不存在或未安装到这个工作空间")
    binding = binding_store.get(workspace_id, release_id)
    if binding is None or binding.get("status") != binding_store.READY:
        raise ReleaseUnavailableError(release_id, "当前无法绑定目标 Workspace")
    return installed


def _tx(apply) -> None:
    with _write_lock:
        conn = _connect()
        try:
            _exec(conn, "BEGIN IMMEDIATE" if _is_sqlite_conn(conn) else "START TRANSACTION")
            apply(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


def bind_session(session_id: str, *, release_id: str | None = None,
                 client_metadata: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
    """Create or complete the binding of one product session.

    Args:
        session_id: The stable product session id chosen by the upstream (host/BFF).
        release_id: Optional release to pin now; an unbound open session may be bound exactly once.
        client_metadata: Caller metadata kept for display; never used for authorization.

    Returns:
        The session view and whether this call created the row.

    Raises:
        SessionClosedError: The id belongs to a closed session (tombstone).
        BindingMismatchError: The session is already pinned to a different release.
        ReleaseUnavailableError: The requested release does not exist or is invalid.
    """
    store._ensure()
    workspace_id = _workspace_id()
    existing = store.get_session(workspace_id, session_id)
    if existing is not None:
        view = store.row_view(existing)
        pinned = view["release_id"]
        if view["status"] == store.STATUS_CLOSED:
            raise SessionClosedError(session_id)
        if pinned is not None:
            if release_id is not None and release_id != pinned:
                raise BindingMismatchError(f"会话已固定 {pinned}，不能改绑为 {release_id}")
            return view, False
        if release_id is None:
            return view, False
        _check_release(release_id)

        def apply(conn) -> None:
            updated = store.bind_release(conn, workspace_id, session_id, release_id)
            if not updated:  # 并发下已被绑定/关闭：按规则重判
                raise BindingMismatchError("会话刚刚被其他请求绑定或关闭")

        _tx(apply)
        refreshed = store.get_session(workspace_id, session_id)
        return store.row_view(refreshed or existing), False
    if release_id is not None:
        _check_release(release_id)
    row = {
        "session_id": session_id,
        "workspace_id": workspace_id,
        "release_id": release_id,
        "client_metadata": client_metadata or {},
        "created_at": _now(),
    }

    def apply_insert(conn) -> None:
        store.insert_session(conn, row)

    _tx(apply_insert)
    return store.row_view(row), True


def get_session(session_id: str) -> dict[str, Any] | None:
    """Return the session view of the current workspace, or ``None``."""
    store._ensure()
    row = store.get_session(_workspace_id(), session_id)
    return None if row is None else store.row_view(row)


def close_session(session_id: str) -> dict[str, Any] | None:
    """Close one session (idempotent); returns the view, or ``None`` when absent."""
    store._ensure()
    row = store.close_session(_workspace_id(), session_id)
    return None if row is None else store.row_view(row)


def verify_pin(workspace_id: str, session_id: str, release_id: str) -> dict[str, Any]:
    """Check that an open session pins exactly ``release_id``; return its view.

    Raises:
        SessionNotFound: No such session in this workspace.
        SessionClosedError: The session is closed; late requests must not revive it.
        SessionUnboundError: The session never pinned a release.
        BindingMismatchError: The session pins a different release.
    """
    store._ensure()
    row = store.get_session(workspace_id, session_id)
    if row is None:
        raise SessionNotFound(session_id)
    view = store.row_view(row)
    if view["status"] == store.STATUS_CLOSED:
        raise SessionClosedError(session_id)
    if view["release_id"] is None:
        raise SessionUnboundError(session_id)
    if view["release_id"] != release_id:
        raise BindingMismatchError(f"会话固定 {view['release_id']}，请求的是 {release_id}")
    return view
