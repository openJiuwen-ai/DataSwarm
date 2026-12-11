# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dataswarm.knowledge.engine.common.paths import get_user_workspace_dir


_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _config_dir() -> Path:
    path = get_user_workspace_dir() / "config"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _registry_path() -> Path:
    return _config_dir() / "workspaces.db"


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(_registry_path())
    connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS dw_workspaces (
            workspace_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            business_db_ref TEXT NOT NULL,
            metadata_db_ref TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    # 存量库幂等加列（CREATE IF NOT EXISTS 不给旧表加列）
    cols = {row[1] for row in connection.execute("PRAGMA table_info(dw_workspaces)")}
    if "description" not in cols:
        connection.execute(
            "ALTER TABLE dw_workspaces ADD COLUMN description TEXT NOT NULL DEFAULT ''"
        )
    connection.commit()
    return connection


def list_workspaces() -> list[dict[str, Any]]:
    connection = _connect()
    try:
        return [dict(row) for row in connection.execute(
            "SELECT workspace_id, name, business_db_ref, metadata_db_ref, description "
            "FROM dw_workspaces ORDER BY created_at, workspace_id"
        )]
    finally:
        connection.close()


def create_workspace(name: str, business_db_ref: str = "", workspace_id: str | None = None,
                     description: str = "") -> dict[str, Any]:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("workspace name is required")
    if len(clean_name) > 120:
        raise ValueError("workspace name must be at most 120 characters")
    clean_desc = str(description or "").strip()
    if len(clean_desc) > 500:
        raise ValueError("workspace description must be at most 500 characters")
    clean_ref = str(business_db_ref or "").strip()

    candidate = str(workspace_id or "").strip()
    if candidate and not _WORKSPACE_ID_RE.fullmatch(candidate):
        raise ValueError("workspace_id must contain only letters, digits, '_' or '-'")
    workspace_id = candidate or f"custom-{uuid.uuid4().hex[:12]}"
    metadata_path = _config_dir() / f"workspace_{workspace_id}.db"
    metadata_ref = f"sqlite://{metadata_path}"

    connection = _connect()
    try:
        if connection.execute(
            "SELECT 1 FROM dw_workspaces WHERE workspace_id = ?", (workspace_id,)
        ).fetchone():
            raise ValueError(f"workspace_id already exists: {workspace_id}")
        connection.execute(
            "INSERT INTO dw_workspaces "
            "(workspace_id, name, business_db_ref, metadata_db_ref, description, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (workspace_id, clean_name, clean_ref, metadata_ref, clean_desc,
             datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    return {
        "workspace_id": workspace_id,
        "name": clean_name,
        "business_db_ref": clean_ref,
        "metadata_db_ref": metadata_ref,
        "description": clean_desc,
    }


def update_business_ref(workspace_id: str, db_ref: str) -> dict[str, Any]:
    """绑定/换绑/解绑工作空间的业务数据源（覆盖式单绑定，空串 = 解绑）。"""
    clean_ref = str(db_ref or "").strip()
    clean_id = str(workspace_id or "").strip()
    connection = _connect()
    try:
        existing = connection.execute(
            "SELECT workspace_id FROM dw_workspaces WHERE workspace_id = ?", (clean_id,)
        ).fetchone()
        if not existing:
            raise ValueError(f"workspace not found: {clean_id}")
        connection.execute(
            "UPDATE dw_workspaces SET business_db_ref = ? WHERE workspace_id = ?",
            (clean_ref, clean_id),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {"workspace_id": clean_id, "business_db_ref": clean_ref}


def update_workspace(workspace_id: str, name: str | None = None,
                     description: str | None = None) -> dict[str, Any]:
    """修改工作空间 name/description（传 None 表示不改该字段）。

    双 ref 与 workspace_id 不可改（换绑走 update_business_ref，改 id 会孤儿化
    元库文件与历史归属）。
    """
    clean_id = str(workspace_id or "").strip()
    updates: dict[str, Any] = {}
    if name is not None:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("workspace name is required")
        if len(clean_name) > 120:
            raise ValueError("workspace name must be at most 120 characters")
        updates["name"] = clean_name
    if description is not None:
        clean_desc = str(description or "").strip()
        if len(clean_desc) > 500:
            raise ValueError("workspace description must be at most 500 characters")
        updates["description"] = clean_desc
    if not updates:
        raise ValueError("nothing to update: name or description is required")
    connection = _connect()
    try:
        existing = connection.execute(
            "SELECT workspace_id FROM dw_workspaces WHERE workspace_id = ?", (clean_id,)
        ).fetchone()
        if not existing:
            raise ValueError(f"workspace not found: {clean_id}")
        connection.execute(
            f"UPDATE dw_workspaces SET {', '.join(f'{column} = ?' for column in updates)} "
            "WHERE workspace_id = ?",
            (*updates.values(), clean_id),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    row = next((item for item in list_workspaces() if item["workspace_id"] == clean_id), None)
    if row is None:
        raise RuntimeError(f"workspace row missing after update: {clean_id}")
    return row


def delete_workspace(workspace_id: str) -> dict[str, Any]:
    """物理删除注册行。返回被删行的双 ref（service 拿去定位元库文件）。"""
    clean_id = str(workspace_id or "").strip()
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT business_db_ref, metadata_db_ref FROM dw_workspaces WHERE workspace_id = ?",
            (clean_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"workspace not found: {clean_id}")
        connection.execute("DELETE FROM dw_workspaces WHERE workspace_id = ?", (clean_id,))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {
        "workspace_id": clean_id,
        "business_db_ref": str(row["business_db_ref"] or ""),
        "metadata_db_ref": str(row["metadata_db_ref"] or ""),
    }
