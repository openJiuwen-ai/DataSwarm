# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/store/verified_sql.py —— 已验证 SQL 样例库（dw_metric_verified_sql）（自 store.py 巨石按实体拆分，纯搬运）。

连接层沿用 ``metrics/db.py`` 惯例（见 ``_db.py``）：占位符统一写 ``?``，
由 ``_exec`` 按连接类型自动适配 sqlite/MySQL；写函数接受可选 ``conn``
供发布流程在同一连接上原子多写。
"""
from __future__ import annotations

from typing import Any

from dataswarm.knowledge.engine.common.meta_db import _exec, _fetch_dicts, _fetch_one_dict, _now

from ._db import _commit_if_own, _conn_or, _write_lock, new_id


# ==========================================================================
# dw_metric_verified_sql —— 经确认 SQL 的受限复用池
# ==========================================================================
def create_verified_sql(record: dict[str, Any], *, conn: Any = None) -> str:
    """写入一条经确认的 SQL。

    Args:
        record: 列名 → 值。缺 ``verified_id`` / ``created_at`` 时自动补。

    Returns:
        verified_id。
    """
    verified_id = record.get("verified_id") or new_id("vsql")
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "INSERT INTO dw_metric_verified_sql (verified_id, workspace_id,"
                " revision_ids_json, query_spec_digest, sql_text, dialect, scope_json,"
                " schema_snapshot_id, release_id, confirmed_by, confirmed_at, hit_count,"
                " created_at,source_id,metric_keys_json,feature_json,validated_status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (verified_id, record.get("workspace_id") or "", record.get("revision_ids_json"),
                 record.get("query_spec_digest"), record.get("sql_text"),
                 record.get("dialect"), record.get("scope_json"),
                 record.get("schema_snapshot_id"), record.get("release_id"),
                 record.get("confirmed_by"), record.get("confirmed_at") or _now(),
                 int(record.get("hit_count") or 0), record.get("created_at") or _now(),
                 record.get("source_id") or "", record.get("metric_keys_json") or "[]",
                 record.get("feature_json") or "{}", record.get("validated_status") or "unverified"),
            )
            _commit_if_own(c, own)
        return verified_id
    finally:
        if own:
            c.close()


def find_verified_sql(
    workspace_id: str, query_spec_digest: str, *, conn: Any = None
) -> dict | None:
    """按规格摘要找可复用的已确认 SQL。"""
    from ...release import context
    if context.is_pinned():
        return None
    c, own = _conn_or(conn)
    try:
        return _fetch_one_dict(
            c,
            "SELECT v.* FROM dw_metric_verified_sql v JOIN dw_datasources s "
            "ON s.source_id=v.source_id AND s.workspace_id=v.workspace_id "
            "LEFT JOIN dw_semantic_snapshots p ON p.snapshot_id=v.schema_snapshot_id "
            "WHERE v.workspace_id = ? AND v.query_spec_digest = ? "
            "AND v.validated_status!='invalidated' AND s.enabled=1 "
            "AND (v.schema_snapshot_id IS NULL OR v.schema_snapshot_id='' OR p.status='published') "
            "ORDER BY v.hit_count DESC",
            (workspace_id, query_spec_digest),
        )
    finally:
        if own:
            c.close()


def bump_verified_sql_hit(verified_id: str, *, conn: Any = None) -> None:
    """复用命中计数 +1。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "UPDATE dw_metric_verified_sql SET hit_count = hit_count + 1"
                " WHERE verified_id = ?",
                (verified_id,),
            )
            _commit_if_own(c, own)
    finally:
        if own:
            c.close()


def revoke_verified_sql_for_source(source_id: str, reason: str, *, conn: Any = None) -> int:
    """Remove reuse eligibility while retaining the confirmed SQL row for audit."""
    c, own = _conn_or(conn)
    try:
        cur = _exec(c, "UPDATE dw_metric_verified_sql SET validated_status=? "
                    "WHERE source_id=? AND validated_status!='invalidated'",
                    ("invalidated", source_id))
        _commit_if_own(c, own)
        return int(getattr(cur, "rowcount", 0) or 0)
    finally:
        if own:
            c.close()


def list_verified_sql(workspace_id: str, *, limit: int = 20, conn: Any = None) -> list[dict]:
    """列出实时 Verified SQL；固定 Release 语义下返回空样例池。"""
    from ...release import reader

    def live_rows() -> list[dict]:
        c, own = _conn_or(conn)
        try:
            return _fetch_dicts(
                c,
                "SELECT v.* FROM dw_metric_verified_sql v JOIN dw_datasources s "
                "ON s.source_id=v.source_id AND s.workspace_id=v.workspace_id "
                "LEFT JOIN dw_semantic_snapshots p ON p.snapshot_id=v.schema_snapshot_id "
                "WHERE v.workspace_id=? AND v.validated_status!='invalidated' AND s.enabled=1 "
                "AND (v.schema_snapshot_id IS NULL OR v.schema_snapshot_id='' OR p.status='published') "
                "ORDER BY v.hit_count DESC,v.created_at DESC LIMIT ?",
                (workspace_id, int(limit)),
            )
        finally:
            if own:
                c.close()

    return reader.current_rows("metric_verified_sql", live_rows)[:max(0, int(limit))]



def has_verified_sql_for(
    workspace_id: str, metric_keys: list[str], *, conn: Any = None
) -> bool:
    """该 workspace 是否有覆盖这些 metric_key 的已确认 SQL（候选打分的第三路）。"""
    if not metric_keys:
        return False
    from ...release import context as release_context
    if release_context.is_pinned():
        return False
    c, own = _conn_or(conn)
    try:
        for key in metric_keys:
            # 按 scope_json 里的 metric_keys 查：池行钉的是 revision_ids，
            # 对 revision_ids_json LIKE key 永远不命中（verified 通道曾因此静默死掉）
            row = _fetch_one_dict(
                c,
                "SELECT v.verified_id FROM dw_metric_verified_sql v JOIN dw_datasources s "
                "ON s.source_id=v.source_id AND s.workspace_id=v.workspace_id "
                "WHERE v.workspace_id = ? AND v.validated_status!='invalidated' AND s.enabled=1 "
                "AND v.scope_json LIKE ? LIMIT 1",
                (workspace_id, f"%{key}%"),
            )
            if row is not None:
                return True
        return False
    finally:
        if own:
            c.close()


# （dw_metric_schema_snapshots 注册表已随探查链路退役：深集成后 schema 锚点
#  是 release manifest 的 semantic_refs（source_id + snapshot_id），真相源在
#  dw_semantic_snapshots——不再有指标侧的 snapshot 注册行。）
