# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-scoped transactional analysis state; no remote work under locks."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from typing import Any, Iterator
from threading import Lock

from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_one_dict, _is_sqlite_conn
from dataswarm.knowledge.engine.common import workspace_context

_ensured: set[str] = set()
_ensure_lock = Lock()
logger = logging.getLogger(__name__)


def _notify_committed(state: dict[str, Any], owner_session_id: str) -> None:
    """A notification failure cannot turn an already committed action into a failure."""
    from .notify import publish

    try:
        publish(state, owner_session_id)
    except Exception:
        logger.debug("analysis notification enqueue failed; state committed", exc_info=True)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure() -> None:
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ref = workspace_context.current_workspace().metadata_db_ref
    with _ensure_lock:
        if ref not in _ensured:
            ensure_system_schema(ref)
            _ensured.add(ref)


def create(state: dict[str, Any], owner_session_id: str = "") -> None:
    """Create an analysis owned by the authenticated workspace and session."""
    _ensure()
    conn = _connect()
    try:
        _exec(
            conn,
            "INSERT INTO dw_analysis_sessions "
            "(analysis_id,workspace_id,owner_session_id,state_json,revision,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                state["analysis_id"],
                workspace_context.current_workspace().workspace_id or "default",
                owner_session_id,
                json.dumps(state, ensure_ascii=False),
                0,
                now(),
                now(),
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    _notify_committed(state, owner_session_id)


def get(analysis_id: str) -> dict[str, Any]:
    """Read current workspace state without generating events or executing work."""
    _ensure()
    conn = _connect()
    try:
        row = _fetch_one_dict(
            conn,
            "SELECT state_json FROM dw_analysis_sessions WHERE analysis_id=? AND workspace_id=?",
            (analysis_id, workspace_context.current_workspace().workspace_id or "default"),
        )
        if row is None:
            raise ValueError("analysis not found in current workspace")
        return json.loads(row["state_json"])
    finally:
        conn.close()


@contextmanager
def mutate(analysis_id: str) -> Iterator[dict[str, Any]]:
    """Serialize short state mutations across processes on SQLite and MySQL."""
    _ensure()
    conn = _connect()
    try:
        sqlite = _is_sqlite_conn(conn)
        if sqlite:
            _exec(conn, "BEGIN IMMEDIATE")
        else:
            conn.begin()
        row = _fetch_one_dict(
            conn,
            "SELECT state_json,revision,owner_session_id FROM dw_analysis_sessions "
            "WHERE analysis_id=? AND workspace_id=?" + ("" if sqlite else " FOR UPDATE"),
            (analysis_id, workspace_context.current_workspace().workspace_id or "default"),
        )
        if row is None:
            raise ValueError("analysis not found in current workspace")
        state = json.loads(row["state_json"])
        yield state
        state["revision"] = int(row["revision"]) + 1
        _exec(
            conn,
            "UPDATE dw_analysis_sessions SET state_json=?,revision=?,updated_at=? "
            "WHERE analysis_id=? AND workspace_id=?",
            (
                json.dumps(state, ensure_ascii=False, default=str),
                state["revision"],
                now(),
                analysis_id,
                workspace_context.current_workspace().workspace_id or "default",
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    _notify_committed(state, str(row.get("owner_session_id") or ""))


def list_states(limit: int = 50, *, owner_session_id: str = "") -> list[dict[str, Any]]:
    """List bounded workspace-owned analyses for the read-only trace view."""
    from dataswarm.knowledge.engine.common.meta_db import _fetch_dicts

    _ensure()
    conn = _connect()
    try:
        clause = " AND owner_session_id=?" if owner_session_id else ""
        args: tuple = (workspace_context.current_workspace().workspace_id or "default",)
        if owner_session_id:
            args += (owner_session_id,)
        order = "created_at DESC,analysis_id DESC" if owner_session_id else "updated_at DESC"
        rows = _fetch_dicts(
            conn,
            "SELECT state_json FROM dw_analysis_sessions WHERE workspace_id=? "
            + clause
            + " ORDER BY "
            + order
            + " LIMIT ?",
            (*args, min(max(limit, 1), 100)),
        )
        return [json.loads(row["state_json"]) for row in rows]
    finally:
        conn.close()
