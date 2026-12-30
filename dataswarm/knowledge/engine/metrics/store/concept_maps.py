# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/store/concept_maps.py —— 概念映射（dw_metric_concept_map）CRUD 与确认状态（自 store.py 巨石按实体拆分，纯搬运）。

连接层沿用 ``metrics/db.py`` 惯例（见 ``_db.py``）：占位符统一写 ``?``，
由 ``_exec`` 按连接类型自动适配 sqlite/MySQL；写函数接受可选 ``conn``
供发布流程在同一连接上原子多写。
"""
from __future__ import annotations

from typing import Any

from dataswarm.knowledge.engine.common.meta_db import _exec, _fetch_dicts, _fetch_one_dict, _now

from ..model import (
    ConceptMapping,
)
from ._db import _commit_if_own, _conn_or, _write_lock


# ==========================================================================
# dw_metric_concept_map —— 业务映射（candidate/confirmed 分离）
# ==========================================================================
def create_concept_map(mapping: ConceptMapping, *, conn: Any = None) -> ConceptMapping:
    """写入一条业务映射，默认 ``candidate``。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "INSERT INTO dw_metric_concept_map (mapping_id, workspace_id, revision_id,"
                " relation_type, target_ref, status, evidence, confirmed_by, confirmed_at,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mapping.mapping_id, mapping.workspace_id, mapping.revision_id,
                 mapping.relation_type, mapping.target_ref, mapping.status, mapping.evidence,
                 mapping.confirmed_by, mapping.confirmed_at, mapping.created_at),
            )
            _commit_if_own(c, own)
        return mapping
    finally:
        if own:
            c.close()


def _row_to_mapping(row: dict) -> ConceptMapping:
    return ConceptMapping(
        mapping_id=row["mapping_id"],
        workspace_id=row["workspace_id"],
        revision_id=row["revision_id"],
        relation_type=row["relation_type"],
        target_ref=row["target_ref"],
        status=row.get("status") or "candidate",
        evidence=row.get("evidence") or "",
        confirmed_by=row.get("confirmed_by") or "",
        confirmed_at=row.get("confirmed_at") or "",
        created_at=row.get("created_at") or "",
    )


def list_concept_maps(
    revision_id: str, *, status: str | None = None, conn: Any = None
) -> list[ConceptMapping]:
    """列出某修订的映射；Release/live 共用行转换路径。"""
    from ...release import reader

    def live_rows() -> list[dict]:
        c, own = _conn_or(conn)
        try:
            if status:
                return _fetch_dicts(c, "SELECT * FROM dw_metric_concept_map WHERE revision_id=? AND status=?",
                                    (revision_id, status))
            return _fetch_dicts(c, "SELECT * FROM dw_metric_concept_map WHERE revision_id=?", (revision_id,))
        finally:
            if own:
                c.close()

    return [_row_to_mapping(row) for row in reader.current_rows("metric_concept_map", live_rows)
            if str(row.get("revision_id") or "") == revision_id
            and (not status or str(row.get("status") or "") == status)]


def list_confirmed_maps(
    revision_ids: list[str], *, conn: Any = None
) -> list[ConceptMapping]:
    """批量取多个修订的已确认映射；Release/live 共用行转换路径。"""
    if not revision_ids:
        return []
    from ...release import reader
    wanted = set(revision_ids)

    def live_rows() -> list[dict]:
        c, own = _conn_or(conn)
        try:
            placeholders = ", ".join("?" for _ in revision_ids)
            return _fetch_dicts(c, "SELECT * FROM dw_metric_concept_map WHERE status='confirmed' "
                                f"AND revision_id IN ({placeholders})", tuple(revision_ids))
        finally:
            if own:
                c.close()

    return [_row_to_mapping(row) for row in reader.current_rows("metric_concept_map", live_rows)
            if str(row.get("revision_id") or "") in wanted and str(row.get("status") or "") == "confirmed"]


def find_concept_map(
    revision_id: str, relation_type: str, target_ref: str, *, conn: Any = None
) -> ConceptMapping | None:
    """按 (修订, 关系, 目标) 查映射——绑定幂等的依据（同组重复视为更新）。"""
    c, own = _conn_or(conn)
    try:
        rows = _fetch_dicts(
            c,
            "SELECT * FROM dw_metric_concept_map WHERE revision_id = ?"
            " AND relation_type = ? AND target_ref = ?",
            (revision_id, relation_type, target_ref),
        )
        return _row_to_mapping(rows[0]) if rows else None
    finally:
        if own:
            c.close()


def list_concept_maps_by_target(
    workspace_id: str, relation_type: str, target_ref: str, *,
    status: str | None = None, conn: Any = None
) -> list[ConceptMapping]:
    """按目标反查映射；Release/live 共用行转换路径。"""
    from ...release import reader

    def live_rows() -> list[dict]:
        c, own = _conn_or(conn)
        try:
            sql = "SELECT * FROM dw_metric_concept_map WHERE workspace_id=? AND relation_type=? AND target_ref=?"
            args: list[Any] = [workspace_id, relation_type, target_ref]
            if status:
                sql += " AND status=?"
                args.append(status)
            return _fetch_dicts(c, sql, tuple(args))
        finally:
            if own:
                c.close()

    return [_row_to_mapping(row) for row in reader.current_rows("metric_concept_map", live_rows)
            if row["workspace_id"] == workspace_id and str(row.get("relation_type") or "") == relation_type
            and str(row.get("target_ref") or "") == target_ref
            and (not status or str(row.get("status") or "") == status)]


def delete_concept_map(mapping_id: str, *, conn: Any = None) -> bool:
    """删除一条映射（解绑）。返回是否确有删除。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            cursor = _exec(
                c, "DELETE FROM dw_metric_concept_map WHERE mapping_id = ?", (mapping_id,))
            deleted = bool(getattr(cursor, "rowcount", 0))
            _commit_if_own(c, own)
        return deleted
    finally:
        if own:
            c.close()


def get_concept_map(mapping_id: str, *, conn: Any = None) -> ConceptMapping | None:
    """按主键取映射。"""
    c, own = _conn_or(conn)
    try:
        row = _fetch_one_dict(
            c, "SELECT * FROM dw_metric_concept_map WHERE mapping_id = ?", (mapping_id,))
        return _row_to_mapping(row) if row else None
    finally:
        if own:
            c.close()


def set_concept_map_status(
    mapping_id: str,
    status: str,
    *,
    confirmed_by: str = "",
    conn: Any = None,
) -> None:
    """改映射状态；``confirmed`` 时记录确认人与时间。"""
    c, own = _conn_or(conn)
    confirmed_at = _now() if status == "confirmed" else None
    try:
        with _write_lock:
            _exec(
                c,
                "UPDATE dw_metric_concept_map SET status = ?, confirmed_by = ?,"
                " confirmed_at = ? WHERE mapping_id = ?",
                (status, confirmed_by, confirmed_at, mapping_id),
            )
            _commit_if_own(c, own)
    finally:
        if own:
            c.close()


def delete_concept_maps_for_revision(revision_id: str, *, conn: Any = None) -> int:
    """删除某修订的全部业务映射，返回删除行数（指标删除级联用）。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            cursor = _exec(
                c, "DELETE FROM dw_metric_concept_map WHERE revision_id = ?", (revision_id,))
            deleted = int(getattr(cursor, "rowcount", 0) or 0)
            _commit_if_own(c, own)
        return deleted
    finally:
        if own:
            c.close()


