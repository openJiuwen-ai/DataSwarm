# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""产品会话绑定台账（dw_product_sessions）。

Session 是产品对话在知识引擎侧的固定绑定：`session_id → workspace_id + release_id`。
绑定成功后不可改绑；关闭幂等并保留墓碑（status=closed 的行不删除），迟到请求不复活、
不重绑。表结构见 deploy/schema/ddl/dw_product_sessions.ddl.*（双方言）。
"""

from __future__ import annotations

import json
import threading
from typing import Any

from ..common.meta_db import _connect, _exec, _fetch_one_dict, _now

_write_lock = threading.Lock()

_ensured_refs: set[str] = set()

STATUS_OPEN = "open"
STATUS_CLOSED = "closed"


def _resolve_meta_ref() -> str:
    from ..common import workspace_context

    try:
        return workspace_context.current_workspace().metadata_db_ref
    except workspace_context.WorkspaceContextError:
        from ..common.meta_db import META_DB_REF

        return META_DB_REF


def _ensure() -> None:
    from ..common.schema.ensure import ensure_system_schema

    ref = _resolve_meta_ref()
    if ref in _ensured_refs:
        return
    ensure_system_schema(ref)
    _ensured_refs.add(ref)


def forget_ensured(db_ref: str) -> None:
    """丢弃「该元库 schema 已就绪」的结论（元库文件被销毁时调用）。"""
    _ensured_refs.discard(db_ref)


def get_session(workspace_id: str, session_id: str) -> dict | None:
    """Return the session row bound in ``workspace_id``, or ``None``."""
    _ensure()
    conn = _connect()
    try:
        return _fetch_one_dict(
            conn, "SELECT * FROM dw_product_sessions WHERE workspace_id=? AND session_id=?",
            (workspace_id, session_id),
        )
    finally:
        conn.close()


def insert_session(conn, row: dict[str, Any]) -> None:
    """Insert one session row on ``conn`` (caller owns the transaction)."""
    _exec(
        conn,
        """INSERT INTO dw_product_sessions
           (session_id, workspace_id, release_id, status, closed_at, client_metadata_json, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (
            row["session_id"], row["workspace_id"], row.get("release_id"), STATUS_OPEN, None,
            json.dumps(row.get("client_metadata") or {}, ensure_ascii=False), row["created_at"], row["created_at"],
        ),
    )


def bind_release(conn, workspace_id: str, session_id: str, release_id: str) -> int:
    """Complete the one-time late binding of an unbound open session on ``conn``.

    Returns:
        The number of rows updated (0 when the session is bound already, closed or absent).
    """
    cursor = _exec(
        conn,
        "UPDATE dw_product_sessions SET release_id=?, updated_at=? "
        "WHERE workspace_id=? AND session_id=? AND release_id IS NULL AND status=?",
        (release_id, _now(), workspace_id, session_id, STATUS_OPEN),
    )
    return getattr(cursor, "rowcount", 0)


def close_session(workspace_id: str, session_id: str) -> dict | None:
    """Close a session (idempotent) and return the resulting row.

    Returns:
        The updated row, or ``None`` when the session does not exist in this workspace.
    """
    _ensure()
    with _write_lock:
        conn = _connect()
        try:
            _exec(
                conn,
                "UPDATE dw_product_sessions SET status=?, closed_at=?, updated_at=? "
                "WHERE workspace_id=? AND session_id=? AND status=?",
                (STATUS_CLOSED, _now(), _now(), workspace_id, session_id, STATUS_OPEN),
            )
            conn.commit()
            return _fetch_one_dict(
                conn, "SELECT * FROM dw_product_sessions WHERE workspace_id=? AND session_id=?",
                (workspace_id, session_id),
            )
        finally:
            conn.close()


def row_view(row: dict[str, Any]) -> dict[str, Any]:
    """Project a session row into the API view."""
    try:
        metadata = json.loads(row.get("client_metadata_json") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    return {
        "session_id": row["session_id"],
        "workspace_id": row["workspace_id"],
        "release_id": row.get("release_id"),
        "status": row.get("status") or STATUS_OPEN,
        "closed_at": row.get("closed_at"),
        "client_metadata": metadata if isinstance(metadata, dict) else {},
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
    }
