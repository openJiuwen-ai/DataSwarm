# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release 安装视图与 Workspace active 指针。"""
from __future__ import annotations

import json
from typing import Any

from ..common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _now

_ensured_refs: set[str] = set()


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


def ensure_schema() -> None:
    """确保当前元库已具备 Release 台账表（跨包公共入口；模块内直接用 `_ensure`）。"""
    _ensure()


def set_active(conn, workspace_id: str, release_id: str, *, set_by: str = "") -> None:
    """Point the workspace's active release at ``release_id`` on ``conn`` (caller owns the transaction)."""
    existing = _fetch_one_dict(
        conn, "SELECT workspace_id FROM dw_workspace_release_state WHERE workspace_id=?", (workspace_id,)
    )
    if existing:
        _exec(
            conn,
            "UPDATE dw_workspace_release_state SET active_release_id=?, set_at=?, set_by=? WHERE workspace_id=?",
            (release_id, _now(), set_by, workspace_id),
        )
    else:
        _exec(
            conn,
            "INSERT INTO dw_workspace_release_state (workspace_id, active_release_id, set_at, set_by) VALUES (?,?,?,?)",
            (workspace_id, release_id, _now(), set_by),
        )


def clear_active(conn, workspace_id: str) -> None:
    """Remove the workspace's active-release pointer row on ``conn`` (caller owns the transaction).

    The pointer column is ``NOT NULL`` and an absent row already means "no active release"
    (a workspace that never published), so clearing is a DELETE, not an UPDATE to NULL.
    """
    _exec(conn, "DELETE FROM dw_workspace_release_state WHERE workspace_id=?", (workspace_id,))


_JOIN = """FROM dw_workspace_releases r
    LEFT JOIN dw_workspace_release_bindings b ON b.workspace_id=r.workspace_id AND b.release_id=r.release_id
    LEFT JOIN dw_workspace_release_state s ON s.workspace_id=r.workspace_id"""
_SELECT = """SELECT r.*, COALESCE(b.status,'unbound') AS status, b.reason_code, b.reason_detail,
    s.active_release_id """ + _JOIN


def get_release(workspace_id: str, release_id: str) -> dict | None:
    _ensure()
    conn = _connect()
    try:
        return _fetch_one_dict(conn, _SELECT + " WHERE r.workspace_id=? AND r.release_id=?",
                               (workspace_id, release_id))
    finally:
        conn.close()


def get_active(workspace_id: str) -> dict | None:
    """Return the selection even when unbound; session creation must fail closed."""
    _ensure()
    conn = _connect()
    try:
        return _fetch_one_dict(conn, "SELECT active_release_id AS release_id FROM dw_workspace_release_state "
                               "WHERE workspace_id=?", (workspace_id,))
    finally:
        conn.close()


def list_releases(workspace_id: str, *, status: str | None, limit: int, offset: int) -> tuple[list[dict], int]:
    _ensure()
    where = " WHERE r.workspace_id=?"
    args = (workspace_id,)
    if status:
        where += " AND COALESCE(b.status,'unbound')=?"
        args += (status,)
    conn = _connect()
    try:
        count = _fetch_one_dict(conn, "SELECT COUNT(*) AS n " + _JOIN + where, args)
        rows = _fetch_dicts(conn, _SELECT + where + " ORDER BY r.created_at DESC,r.release_id DESC LIMIT ? OFFSET ?",
                            (*args, limit, offset))
        return [row_view(row) for row in rows], int(count["n"])
    finally:
        conn.close()


def row_view(row: dict[str, Any]) -> dict[str, Any]:
    result = {key: row[key] for key in ("workspace_id", "release_id", "content_digest", "status",
                                        "content_bytes", "created_at", "created_by")}
    return {**result, "asset_counts": json.loads(row["asset_counts_json"]),
            "binding_status": row["status"], "binding_reason_code": row["reason_code"] or "",
            "binding_reason_detail": row["reason_detail"] or "",
            "is_active": row["active_release_id"] == row["release_id"]}
