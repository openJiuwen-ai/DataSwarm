# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-local installation records for content-addressed Releases."""
from __future__ import annotations

import json
from typing import Any

from ..common.meta_db import _connect, _exec, _fetch_one_dict, _is_sqlite_conn, _now


def _ensure() -> None:
    from ..common import workspace_context
    from ..common.schema.ensure import ensure_system_schema

    ensure_system_schema(workspace_context.current_workspace().metadata_db_ref)


def get(workspace_id: str, release_id: str) -> dict[str, Any] | None:
    _ensure()
    conn = _connect()
    try:
        return _fetch_one_dict(conn, "SELECT * FROM dw_workspace_releases WHERE workspace_id=? AND release_id=?",
                               (workspace_id, release_id))
    finally:
        conn.close()


def insert(conn: Any, *, workspace_id: str, release_id: str, content_digest: str,
           protocol_version: int, content_bytes: int, counts: dict[str, int], created_by: str) -> None:
    """Serialize concurrent installers without masking arbitrary insert/fencing errors."""
    conflict = (" ON CONFLICT(workspace_id,release_id) DO NOTHING" if _is_sqlite_conn(conn)
                else " ON DUPLICATE KEY UPDATE release_id=release_id")
    _exec(conn, "INSERT INTO dw_workspace_releases "
                "(workspace_id,release_id,content_digest,protocol_version,content_bytes,asset_counts_json,created_by,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)" + conflict,
          (workspace_id, release_id, content_digest, protocol_version, content_bytes,
           json.dumps(counts), created_by[:100], _now()))
