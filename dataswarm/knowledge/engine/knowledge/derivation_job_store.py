# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""知识派生任务状态落盘：``dw_knowledge_derivation_jobs``，每个工作空间的元库各存一份。

``schema_enrichment._JOBS`` 仍是进程内的实时状态（取消标志、换绑代次只在内存里有意义）；
这里是它的持久副本：状态每变一次写一次，进程重启后从这里读回最后的状态。

重启前还在排队或运行的任务，读回时标成失败并写明已中断。前端对失败状态显示重试按钮，
所以不需要新的状态值。落盘是尽力而为：元库不可用时只记日志，不影响派生任务本身。
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from dataswarm.knowledge.engine.common import timeutil

logger = logging.getLogger(__name__)

#: 本进程写入的记录带这个标记；读回时标记不同、状态仍在进行中，说明写它的进程已经不在了。
PROCESS_OWNER = f"{os.getpid()}:{uuid.uuid4().hex[:12]}"
INTERRUPTED_ERROR = "服务重启，派生任务已中断，请重试"
ACTIVE_STATUSES = frozenset({"queued", "running"})

_TABLE = "dw_knowledge_derivation_jobs"
_COLUMNS = (
    "status", "phase", "tables_done", "tables_total", "failed_tables_json", "verdict_failed_json",
    "error", "started_at", "finished_at", "owner", "updated_at",
)


def _row_values(job: dict[str, Any]) -> tuple:
    return (
        str(job.get("status") or "idle"),
        str(job.get("phase") or ""),
        int(job.get("tables_done") or 0),
        int(job.get("tables_total") or 0),
        json.dumps(list(job.get("failed_tables") or []), ensure_ascii=False),
        json.dumps(list(job.get("verdict_failed") or []), ensure_ascii=False),
        str(job.get("error") or ""),
        str(job.get("started_at") or ""),
        str(job.get("finished_at") or ""),
        str(job.get("owner") or PROCESS_OWNER),
        timeutil.now_iso(),
    )


def _job_from_row(row: dict[str, Any]) -> dict[str, Any]:
    def _json_list(value: Any) -> list:
        try:
            parsed = json.loads(value or "[]")
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    return {
        "source_id": str(row.get("source_id") or ""),
        "status": str(row.get("status") or "idle"),
        "phase": str(row.get("phase") or ""),
        "tables_done": int(row.get("tables_done") or 0),
        "tables_total": int(row.get("tables_total") or 0),
        "failed_tables": _json_list(row.get("failed_tables_json")),
        "verdict_failed": _json_list(row.get("verdict_failed_json")),
        "error": str(row.get("error") or ""),
        "started_at": str(row.get("started_at") or ""),
        "finished_at": str(row.get("finished_at") or ""),
        "cancel_requested": False,
        "owner": str(row.get("owner") or ""),
    }


@contextmanager
def _workspace_connection(workspace_id: str) -> Iterator[Any]:
    """在指定工作空间的元库上开连接；后台线程没有请求上下文，需要显式切换。

    退出时（含连不上元库）一定恢复调用方的工作空间上下文：请求线程会被复用，
    残留的上下文会串到后续请求。
    """
    from dataswarm.knowledge.engine.common.meta_db import _connect
    from dataswarm.knowledge.engine.common import workspace_context

    token = workspace_context.set_current(workspace_id or None)
    try:
        conn = _connect()
        try:
            yield conn
        finally:
            conn.close()
    finally:
        workspace_context.reset(token)


def save(workspace_id: str, source_id: str, job: dict[str, Any]) -> bool:
    """写入（或覆盖）一条任务状态。

    Args:
        workspace_id: 任务所属工作空间。
        source_id: 数据源身份；未指定数据源时为空串。
        job: ``schema_enrichment`` 的任务快照。

    Returns:
        是否写入成功；失败只记日志。
    """
    from dataswarm.knowledge.engine.common.meta_db import _exec, _fetch_one_dict

    values = _row_values(job)
    try:
        with _workspace_connection(workspace_id) as conn:
            exists = _fetch_one_dict(
                conn, f"SELECT 1 AS present FROM {_TABLE} WHERE workspace_id=? AND source_id=?",
                (workspace_id, source_id))
            if exists:
                assignments = ",".join(f"{column}=?" for column in _COLUMNS)
                _exec(conn, f"UPDATE {_TABLE} SET {assignments} WHERE workspace_id=? AND source_id=?",
                      (*values, workspace_id, source_id))
            else:
                columns = ",".join(("workspace_id", "source_id", *_COLUMNS))
                placeholders = ",".join("?" for _ in range(len(_COLUMNS) + 2))
                _exec(conn, f"INSERT INTO {_TABLE} ({columns}) VALUES ({placeholders})",
                      (workspace_id, source_id, *values))
            conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001 — 落盘失败不能影响派生任务
        logger.debug("[knowledge.derivation] 任务状态落盘失败 workspace=%s source=%s: %s",
                      workspace_id, source_id, exc)
        return False


def load(workspace_id: str, source_id: str = "") -> dict[str, Any] | None:
    """读回落盘的任务状态；未指定数据源时取该工作空间最近更新的一条。

    写它的进程已经不在、状态却还是排队或运行中的任务，读回时改成失败并注明已中断，
    同时写回元库，之后的读取不再重复判定。

    Args:
        workspace_id: 任务所属工作空间。
        source_id: 数据源身份；空串表示该工作空间最近的任务。

    Returns:
        与 ``schema_enrichment.job_status`` 同形的任务快照；没有记录或读取失败返回 None。
    """
    from dataswarm.knowledge.engine.common.meta_db import _fetch_one_dict

    try:
        with _workspace_connection(workspace_id) as conn:
            if source_id:
                row = _fetch_one_dict(
                    conn, f"SELECT * FROM {_TABLE} WHERE workspace_id=? AND source_id=?",
                    (workspace_id, source_id))
            else:
                row = _fetch_one_dict(
                    conn, f"SELECT * FROM {_TABLE} WHERE workspace_id=? ORDER BY updated_at DESC LIMIT 1",
                    (workspace_id,))
    except Exception as exc:  # noqa: BLE001 — 读不到落盘状态时按无任务处理
        logger.debug("[knowledge.derivation] 读取任务状态失败 workspace=%s source=%s: %s",
                      workspace_id, source_id, exc)
        return None
    if not row:
        return None
    job = _job_from_row(row)
    if job["status"] in ACTIVE_STATUSES and job["owner"] != PROCESS_OWNER:
        job.update(status="failed", error=INTERRUPTED_ERROR, finished_at=timeutil.now_iso(),
                   owner=PROCESS_OWNER)
        save(workspace_id, job["source_id"], job)
        job["interrupted"] = True
    return job
