# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""异步任务 worker：租约认领、fencing 提交与导入/导出执行（G8）。

多副本安全依赖元数据库的原子认领与 fencing 条件写回：
- 认领 queued 或租约过期的 running 任务，递增 ``fencing_generation`` 并写 lease；
- 导入成功时 Release 行与 Task succeeded 在同一事务提交，SQL 带 owner 与
  fencing 条件，旧 worker 晚到更新 0 行即回滚，不覆盖新结果；
- 失败直接落 Task failed + 脱敏错误摘要；任务不能复活，修正后须新建任务。
"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import uuid
from contextvars import Token
from datetime import datetime
from typing import Any

from ..common import workspace_context
from ..release import archive, objects
from ..release import service as release_service
from ..release.store import ensure_schema as ensure_release_store
from . import service as task_service
from . import store

logger = logging.getLogger(__name__)


def default_owner() -> str:
    """Return a process/instance-scoped lease owner identity."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _fail_claimed(task: dict[str, Any], *, owner: str, code: str, message: str,
                  now: datetime | None = None) -> int:
    with store.transaction() as conn:
        return store.finish_claimed_task(
            conn, task["task_id"], owner=owner, fencing_generation=int(task["fencing_generation"]),
            status=store.STATUS_FAILED, error_code=code, error_message=message[:1000],
            progress={"phase": "failed", "percent": 100}, now=now,
        )


def _enter_task_workspace(task: dict[str, Any]) -> Token[str | None] | None:
    """Enter the task's workspace; returns the reset token or ``None`` when already inside."""
    current = workspace_context.current_workspace()
    if current.workspace_id == task["workspace_id"]:
        return None
    context = workspace_context.resolve(task["workspace_id"])
    return workspace_context.set_current(context.workspace_id)


def _run_import(task: dict[str, Any], *, owner: str, now: datetime) -> dict[str, Any] | None:
    token = None
    try:
        token = _enter_task_workspace(task)
    except Exception as exc:  # noqa: BLE001 - 工作空间不可达属于任务失败
        _fail_claimed(task, owner=owner, code="WORKSPACE_NOT_FOUND", message=f"工作空间不可用: {type(exc).__name__}",
                      now=now)
        return store.get_task(task["task_id"])
    try:
        ensure_release_store()
        try:
            data = objects.read_object(str(task.get("input_digest") or ""))
            package = archive.unpack_release(data)
        except archive.PackageFormatError as exc:
            _fail_claimed(task, owner=owner, code="VALIDATION_FAILED", message="; ".join(exc.issues), now=now)
            return store.get_task(task["task_id"])
        except objects.ObjectStoreError as exc:
            _fail_claimed(task, owner=owner, code="OBJECT_STORAGE_UNAVAILABLE", message=str(exc), now=now)
            return store.get_task(task["task_id"])
        fence = {
            "task_id": task["task_id"],
            "owner": owner,
            "fencing_generation": int(task["fencing_generation"]),
            "now": now,
        }
        try:
            release_service.import_release(package, created_by=str(task.get("principal_id") or ""), task=fence)
        except release_service.TaskFenceLost:
            logger.warning("[tasks] import fence lost task=%s owner=%s", task["task_id"], owner)
            return store.get_task(task["task_id"])
        except release_service.ContentValidationError as exc:
            _fail_claimed(task, owner=owner, code="VALIDATION_FAILED", message=str(exc), now=now)
        except objects.ObjectStoreError as exc:
            _fail_claimed(task, owner=owner, code="OBJECT_STORAGE_UNAVAILABLE", message=str(exc), now=now)
        except Exception as exc:
            logger.exception("[tasks] import task failed unexpectedly task=%s", task["task_id"])
            _fail_claimed(task, owner=owner, code="INTERNAL_ERROR",
                          message=f"导入任务执行失败: {type(exc).__name__}", now=now)
        return store.get_task(task["task_id"])
    finally:
        if token is not None:
            workspace_context.reset(token)


def _run_export(task: dict[str, Any], *, owner: str, now: datetime) -> dict[str, Any] | None:
    token = None
    try:
        token = _enter_task_workspace(task)
    except Exception as exc:  # noqa: BLE001 - 工作空间解析异常均落任务失败
        _fail_claimed(task, owner=owner, code="WORKSPACE_NOT_FOUND", message=f"工作空间不可用: {type(exc).__name__}",
                      now=now)
        return store.get_task(task["task_id"])
    try:
        ensure_release_store()
        release_id = str(task.get("input_ref") or "")
        try:
            parsed, _row = release_service.load_release_content(release_id)
        except KeyError:
            _fail_claimed(task, owner=owner, code="RELEASE_NOT_FOUND", message="要导出的 Release 不存在", now=now)
            return store.get_task(task["task_id"])
        except objects.ObjectStoreError as exc:
            _fail_claimed(task, owner=owner, code="OBJECT_STORAGE_UNAVAILABLE", message=str(exc), now=now)
            return store.get_task(task["task_id"])
        zip_bytes = archive.package_release(parsed)
        object_key = hashlib.sha256(zip_bytes).hexdigest()
        try:
            objects.write_object(object_key, zip_bytes)
        except objects.ObjectStoreError as exc:
            _fail_claimed(task, owner=owner, code="OBJECT_STORAGE_UNAVAILABLE", message=str(exc), now=now)
            return store.get_task(task["task_id"])
        artifact_id = store.new_artifact_id()
        artifact = {
            "artifact_id": artifact_id,
            "workspace_id": task["workspace_id"],
            "task_id": task["task_id"],
            "kind": "release_export",
            "content_type": "application/zip",
            "size_bytes": len(zip_bytes),
            "sha256": object_key,
            "object_key": object_key,
            "status": store.ARTIFACT_READY,
            "expires_at": store.future(task_service.ARTIFACT_TTL_S, now=now),
            "created_by": str(task.get("principal_id") or ""),
            "created_at": store.timestamp(now),
        }
        try:
            with store.transaction() as conn:
                store.insert_artifact(conn, artifact)
                updated = store.finish_claimed_task(
                    conn, task["task_id"], owner=owner, fencing_generation=int(task["fencing_generation"]),
                    status=store.STATUS_SUCCEEDED, result_kind="artifact", result_ref=artifact_id,
                    progress={"phase": "succeeded", "percent": 100}, now=now,
                )
                if updated == 0:
                    raise release_service.TaskFenceLost(task["task_id"])
        except release_service.TaskFenceLost:
            logger.warning("[tasks] export fence lost task=%s owner=%s", task["task_id"], owner)
        except Exception as exc:
            logger.exception("[tasks] export task failed unexpectedly task=%s", task["task_id"])
            _fail_claimed(task, owner=owner, code="INTERNAL_ERROR",
                          message=f"导出任务执行失败: {type(exc).__name__}", now=now)
        return store.get_task(task["task_id"])
    finally:
        if token is not None:
            workspace_context.reset(token)


def run_once(*, owner: str | None = None, lease_seconds: int = task_service.LEASE_SECONDS,
             workspace_id: str | None = None, task_type: str | None = None,
             now: datetime | None = None) -> dict[str, Any] | None:
    """Claim and execute at most one task; return its resulting task row (or ``None``)."""
    owner_id = owner or default_owner()
    moment = now or datetime.now().astimezone()
    task = store.claim_next_task(
        owner_id, lease_seconds=lease_seconds, workspace_id=workspace_id, task_type=task_type, now=moment,
    )
    if task is None:
        return None
    if task["task_type"] == store.TASK_IMPORT:
        return _run_import(task, owner=owner_id, now=moment)
    if task["task_type"] == store.TASK_EXPORT:
        return _run_export(task, owner=owner_id, now=moment)
    _fail_claimed(task, owner=owner_id, code="TASK_TYPE_UNSUPPORTED",
                  message=f"不支持的任务类型: {task['task_type']}", now=moment)
    return store.get_task(task["task_id"])


def tick(*, workspace_id: str | None = None, now: datetime | None = None,
         limit: int = 10) -> list[dict[str, Any]]:
    """Process up to ``limit`` runnable tasks in the current metadata DB."""
    outcomes: list[dict[str, Any]] = []
    moment = now or datetime.now().astimezone()
    for _ in range(max(0, limit)):
        result = run_once(workspace_id=workspace_id, now=moment)
        if result is None:
            break
        outcomes.append(result)
    return outcomes
