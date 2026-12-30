# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-local Release Binding DAO."""
from __future__ import annotations

import uuid
from typing import Any

from ..common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _now

READY = "ready"
UNBOUND = "unbound"


def _ensure() -> None:
    from ..common import workspace_context
    from ..common.schema.ensure import ensure_system_schema

    ensure_system_schema(workspace_context.current_workspace().metadata_db_ref)


def get(workspace_id: str, release_id: str) -> dict[str, Any] | None:
    _ensure()
    conn = _connect()
    try:
        return _fetch_one_dict(conn, "SELECT * FROM dw_workspace_release_bindings "
                                "WHERE workspace_id=? AND release_id=?", (workspace_id, release_id))
    finally:
        conn.close()


def list_refs(workspace_id: str, release_id: str, *, conn: Any = None) -> list[dict[str, Any]]:
    own = conn is None
    conn = conn or _connect()
    try:
        return _fetch_dicts(conn, "SELECT * FROM dw_workspace_release_binding_refs "
                              "WHERE workspace_id=? AND release_id=? ORDER BY ref_id", (workspace_id, release_id))
    finally:
        if own:
            conn.close()


def upsert(conn: Any, *, workspace_id: str, release_id: str, status: str,
           reason_code: str = "", reason_detail: str = "", bound_at: str | None = None) -> None:
    now = _now()
    existing = _fetch_one_dict(conn, "SELECT workspace_id FROM dw_workspace_release_bindings "
                               "WHERE workspace_id=? AND release_id=?", (workspace_id, release_id))
    values = (status, reason_code[:100], reason_detail[:1000], now, bound_at, now)
    if existing:
        _exec(conn, "UPDATE dw_workspace_release_bindings SET status=?,reason_code=?,reason_detail=?,"
                    "checked_at=?,bound_at=?,updated_at=? WHERE workspace_id=? AND release_id=?",
              (*values, workspace_id, release_id))
    else:
        _exec(conn, "INSERT INTO dw_workspace_release_bindings "
                    "(workspace_id,release_id,status,reason_code,reason_detail,checked_at,bound_at,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
              (workspace_id, release_id, status, reason_code[:100], reason_detail[:1000], now, bound_at, now, now))


def replace_refs(conn: Any, workspace_id: str, release_id: str, refs: list[dict[str, Any]]) -> None:
    _exec(conn, "DELETE FROM dw_workspace_release_binding_refs WHERE workspace_id=? AND release_id=?",
          (workspace_id, release_id))
    now = _now()
    for ref in refs:
        _exec(conn, "INSERT INTO dw_workspace_release_binding_refs "
                    "(workspace_id,release_id,ref_id,source_name,database_name,table_name,column_name,logical_type,"
                    "resolved_source_id,resolved_table_id,resolved_column_id,resolved_snapshot_id,resolved_generation,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (workspace_id, release_id, ref["ref_id"], ref["source_name"], ref.get("database", ""),
               ref.get("table", ""), ref.get("column", ""), ref.get("logical_type", ""),
               ref.get("resolved_source_id", ""), ref.get("resolved_table_id", ""),
               ref.get("resolved_column_id", ""), ref.get("resolved_snapshot_id", ""),
               ref.get("resolved_generation"), now))


def queue_job(conn: Any, workspace_id: str, release_id: str, event_id: str, error: str = "") -> str:
    job_id = f"rbj_{uuid.uuid4().hex[:20]}"
    now = _now()
    _exec(conn, "INSERT INTO dw_workspace_release_binding_jobs "
                "(job_id,workspace_id,release_id,event_id,status,attempts,last_error,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
          (job_id, workspace_id, release_id, event_id, "queued", 0, error[:1000], now, now))
    return job_id


def due_jobs(workspace_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    _ensure()
    conn = _connect()
    try:
        return _fetch_dicts(conn, "SELECT * FROM dw_workspace_release_binding_jobs WHERE workspace_id=? "
                              "AND status IN ('queued','retry') ORDER BY created_at LIMIT ?",
                              (workspace_id, max(1, min(limit, 100))))
    finally:
        conn.close()


def mark_job(job_id: str, status: str, *, error: str = "") -> None:
    _ensure()
    conn = _connect()
    try:
        _exec(conn, "UPDATE dw_workspace_release_binding_jobs SET status=?,attempts=attempts+1,last_error=?,"
                    "updated_at=? WHERE job_id=? AND status IN ('queued','retry')", (status, error[:1000], _now(), job_id))
        conn.commit()
    finally:
        conn.close()


def retry_invalidation(workspace_id: str, job: dict) -> None:
    """Claim and finish the original unbind atomically. Never rebind a changed address."""
    conn = _connect()
    try:
        cur = _exec(conn, "UPDATE dw_workspace_release_binding_jobs SET status='succeeded',attempts=attempts+1,"
                    "updated_at=? WHERE workspace_id=? AND job_id=? AND status IN ('queued','retry')",
                    (_now(), workspace_id, job["job_id"]))
        if cur.rowcount:
            _exec(conn, "UPDATE dw_workspace_release_bindings SET status='unbound',bound_at=NULL,"
                        "reason_code='PHYSICAL_REFERENCE_UNAVAILABLE',reason_detail=?,updated_at=? "
                        "WHERE workspace_id=? AND release_id=? AND status='ready'",
                  ("引用的物理对象已确认不可用", _now(), workspace_id, job["release_id"]))
        conn.commit()
    finally:
        conn.close()
