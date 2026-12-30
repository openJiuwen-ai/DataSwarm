# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""异步任务与制品台账的读写（dw_async_tasks / dw_artifacts）。

任务状态与租约由共享元数据库协调：任一副本在事务内以
``SELECT ... FOR UPDATE SKIP LOCKED``（MySQL）或 ``BEGIN IMMEDIATE``（SQLite）
原子认领 queued 或租约过期的 running 任务，递增 ``fencing_generation`` 并记录
owner/lease_until。终态写回都带 owner + fencing 条件，旧 worker 晚到不能覆盖
新结果。表结构见 ``deploy/schema/ddl/dw_async_tasks.ddl.*`` 与
``dw_artifacts.ddl.*``。
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from ..common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _is_sqlite_conn, _now

_write_lock = threading.Lock()
_ensured_refs: set[str] = set()

TASK_IMPORT = "release_import"
TASK_EXPORT = "release_export"

STATUS_AWAITING_UPLOAD = "awaiting_upload"
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_EXPIRED = "expired"

TERMINAL_STATUSES = frozenset({STATUS_SUCCEEDED, STATUS_FAILED, STATUS_EXPIRED})

ARTIFACT_READY = "ready"
ARTIFACT_EXPIRED = "expired"


def new_task_id() -> str:
    """Return a fresh task identity."""
    return f"task_{uuid.uuid4().hex[:16]}"


def new_artifact_id() -> str:
    """Return a fresh artifact identity."""
    return f"art_{uuid.uuid4().hex[:16]}"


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
    """Drop the cached schema-ready conclusion for one metadata DB."""
    _ensured_refs.discard(db_ref)


@contextmanager
def transaction() -> Iterator[Any]:
    """Run a block inside one metadata transaction (serialized on SQLite).

    Yields:
        The database connection; commit happens on normal exit and rollback on error.
    """
    with _write_lock:
        conn = _connect()
        try:
            _exec(conn, "BEGIN IMMEDIATE" if _is_sqlite_conn(conn) else "START TRANSACTION")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


def timestamp(value: datetime | None = None) -> str:
    """Format a tz-aware datetime as the repository's second-precision ISO timestamp."""
    moment = value or datetime.now().astimezone()
    return moment.astimezone().isoformat(timespec="seconds")


def future(seconds: int, *, now: datetime | None = None) -> str:
    """Return ``now + seconds`` in the repository timestamp format."""
    base = now or datetime.now().astimezone()
    return timestamp(base + timedelta(seconds=seconds))


def insert_task(conn: Any, row: dict[str, Any]) -> None:
    """Insert one task row on ``conn`` (caller owns the transaction)."""
    _exec(
        conn,
        """INSERT INTO dw_async_tasks
           (task_id, workspace_id, task_type, principal_id, request_digest, idempotency_key,
            status, lease_owner, lease_until, fencing_generation, attempt, input_ref,
            input_digest, input_bytes, declared_bytes, declared_digest, upload_token_hash,
            upload_expires_at, progress_json, result_kind, result_ref, error_code, error_message,
            created_at, updated_at, started_at, finished_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            row["task_id"], row["workspace_id"], row["task_type"], row.get("principal_id") or "",
            row.get("request_digest") or "", row.get("idempotency_key") or "", row["status"],
            row.get("lease_owner") or "", row.get("lease_until"), int(row.get("fencing_generation") or 0),
            int(row.get("attempt") or 0), row.get("input_ref") or "", row.get("input_digest") or "",
            int(row.get("input_bytes") or 0), int(row.get("declared_bytes") or 0),
            row.get("declared_digest") or "", row.get("upload_token_hash") or "",
            row.get("upload_expires_at"), json.dumps(row.get("progress") or {}, ensure_ascii=False),
            row.get("result_kind") or "", row.get("result_ref") or "", row.get("error_code") or "",
            row.get("error_message") or "", row.get("created_at") or _now(), row.get("updated_at") or _now(),
            row.get("started_at"), row.get("finished_at"),
        ),
    )


def get_task(task_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
    """Return one task row (optionally constrained to a workspace), or ``None``."""
    _ensure()
    conn = _connect()
    try:
        if workspace_id is None:
            return _fetch_one_dict(conn, "SELECT * FROM dw_async_tasks WHERE task_id=?", (task_id,))
        return _fetch_one_dict(conn, "SELECT * FROM dw_async_tasks WHERE task_id=? AND workspace_id=?",
                               (task_id, workspace_id))
    finally:
        conn.close()


def update_task_fields(conn: Any, task_id: str, fields: dict[str, Any]) -> int:
    """Update selected columns of one task on ``conn`` and return affected row count."""
    if not fields:
        return 0
    assignments: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        if key == "progress":
            assignments.append("progress_json=?")
            params.append(json.dumps(value or {}, ensure_ascii=False))
        else:
            assignments.append(f"{key}=?")
            params.append(value)
    params.append(task_id)
    cursor = _exec(conn, f"UPDATE dw_async_tasks SET {', '.join(assignments)} WHERE task_id=?", tuple(params))
    return int(getattr(cursor, "rowcount", 0) or 0)


def set_uploaded(task_id: str, *, digest: str, size: int, now: datetime | None = None) -> dict[str, Any] | None:
    """Record the uploaded package object for an awaiting_upload task.

    Returns:
        The updated row, or ``None`` when the task is not awaiting an upload.
    """
    _ensure()
    moment = timestamp(now)
    with transaction() as conn:
        cursor = _exec(
            conn,
            "UPDATE dw_async_tasks SET input_digest=?, input_bytes=?, updated_at=? "
            "WHERE task_id=? AND status=?",
            (digest, int(size), moment, task_id, STATUS_AWAITING_UPLOAD),
        )
        if int(getattr(cursor, "rowcount", 0) or 0) == 0:
            return None
        return _fetch_one_dict(conn, "SELECT * FROM dw_async_tasks WHERE task_id=?", (task_id,))


def mark_expired(task_id: str, *, reason: str, now: datetime | None = None,
                 from_statuses: tuple[str, ...] = (STATUS_AWAITING_UPLOAD,)) -> dict[str, Any] | None:
    """Move an unfinished task to the terminal ``expired`` state (idempotent when already expired)."""
    _ensure()
    moment = timestamp(now)
    placeholders = ",".join("?" * len(from_statuses))
    with transaction() as conn:
        _exec(
            conn,
            f"UPDATE dw_async_tasks SET status=?, error_code=?, error_message=?, updated_at=?, finished_at=? "
            f"WHERE task_id=? AND status IN ({placeholders})",
            (STATUS_EXPIRED, "UPLOAD_TARGET_EXPIRED", reason[:1000], moment, moment, task_id, *from_statuses),
        )
        return _fetch_one_dict(conn, "SELECT * FROM dw_async_tasks WHERE task_id=?", (task_id,))


def claim_next_task(owner: str, *, lease_seconds: int = 60, workspace_id: str | None = None,
                    task_type: str | None = None, now: datetime | None = None) -> dict[str, Any] | None:
    """Atomically claim one queued or lease-expired running task.

    Args:
        owner: Unique worker identity written to the lease.
        lease_seconds: Lease duration from ``now``.
        workspace_id: Optional workspace filter.
        task_type: Optional task type filter.
        now: Optional clock for deterministic tests.

    Returns:
        The claimed task row (with incremented ``fencing_generation``), or ``None``.
    """
    _ensure()
    moment = now or datetime.now().astimezone()
    now_text = timestamp(moment)
    lease_until = timestamp(moment + timedelta(seconds=lease_seconds))
    conditions = ["(status=? OR (status=? AND (lease_until IS NULL OR lease_until <= ?)))"]
    params: list[Any] = [STATUS_QUEUED, STATUS_RUNNING, now_text]
    if workspace_id is not None:
        conditions.append("workspace_id=?")
        params.append(workspace_id)
    if task_type is not None:
        conditions.append("task_type=?")
        params.append(task_type)
    where = " AND ".join(conditions)
    with transaction() as conn:
        lock = "" if _is_sqlite_conn(conn) else " FOR UPDATE SKIP LOCKED"
        row = _fetch_one_dict(
            conn,
            f"SELECT task_id FROM dw_async_tasks WHERE {where} ORDER BY created_at, task_id LIMIT 1{lock}",
            tuple(params),
        )
        if row is None:
            return None
        updated = _exec(
            conn,
            "UPDATE dw_async_tasks SET status=?, lease_owner=?, lease_until=?, "
            "fencing_generation=fencing_generation+1, attempt=attempt+1, "
            "started_at=COALESCE(started_at, ?), updated_at=? WHERE task_id=? AND " + where,
            (STATUS_RUNNING, owner, lease_until, now_text, now_text, row["task_id"], *params),
        )
        if int(getattr(updated, "rowcount", 0) or 0) == 0:
            return None
        return _fetch_one_dict(conn, "SELECT * FROM dw_async_tasks WHERE task_id=?", (row["task_id"],))


def finish_claimed_task(
    conn: Any, task_id: str, *, owner: str, fencing_generation: int, status: str,
    result_kind: str = "", result_ref: str = "", error_code: str = "", error_message: str = "",
    progress: dict[str, Any] | None = None, now: datetime | None = None,
) -> int:
    """Write a terminal state on ``conn`` only when ``owner`` still holds ``fencing_generation``.

    Returns:
        Affected row count; 0 means the lease was fenced off and the caller must not commit results.
    """
    moment = timestamp(now)
    cursor = _exec(
        conn,
        "UPDATE dw_async_tasks SET status=?, lease_until=NULL, result_kind=?, result_ref=?, "
        "error_code=?, error_message=?, progress_json=?, finished_at=?, updated_at=? "
        "WHERE task_id=? AND status=? AND lease_owner=? AND fencing_generation=?",
        (
            status, result_kind, result_ref, error_code, error_message[:1000],
            json.dumps(progress or {}, ensure_ascii=False), moment, moment,
            task_id, STATUS_RUNNING, owner, int(fencing_generation),
        ),
    )
    return int(getattr(cursor, "rowcount", 0) or 0)


def release_claimed_task(task_id: str, *, owner: str, fencing_generation: int,
                         error_code: str = "", error_message: str = "", retry: bool = True,
                         now: datetime | None = None) -> int:
    """Return a claimed task for retry (queued) or finalize it as failed."""
    moment = timestamp(now)
    with transaction() as conn:
        if retry:
            cursor = _exec(
                conn,
                "UPDATE dw_async_tasks SET status=?, lease_owner='', lease_until=NULL, error_code=?, "
                "error_message=?, updated_at=? WHERE task_id=? AND status=? AND lease_owner=? "
                "AND fencing_generation=?",
                (STATUS_QUEUED, error_code, error_message[:1000], moment, task_id,
                 STATUS_RUNNING, owner, int(fencing_generation)),
            )
        else:
            cursor = _exec(
                conn,
                "UPDATE dw_async_tasks SET status=?, lease_owner='', lease_until=NULL, error_code=?, "
                "error_message=?, updated_at=? WHERE task_id=? AND status=? AND lease_owner=? "
                "AND fencing_generation=?",
                (STATUS_FAILED, error_code, error_message[:1000], moment, task_id,
                 STATUS_RUNNING, owner, int(fencing_generation)),
            )
        return int(getattr(cursor, "rowcount", 0) or 0)


def transition_task(task_id: str, *, from_statuses: tuple[str, ...], fields: dict[str, Any],
                    now: datetime | None = None) -> dict[str, Any] | None:
    """Atomically move a task from one of ``from_statuses`` to the status in ``fields``."""
    _ensure()
    moment = timestamp(now)
    assignments: list[str] = []
    params: list[Any] = []
    for key, value in {**fields, "updated_at": moment}.items():
        if key == "progress":
            assignments.append("progress_json=?")
            params.append(json.dumps(value or {}, ensure_ascii=False))
        else:
            assignments.append(f"{key}=?")
            params.append(value)
    placeholders = ",".join("?" * len(from_statuses))
    with transaction() as conn:
        cursor = _exec(
            conn,
            f"UPDATE dw_async_tasks SET {', '.join(assignments)} "
            f"WHERE task_id=? AND status IN ({placeholders})",
            tuple(params) + (task_id, *from_statuses),
        )
        if int(getattr(cursor, "rowcount", 0) or 0) == 0:
            return None
        return _fetch_one_dict(conn, "SELECT * FROM dw_async_tasks WHERE task_id=?", (task_id,))


def referenced_keys() -> set[str]:
    """Return object keys referenced by durable records in the current metadata DB."""
    _ensure()
    conn = _connect()
    try:
        return referenced_object_keys(conn)
    finally:
        conn.close()


def referenced_object_keys(conn: Any) -> set[str]:
    """Return object keys still referenced by releases, ready artifacts or active tasks."""
    keys: set[str] = set()
    for row in _fetch_dicts(conn, "SELECT content_digest FROM dw_workspace_releases"):
        if row.get("content_digest"):
            keys.add(str(row["content_digest"]))
    for row in _fetch_dicts(conn, "SELECT object_key FROM dw_artifacts WHERE status=?", (ARTIFACT_READY,)):
        if row.get("object_key"):
            keys.add(str(row["object_key"]))
    for row in _fetch_dicts(
        conn,
        "SELECT input_digest FROM dw_async_tasks WHERE status IN (?,?,?) AND input_digest != ''",
        (STATUS_AWAITING_UPLOAD, STATUS_QUEUED, STATUS_RUNNING),
    ):
        if row.get("input_digest"):
            keys.add(str(row["input_digest"]))
    return keys


def object_referenced(conn: Any, object_key: str, *, exclude_artifact_id: str = "") -> bool:
    """Return whether ``object_key`` is still referenced by any immutable object or active task."""
    if not object_key:
        return False
    if _fetch_one_dict(conn, "SELECT 1 AS x FROM dw_workspace_releases WHERE content_digest=? LIMIT 1",
                       (object_key,)):
        return True
    artifact_sql = "SELECT 1 AS x FROM dw_artifacts WHERE object_key=? AND status=?"
    params: tuple[Any, ...] = (object_key, ARTIFACT_READY)
    if exclude_artifact_id:
        artifact_sql += " AND artifact_id<>?"
        params += (exclude_artifact_id,)
    if _fetch_one_dict(conn, artifact_sql + " LIMIT 1", params):
        return True
    return bool(_fetch_one_dict(
        conn,
        "SELECT 1 AS x FROM dw_async_tasks WHERE input_digest=? AND status IN (?,?,?) LIMIT 1",
        (object_key, STATUS_AWAITING_UPLOAD, STATUS_QUEUED, STATUS_RUNNING),
    ))


def task_view(row: dict[str, Any]) -> dict[str, Any]:
    """Project a task row into the ``/v1`` Task representation."""
    try:
        progress = json.loads(row.get("progress_json") or "{}")
    except (TypeError, ValueError):
        progress = {}
    error = None
    if row.get("error_code") or row.get("error_message"):
        error = {"code": str(row.get("error_code") or "TASK_FAILED"),
                 "message": str(row.get("error_message") or "")}
    return {
        "task_id": row["task_id"],
        "task_type": row["task_type"],
        "workspace_id": row["workspace_id"],
        "status": row["status"],
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
        "progress": progress if isinstance(progress, dict) else {},
        "result_ref": row.get("result_ref") or None,
        "result_kind": row.get("result_kind") or None,
        "error": error,
        "principal_id": row.get("principal_id") or "",
        "input_bytes": int(row.get("input_bytes") or 0),
        "declared_bytes": int(row.get("declared_bytes") or 0),
        "upload_expires_at": row.get("upload_expires_at"),
    }


# ==========================================================================
# Artifacts
# ==========================================================================


def insert_artifact(conn: Any, row: dict[str, Any]) -> None:
    """Insert one artifact row on ``conn`` (caller owns the transaction)."""
    _exec(
        conn,
        """INSERT INTO dw_artifacts
           (artifact_id, workspace_id, task_id, kind, content_type, size_bytes, sha256, object_key,
            status, expires_at, created_by, created_at, expired_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            row["artifact_id"], row["workspace_id"], row.get("task_id") or "",
            row.get("kind") or "release_export", row.get("content_type") or "application/zip",
            int(row.get("size_bytes") or 0), row.get("sha256") or "", row.get("object_key") or "",
            row.get("status") or ARTIFACT_READY, row["expires_at"], row.get("created_by") or "",
            row.get("created_at") or _now(), row.get("expired_at"),
        ),
    )


def get_artifact_row(artifact_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
    """Return one artifact row, optionally constrained to a workspace."""
    _ensure()
    conn = _connect()
    try:
        if workspace_id is None:
            return _fetch_one_dict(conn, "SELECT * FROM dw_artifacts WHERE artifact_id=?", (artifact_id,))
        return _fetch_one_dict(conn, "SELECT * FROM dw_artifacts WHERE artifact_id=? AND workspace_id=?",
                               (artifact_id, workspace_id))
    finally:
        conn.close()


def list_expired_artifacts(*, now: datetime | None = None, limit: int = 100) -> list[dict[str, Any]]:
    """Return ready artifacts whose ``expires_at`` is at or before ``now``."""
    _ensure()
    moment = timestamp(now)
    conn = _connect()
    try:
        return _fetch_dicts(
            conn,
            "SELECT * FROM dw_artifacts WHERE status=? AND expires_at<=? ORDER BY expires_at, artifact_id LIMIT ?",
            (ARTIFACT_READY, moment, limit),
        )
    finally:
        conn.close()


def mark_artifact_expired(artifact_id: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Mark one artifact expired (idempotent) and return its row."""
    _ensure()
    moment = timestamp(now)
    with transaction() as conn:
        _exec(
            conn,
            "UPDATE dw_artifacts SET status=?, expired_at=? WHERE artifact_id=? AND status=?",
            (ARTIFACT_EXPIRED, moment, artifact_id, ARTIFACT_READY),
        )
        return _fetch_one_dict(conn, "SELECT * FROM dw_artifacts WHERE artifact_id=?", (artifact_id,))


def artifact_view(row: dict[str, Any]) -> dict[str, Any]:
    """Project an artifact row into the public metadata view (never exposes object keys)."""
    return {
        "artifact_id": row["artifact_id"],
        "workspace_id": row["workspace_id"],
        "task_id": row.get("task_id") or None,
        "kind": row.get("kind") or "release_export",
        "content_type": row.get("content_type") or "application/zip",
        "size_bytes": int(row.get("size_bytes") or 0),
        "sha256": row.get("sha256") or "",
        "status": row.get("status") or ARTIFACT_READY,
        "expires_at": row.get("expires_at") or "",
        "created_by": row.get("created_by") or "",
        "created_at": row.get("created_at") or "",
        "expired_at": row.get("expired_at"),
    }
