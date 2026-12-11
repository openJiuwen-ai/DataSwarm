# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cross-process query ownership; result publication is fenced by an owner token."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import time
from typing import Iterator
import uuid

from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_one_dict, _is_sqlite_conn
from dataswarm.knowledge.engine.common import workspace_context

from . import task_store


@contextmanager
def _locked(analysis_id: str, key: str) -> Iterator[tuple]:
    # Lock the existing session before looking up a possibly absent query row.
    # This avoids both insert races and MySQL gap-lock upgrade deadlocks.
    task_store._ensure()
    conn = _connect()
    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    identity = (workspace_id, analysis_id, key)
    try:
        sqlite = _is_sqlite_conn(conn)
        _exec(conn, "BEGIN IMMEDIATE") if sqlite else conn.begin()
        session = _fetch_one_dict(conn, "SELECT analysis_id FROM dw_analysis_sessions "
                                  "WHERE workspace_id=? AND analysis_id=?" + ("" if sqlite else " FOR UPDATE"),
                                  identity[:2])
        if session is None:
            raise ValueError("analysis not found in current workspace")
        row = _fetch_one_dict(conn, "SELECT * FROM dw_analysis_query_runs "
                              "WHERE workspace_id=? AND analysis_id=? AND query_key=?", identity)
        yield conn, row, identity
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def acquire(analysis_id: str, key: str, deadline: float, max_age: int) -> dict:
    """Atomically return an existing execution or create its sole owner."""
    now = time.time()
    with _locked(analysis_id, key) as (conn, row, identity):
        if row and row["status"] == "running" and row["lease_until"] <= now:
            _exec(conn, "UPDATE dw_analysis_query_runs SET status='indeterminate' "
                  "WHERE workspace_id=? AND analysis_id=? AND query_key=?", identity)
            row["status"] = "indeterminate"
        if row and (row["status"] != "succeeded" or row["expires_at"] > now):
            return {**row, "execute": False}
        query_id, token = uuid.uuid4().hex, uuid.uuid4().hex
        if row:
            _exec(conn, "DELETE FROM dw_analysis_query_runs "
                  "WHERE workspace_id=? AND analysis_id=? AND query_key=?", identity)
        _exec(conn, "INSERT INTO dw_analysis_query_runs "
              "(workspace_id,analysis_id,query_key,query_id,owner_token,status,lease_until,expires_at) "
              "VALUES (?,?,?,?,?,'running',?,?)",
              (*identity, query_id, token, min(now + 300, deadline), min(now + max_age, deadline)))
        return {"execute": True, "query_id": query_id, "owner_token": token, "status": "running"}


def heartbeat(analysis_id: str, key: str, token: str, deadline: float) -> bool:
    """Renew a live physical execution without extending the analysis deadline."""
    with _locked(analysis_id, key) as (conn, row, identity):
        if (not row or row["owner_token"] != token or row["status"] != "running"
                or row["lease_until"] <= time.time()):
            return False
        _exec(conn, "UPDATE dw_analysis_query_runs SET lease_until=? "
              "WHERE workspace_id=? AND analysis_id=? AND query_key=?",
              (min(time.time() + 300, deadline), *identity))
        return True


def publish(analysis_id: str, key: str, token: str, payload: str, status: str, max_age: int) -> bool:
    """Publish once; a lost or expired owner cannot replace a later result."""
    with _locked(analysis_id, key) as (conn, row, identity):
        if (not row or row["owner_token"] != token or row["status"] != "running"
                or row["lease_until"] <= time.time()):
            return False
        _exec(conn, "UPDATE dw_analysis_query_runs SET status=?,result_json=?,result_hash=?,expires_at=? "
              "WHERE workspace_id=? AND analysis_id=? AND query_key=?",
              (status, payload, hashlib.sha256(payload.encode()).hexdigest(), time.time() + max_age, *identity))
        return True


def release_unexecuted(analysis_id: str, key: str, token: str) -> None:
    """Release a fenced owner when task-local admission prevented SQL execution."""
    with _locked(analysis_id, key) as (conn, row, identity):
        if row and row["owner_token"] == token and row["status"] == "running":
            _exec(conn, "DELETE FROM dw_analysis_query_runs WHERE workspace_id=? AND analysis_id=? AND query_key=?",
                  identity)
