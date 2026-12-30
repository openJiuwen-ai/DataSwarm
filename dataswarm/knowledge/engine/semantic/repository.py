# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistence for semantic runs, snapshots and change events."""
from __future__ import annotations

import hashlib
import json
import unicodedata
from datetime import datetime
from typing import Any

from dataswarm.knowledge.engine.common import timeutil, workspace_context
from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict

from .fingerprint import ChangeEvent
from .model import JoinPathMeta, MetadataSnapshot


def _now() -> str:
    return timeutil.now_iso()


def _ensure() -> str:
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    meta_ref = workspace_context.current_workspace().metadata_db_ref
    ensure_system_schema(meta_ref)
    return meta_ref


def current_source(source_id: str) -> dict | None:
    """Read the live source generation from the current workspace metadata DB."""
    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    conn = _connect()
    try:
        return _fetch_one_dict(conn, "SELECT source_id,binding_generation,current_snapshot_id,enabled "
                               "FROM dw_datasources WHERE source_id=? AND workspace_id=?",
                               (source_id, workspace_id))
    finally:
        conn.close()


def snapshot_is_current(snapshot: MetadataSnapshot) -> bool:
    """Reject retained or late snapshots from a deleted or readdressed source."""
    row = current_source(snapshot.source.source_id)
    if not row or not row.get("enabled"):
        return False
    generation = int(snapshot.scope.get("binding_generation") or 1)
    return generation == int(row["binding_generation"])


def create_run(run_id: str, source_id: str, trigger_type: str, scope: dict[str, Any], *,
               operation_id: str = "", conn: Any = None) -> dict:
    if conn is None:
        _ensure()
    now = _now()
    own = conn is None
    conn = conn or _connect()
    try:
        _exec(
            conn,
            "INSERT INTO dw_semantic_runs "
            "(run_id,operation_id,source_id,trigger_type,status,scope_json,started_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (run_id, operation_id or None, source_id, trigger_type, "queued", json.dumps(scope, ensure_ascii=False), now, now),
        )
        if own:
            conn.commit()
        return _fetch_one_dict(conn, "SELECT * FROM dw_semantic_runs WHERE run_id=?", (run_id,)) or {}
    finally:
        if own:
            conn.close()


def update_run(run_id: str, **fields: Any) -> dict:
    allowed = {
        "status",
        "base_snapshot_id",
        "current_snapshot_id",
        "semantica_stage_id",
        "semantica_version",
        "finished_at",
        "error_json",
    }
    values = [(key, value) for key, value in fields.items() if key in allowed]
    if not values:
        return get_run(run_id) or {}
    conn = _connect()
    try:
        _exec(
            conn,
            f"UPDATE dw_semantic_runs SET {', '.join(key + '=?' for key, _ in values)} WHERE run_id=?",
            tuple(value for _, value in values) + (run_id,),
        )
        conn.commit()
    finally:
        conn.close()
    return get_run(run_id) or {}


def get_run(run_id: str) -> dict | None:
    _ensure()
    conn = _connect()
    try:
        return _fetch_one_dict(conn, "SELECT * FROM dw_semantic_runs WHERE run_id=?", (run_id,))
    finally:
        conn.close()


def list_runs(source_id: str | None = None, limit: int = 50) -> list[dict]:
    _ensure()
    conn = _connect()
    try:
        if source_id:
            return _fetch_dicts(
                conn,
                "SELECT * FROM dw_semantic_runs WHERE source_id=? ORDER BY created_at DESC LIMIT ?",
                (source_id, max(1, min(limit, 200))),
            )
        return _fetch_dicts(
            conn,
            "SELECT * FROM dw_semantic_runs ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        )
    finally:
        conn.close()


def save_snapshot(snapshot: MetadataSnapshot, status: str, semantica_version: str = "",
                  *, enforce_generation: bool = False, conn: Any = None) -> None:
    if conn is None:
        _ensure()
    payload = json.dumps(snapshot.to_dict(), ensure_ascii=False, default=str)
    object_count = len(snapshot.object_map())
    relation_count = len(snapshot.joins) + len(snapshot.lineages)
    # Successive local collections can publish within one second. Keep their
    # publication order distinguishable before old dictionary rows are purged.
    published_at = datetime.now().isoformat(timespec="microseconds") if status == "published" else None
    own = conn is None
    conn = conn or _connect()
    try:
        if enforce_generation and status == "published":
            meta_ref = workspace_context.current_workspace().metadata_db_ref
            if own:
                _exec(conn, "BEGIN IMMEDIATE" if meta_ref.startswith("sqlite://") else "START TRANSACTION")
            sql = "SELECT binding_generation,enabled FROM dw_datasources WHERE source_id=? AND workspace_id=?"
            if not meta_ref.startswith("sqlite://"):
                sql += " FOR UPDATE"
            source = _fetch_one_dict(conn, sql, (snapshot.source.source_id,
                                                  workspace_context.current_workspace().workspace_id or "default"))
            if not source or not source.get("enabled") or int(source["binding_generation"]) != int(
                    snapshot.scope.get("binding_generation") or 1):
                raise ValueError("source_generation_changed")
        existing = _fetch_one_dict(
            conn,
            "SELECT snapshot_id FROM dw_semantic_snapshots WHERE snapshot_id=?",
            (snapshot.snapshot_id,),
        )
        if existing:
            _exec(
                conn,
                "UPDATE dw_semantic_snapshots SET status=?,snapshot_json=?,object_count=?,relation_count=?,"
                "semantica_version=?,published_at=? WHERE snapshot_id=?",
                (
                    status,
                    payload,
                    object_count,
                    relation_count,
                    semantica_version,
                    published_at,
                    snapshot.snapshot_id,
                ),
            )
        else:
            _exec(
                conn,
                "INSERT INTO dw_semantic_snapshots "
                "(snapshot_id,run_id,source_id,status,scope_json,snapshot_json,object_count,relation_count,"
                "semantica_version,published_at,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    snapshot.snapshot_id,
                    snapshot.run_id,
                    snapshot.source.source_id,
                    status,
                    json.dumps(snapshot.scope, ensure_ascii=False),
                    payload,
                    object_count,
                    relation_count,
                    semantica_version,
                    published_at,
                    _now(),
                ),
            )
        if status == "published":
            _exec(conn, "UPDATE dw_datasources SET current_snapshot_id=? WHERE source_id=? AND workspace_id=?",
                  (snapshot.snapshot_id, snapshot.source.source_id,
                   workspace_context.current_workspace().workspace_id or "default"))
        if own:
            conn.commit()
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()


def published_snapshot(snapshot_id: str) -> MetadataSnapshot | None:
    """Read a retained published version for compatibility checks; revoked versions stay unavailable."""
    _ensure()
    conn = _connect()
    try:
        row = _fetch_one_dict(conn, "SELECT snapshot_json FROM dw_semantic_snapshots "
                              "WHERE snapshot_id=? AND status='published'", (snapshot_id,))
    finally:
        conn.close()
    if not row or not row.get("snapshot_json"):
        return None
    snapshot = MetadataSnapshot.from_dict(json.loads(row["snapshot_json"]))
    return snapshot if snapshot_is_current(snapshot) else None


def latest_published_snapshot(source_id: str, *, join_overlay_rows: list[dict] | None = None) -> MetadataSnapshot | None:
    """Read the newest published snapshot of ``source_id`` with the join overlay applied.

    Args:
        source_id: The source to read.
        join_overlay_rows: Confirmation rows to overlay instead of the live ``dw_semantic_join_status``
            table (Release 固定版本的消费读：边来自当前快照，人工确认来自发布时内容)。
            ``None`` reads the live overlay, preserving the previous behaviour.
    """
    _ensure()
    conn = _connect()
    try:
        row = _fetch_one_dict(
            conn,
            "SELECT snapshot_json FROM dw_semantic_snapshots WHERE source_id=? AND status='published' "
            "ORDER BY published_at DESC,created_at DESC,snapshot_id DESC LIMIT 1",
            (source_id,),
        )
    finally:
        conn.close()
    if not row or not row.get("snapshot_json"):
        return None
    snapshot = MetadataSnapshot.from_dict(json.loads(row["snapshot_json"]))
    if not snapshot_is_current(snapshot):
        return None
    _apply_join_status_overlay(source_id, snapshot, rows=join_overlay_rows)
    return snapshot


def _apply_join_status_overlay(source_id: str, snapshot: MetadataSnapshot,
                               *, rows: list[dict] | None = None) -> None:
    """join 人工确认覆盖合并（快照不可变 → 覆盖层在读取时套用）。

    - ``verified``：join 升声明级（status=verified、evidence.level=declared、
      source 补 ``manual_confirm``）——等价外键声明的可信度；
    - ``rejected``：从快照 joins 中剔除（下游再也看不到这条边）。

    Args:
        source_id: 数据源 ID。
        snapshot: 就地修改的快照。
        rows: 覆盖行；``None`` 读活表 ``dw_semantic_join_status``（默认），
            传入时用给定行（Release 固定版本的发布时确认）。
    """
    try:
        statuses = rows if rows is not None else list_join_status(source_id=source_id)
    except Exception:
        from ..release import context
        if context.is_pinned():
            raise
        return
    if not statuses:
        return
    by_node = {str(row.get("join_node_id") or ""): row for row in statuses}
    kept: list[JoinPathMeta] = []
    for join in snapshot.joins:
        row = by_node.get(join.node_id)
        if row is None:
            kept.append(join)
            continue
        if str(row.get("status")) == JOIN_STATUS_REJECTED:
            continue
        join.status = "verified"
        join.evidence = {**join.evidence, "level": "declared"}
        if "manual_confirm" not in join.source:
            join.source = [*join.source, "manual_confirm"]
        join.confidence = max(join.confidence, 1.0)
        kept.append(join)
    snapshot.joins = kept


def search_latest_objects(
    source_id: str,
    query: str = "",
    kind: str = "",
    schema: str = "",
    role: str = "",
    status: str = "active",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Search the latest published snapshot without traversing all graph nodes."""
    snapshot = latest_published_snapshot(source_id)
    if not snapshot:
        return []
    needle = query.strip().lower()
    kind = kind.strip().lower()
    rows: list[dict[str, Any]] = []
    for object_id, data in snapshot.object_map().items():
        object_kind = object_id.split(":", 1)[0]
        if kind and object_kind != kind:
            continue
        if schema and str(data.get("database") or data.get("name") or "") != schema:
            continue
        if role and str(data.get("table_role") or "") != role:
            continue
        if status and str(data.get("status") or "active") != status:
            continue
        haystack = " ".join(
            str(data.get(key) or "") for key in ("name", "database", "table", "comment", "data_type")
        ).lower()
        if needle and needle not in haystack:
            continue
        row = dict(data)
        row["id"] = object_id
        row["kind"] = object_kind
        row.pop("top_k", None)
        row.pop("default_value", None)
        rows.append(row)
        if len(rows) >= max(1, min(limit, 500)):
            break
    return rows


def save_change_events(run_id: str, source_id: str, events: list[ChangeEvent], *,
                       operation_id: str = "", conn: Any = None) -> None:
    if not events:
        return
    if conn is None:
        _ensure()
    own = conn is None
    conn = conn or _connect()
    try:
        for event in events:
            existing = _fetch_one_dict(
                conn,
                "SELECT event_id FROM dw_semantic_change_events WHERE event_id=?",
                (event.event_key,),
            )
            if existing:
                continue
            _exec(
                conn,
                "INSERT INTO dw_semantic_change_events "
                "(event_id,operation_id,run_id,source_id,object_id,object_kind,change_type,severity,"
                "old_fingerprint,new_fingerprint,impact_json,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    event.event_key,
                    operation_id or None,
                    run_id,
                    source_id,
                    event.object_id,
                    event.object_kind,
                    event.change_type,
                    event.severity,
                    event.old_fingerprint,
                    event.new_fingerprint,
                    json.dumps(event.details, ensure_ascii=False),
                    "open",
                    _now(),
                ),
            )
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def create_side_effect_task(event_id: str, operation_id: str, source_id: str, target: str, *,
                            conn: Any = None) -> dict:
    """Queue one persistent task per event and target without committing an external transaction."""
    if conn is None:
        _ensure()
    own = conn is None
    conn = conn or _connect()
    try:
        existing = _fetch_one_dict(conn, "SELECT * FROM dw_semantic_side_effect_tasks "
                                   "WHERE event_id=? AND target=?", (event_id, target))
        if existing:
            return existing
        task_id = "semantic-side-effect:" + hashlib.sha256(f"{event_id}|{target}".encode()).hexdigest()[:24]
        now = _now()
        _exec(conn, "INSERT INTO dw_semantic_side_effect_tasks "
              "(task_id,event_id,operation_id,source_id,target,status,attempts,created_at,updated_at) "
              "VALUES (?,?,?,?,?,'pending',0,?,?)",
              (task_id, event_id, operation_id, source_id, target, now, now))
        if own:
            conn.commit()
        return _fetch_one_dict(conn, "SELECT * FROM dw_semantic_side_effect_tasks WHERE task_id=?", (task_id,)) or {}
    finally:
        if own:
            conn.close()


def update_side_effect_task(task_id: str, status: str, *, error: str = "", retry_at: str = "",
                            conn: Any = None) -> dict:
    if status not in {"pending", "running", "retry", "complete"}:
        raise ValueError(f"invalid side effect status: {status}")
    own = conn is None
    conn = conn or _connect()
    try:
        now = _now()
        _exec(conn, "UPDATE dw_semantic_side_effect_tasks SET status=?,attempts=attempts+?,"
              "last_error=?,next_retry_at=?,updated_at=?,completed_at=? WHERE task_id=?",
              (status, 1 if status == "running" else 0, error or None, retry_at or None,
               now, now if status == "complete" else None, task_id))
        if own:
            conn.commit()
        return _fetch_one_dict(conn, "SELECT * FROM dw_semantic_side_effect_tasks WHERE task_id=?", (task_id,)) or {}
    finally:
        if own:
            conn.close()


def save_profiles(snapshot: MetadataSnapshot) -> None:
    """Persist versioned observations; samples never become graph properties."""
    _ensure()
    conn = _connect()
    try:
        for table in snapshot.tables:
            sampling = snapshot.scope.get("datasets", {}).get(table.node_id, {})
            for column in table.columns:
                collected = column.null_ratio is not None or column.distinct_count is not None
                top_k = [] if column.is_sensitive else column.top_k
                values = (
                    snapshot.source.source_id,
                    column.table_id,
                    column.null_ratio,
                    column.distinct_count,
                    json.dumps(top_k, ensure_ascii=False, default=str),
                    json.dumps({} if column.is_sensitive else column.numeric_profile, ensure_ascii=False),
                    int(column.is_sensitive),
                    column.sensitivity_class,
                    snapshot.collector_version,
                    1,
                    _now(),
                    column.node_id,
                    snapshot.snapshot_id,
                    snapshot.run_id,
                    sampling.get("profile_rows"),
                    sampling.get("profile_scope") or "unknown",
                    int(collected and sampling.get("profile_status") != "failed" and
                        sampling.get("profile_scope") == "full" and not sampling.get("profile_truncated")),
                    (sampling.get("profile_status") or "unknown") if collected else
                    ("failed" if sampling.get("profile_status") == "failed" else "skipped"),
                )
                existing = _fetch_one_dict(
                    conn,
                    "SELECT profile_id FROM dw_semantic_profile WHERE column_id=? AND snapshot_id=?",
                    (column.node_id, snapshot.snapshot_id),
                )
                if existing:
                    _exec(
                        conn,
                        "UPDATE dw_semantic_profile SET source_id=?,table_id=?,null_ratio=?,distinct_count=?,"
                        "top_k_json=?,numeric_json=?,is_sensitive=?,sensitivity_class=?,profile_version=?,profile_schema_version=?,observed_at=?,"
                        "column_id=?,snapshot_id=?,run_id=?,sample_rows=?,population_scope=?,complete=?,collection_status=? "
                        "WHERE profile_id=?",
                        (*values, existing["profile_id"]),
                    )
                else:
                    _exec(
                        conn,
                        "INSERT INTO dw_semantic_profile "
                        "(source_id,table_id,null_ratio,distinct_count,top_k_json,numeric_json,is_sensitive,sensitivity_class,"
                        "profile_version,profile_schema_version,observed_at,column_id,snapshot_id,run_id,sample_rows,population_scope,complete,"
                        "collection_status,profile_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (*values, hashlib.sha256(f"{snapshot.snapshot_id}|{column.node_id}".encode()).hexdigest()),
                    )
        conn.commit()
    finally:
        conn.close()


def field_context_of(profile: dict | None, snapshot_id: str) -> dict:
    """Project bounded observations identically for analysis and specialist queries."""
    status = (profile or {}).get("collection_status")
    observed = bool(profile) and status not in {"skipped", "failed"} and (
        profile.get("null_ratio") is not None or profile.get("distinct_count") is not None)
    return {
        "status": "observed" if observed else "missing", "snapshot_id": snapshot_id,
        "profile": {key: profile.get(key) for key in (
            "null_ratio", "distinct_count", "sample_rows", "population_scope", "complete", "observed_at",
            "collection_status", "numeric_profile", "profile_schema_version",
        )} if profile else {},
        "observed_values": profile.get("observed_values", [])[:10]
        if profile and not profile.get("is_sensitive") else [],
    }


def read_field_profiles(source_id: str, snapshot_id: str, column_ids: list[str]) -> dict[str, dict]:
    """Read bounded profiles matching the exact source, snapshot and fields."""
    if not column_ids:
        return {}
    _ensure()
    conn = _connect()
    try:
        fields = list(dict.fromkeys(column_ids))[:100]
        rows = _fetch_dicts(conn, "SELECT * FROM dw_semantic_profile WHERE source_id=? AND snapshot_id=? "
                           f"AND column_id IN ({','.join('?' for _ in fields)})",
                           (source_id, snapshot_id, *fields))
        result = {}
        for row in rows:
            row["observed_values"] = [] if row["is_sensitive"] else json.loads(row.pop("top_k_json") or "[]")[:10]
            row["numeric_profile"] = {} if row["is_sensitive"] else json.loads(row.pop("numeric_json") or "{}")
            result[row["column_id"]] = row
        return result
    finally:
        conn.close()


def list_change_events(source_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict]:
    _ensure()
    conds: list[str] = []
    params: list[Any] = []
    if source_id:
        conds.append("source_id=?")
        params.append(source_id)
    if status:
        conds.append("status=?")
        params.append(status)
    sql = "SELECT * FROM dw_semantic_change_events"
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(max(1, min(limit, 500)))
    conn = _connect()
    try:
        return _fetch_dicts(conn, sql, tuple(params))
    finally:
        conn.close()


# ==========================================================================
# 维值字典（dw_semantic_value_dict，快照版本化；L1 第四路召回的读侧）
# ==========================================================================

# 单批落库行数上限：超限说明阈值配置失当，宁可截断并让调用方告警
VALUE_DICT_ROW_HARD_CAP = 200_000


def _latest_value_snapshot_join(source_count: int) -> str:
    """Join each requested source's current generation within the read statement.

    Dictionary rows exist before publication, so purge is not a visibility
    boundary. Rank published snapshots before joining values: a new generation
    with no values must not fall back to an older dictionary. The derived table
    avoids correlated scalar ORDER BY/LIMIT, which Doris does not support.
    """
    source_placeholders = ",".join("?" for _ in range(source_count))
    return (
        "JOIN (SELECT s.source_id,s.snapshot_id,ROW_NUMBER() OVER ("
        "PARTITION BY s.source_id ORDER BY s.published_at DESC,s.created_at DESC,s.snapshot_id DESC"
        ") AS snapshot_rank FROM dw_semantic_snapshots AS s "
        f"WHERE s.status='published' AND s.source_id IN ({source_placeholders})) AS published "
        "ON published.source_id=v.source_id AND published.snapshot_id=v.snapshot_id "
        "AND published.snapshot_rank=1 "
    )


def save_value_dict(source_id: str, snapshot_id: str, rows: list[dict[str, Any]]) -> int:
    """批量写入维值字典行（同一快照重跑先清后插，方言无关幂等）。

    ``value_id`` 由 ``(snapshot_id, column_id, value_text)`` 确定性生成（md5
    截断）——保留大小写/全半角不同的原文，归一化值仅用于召回。同列同原文
    在单批内去重，在不同快照各自成行；跨快照行靠 :func:`purge_value_dict` 清理。

    Args:
        source_id: 数据源 ID。
        snapshot_id: 所属快照 ID。
        rows: ``[{column_id, table_id, value_text, value_norm}]``。

    Returns:
        去重后实际写入行数（含触顶截断）。
    """
    if not rows:
        return 0
    _ensure()
    conn = _connect()
    seen: set[tuple[str, str]] = set()
    written = 0
    try:
        _exec(conn, "DELETE FROM dw_semantic_value_dict WHERE snapshot_id=?", (snapshot_id,))
        for row in rows:
            column_id, value_text = str(row["column_id"]), str(row["value_text"])
            identity = (column_id, value_text)
            if identity in seen:
                continue
            if written >= VALUE_DICT_ROW_HARD_CAP:
                break
            seen.add(identity)
            # Structured encoding keeps separators inside column names or data
            # from aliasing a different identity. Do not normalize value_text.
            value_id = hashlib.md5(
                json.dumps([snapshot_id, column_id, value_text], ensure_ascii=False,
                           separators=(",", ":")).encode("utf-8"),
                usedforsecurity=False,
            ).hexdigest()[:32]
            _exec(
                conn,
                "INSERT INTO dw_semantic_value_dict "
                "(value_id,source_id,snapshot_id,column_id,table_id,value_text,value_norm) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    value_id,
                    source_id,
                    snapshot_id,
                    column_id,
                    row["table_id"],
                    value_text,
                    row["value_norm"],
                ),
            )
            written += 1
        conn.commit()
    finally:
        conn.close()
    return written


def purge_value_dict(source_id: str, keep_snapshot_ids: list[str]) -> int:
    """删除该源中不在保留清单内的字典行（发布成功后清理旧快照）。

    Args:
        source_id: 数据源 ID。
        keep_snapshot_ids: 保留的快照 ID 列表（通常只留最新 published）。

    Returns:
        删除行数对应的快照数（快照粒度计数）。
    """
    _ensure()
    keep = set(keep_snapshot_ids)
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT DISTINCT snapshot_id FROM dw_semantic_value_dict WHERE source_id=?",
            (source_id,),
        )
        removed = 0
        for row in rows:
            snapshot_id = str(row.get("snapshot_id") or "")
            if snapshot_id and snapshot_id not in keep:
                _exec(
                    conn,
                    "DELETE FROM dw_semantic_value_dict WHERE source_id=? AND snapshot_id=?",
                    (source_id, snapshot_id),
                )
                removed += 1
        if removed:
            conn.commit()
    finally:
        conn.close()
    return removed


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符（``%``/``_``/``!``），配合 ESCAPE '!' 使用。"""
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _norm_text(value: str) -> str:
    """NFKC + lower 归一化（与写入侧 value_norm 同一刻度）。"""
    return unicodedata.normalize("NFKC", value).strip().lower()


def recall_value_dict(source_id: str, query: str, limit: int = 5) -> list[dict]:
    """维值词法召回：归一化全等优先，子串 LIKE 兜底（同刻度分档）。

    Args:
        source_id: 数据源 ID（限定最新 published 快照的字典行）。
        query: 查询词（自动 NFKC+lower 归一化）。
        limit: 返回上限（1-20）。

    Returns:
        ``[{value_id, column_id, table_id, value_text, match_type, snapshot_id}]``，
        按 ``exact > substring`` 分档排序。
    """
    needle = _norm_text(query)
    if not needle or latest_published_snapshot(source_id) is None:
        return []
    _ensure()
    conn = _connect()
    try:
        exact = _fetch_dicts(
            conn,
            "SELECT v.* FROM dw_semantic_value_dict AS v "
            f"{_latest_value_snapshot_join(1)}"
            "WHERE v.source_id=? AND v.value_norm=? ORDER BY v.column_id LIMIT ?",
            (source_id, source_id, needle, max(1, min(limit, 20))),
        )
        pattern = "%" + _escape_like(needle) + "%"
        like = _fetch_dicts(
            conn,
            "SELECT v.* FROM dw_semantic_value_dict AS v "
            f"{_latest_value_snapshot_join(1)}"
            "WHERE v.source_id=? AND v.value_norm LIKE ? ESCAPE '!' "
            "AND v.value_norm<>? ORDER BY v.column_id LIMIT ?",
            (source_id, source_id, pattern, needle, max(1, min(limit, 20))),
        )
    finally:
        conn.close()
    rows: list[dict] = []
    seen: set[str] = set()
    for match_type, batch in (("exact", exact), ("substring", like)):
        for row in batch:
            value_id = str(row.get("value_id") or "")
            if value_id in seen:
                continue
            seen.add(value_id)
            rows.append({
                "value_id": value_id,
                "column_id": str(row.get("column_id") or ""),
                "table_id": str(row.get("table_id") or ""),
                "value_text": str(row.get("value_text") or ""),
                "snapshot_id": str(row.get("snapshot_id") or ""),
                "match_type": match_type,
            })
            if len(rows) >= max(1, min(limit, 20)):
                return rows
    return rows


# ==========================================================================
# join 人工确认（dw_semantic_join_status，快照不可变 → 覆盖层）
# ==========================================================================

JOIN_STATUS_VERIFIED = "verified"
JOIN_STATUS_REJECTED = "rejected"


def save_join_status(
    join_node_id: str,
    source_id: str,
    status: str,
    confirmed_by: str,
    note: str = "",
) -> dict:
    """写入/更新一条 join 人工确认（幂等 upsert：先删后插）。

    Args:
        join_node_id: ``JoinPathMeta.node_id``（md5(left|right)）。
        source_id: 数据源 ID。
        status: ``verified`` | ``rejected``。
        confirmed_by: 确认人标识。
        note: 备注说明。

    Returns:
        落库后的行。
    """
    if status not in (JOIN_STATUS_VERIFIED, JOIN_STATUS_REJECTED):
        raise ValueError(f"status 只允许 {JOIN_STATUS_VERIFIED}/{JOIN_STATUS_REJECTED}，收到 {status!r}")
    _ensure()
    now = _now()
    conn = _connect()
    try:
        _exec(conn, "DELETE FROM dw_semantic_join_status WHERE join_node_id=?", (join_node_id,))
        _exec(
            conn,
            "INSERT INTO dw_semantic_join_status "
            "(join_node_id,source_id,status,note,confirmed_by,confirmed_at) VALUES (?,?,?,?,?,?)",
            (join_node_id, source_id, status, note, confirmed_by, now),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "join_node_id": join_node_id,
        "source_id": source_id,
        "status": status,
        "note": note,
        "confirmed_by": confirmed_by,
        "confirmed_at": now,
    }


def list_value_dict_texts(source_id: str, limit: int = 800) -> list[tuple[str, str]]:
    """该源字典值的向量文档（value_id, value_text）——L1 维值路向量通道的语料。

    Args:
        source_id: 数据源 ID（只读取最新 published 快照行，暂存/失败代不可见）。
        limit: 参与向量的行数上限（对齐 metrics EMB_MAX_DOCS，超出截断）。

    Returns:
        ``[(value_id, value_text)]``；无字典返回空列表。
    """
    if latest_published_snapshot(source_id) is None:
        return []
    _ensure()
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT v.value_id, v.value_text FROM dw_semantic_value_dict AS v "
            f"{_latest_value_snapshot_join(1)}"
            "WHERE v.source_id=? ORDER BY v.column_id, v.value_text LIMIT ?",
            (source_id, source_id, max(1, min(limit, 100000))),
        )
    finally:
        conn.close()
    return [(str(r.get("value_id") or ""), str(r.get("value_text") or "")) for r in rows]


def get_value_dict_rows(source_ids: list[str], value_ids: list[str]) -> list[dict]:
    """按 value_id 批量回查字典行（向量命中后补 column_id/table_id 归属）。

    Args:
        source_ids: 数据源 ID 列表（限定范围，各源只读取最新 published 代，防跨源串）。
        value_ids: 向量命中的 value_id 列表。

    Returns:
        ``[{value_id, source_id, column_id, table_id, value_text, snapshot_id}]``。
    """
    source_ids = [sid for sid in source_ids if latest_published_snapshot(sid) is not None]
    if not source_ids or not value_ids:
        return []
    _ensure()
    conn = _connect()
    try:
        placeholders_sources = ",".join("?" for _ in source_ids)
        placeholders_values = ",".join("?" for _ in value_ids)
        rows = _fetch_dicts(
            conn,
            f"SELECT v.* FROM dw_semantic_value_dict AS v "
            f"{_latest_value_snapshot_join(len(source_ids))}"
            f"WHERE v.source_id IN ({placeholders_sources}) AND v.value_id IN ({placeholders_values})",
            (*source_ids, *source_ids, *value_ids),
        )
    finally:
        conn.close()
    return [
        {
            "value_id": str(r.get("value_id") or ""),
            "source_id": str(r.get("source_id") or ""),
            "column_id": str(r.get("column_id") or ""),
            "table_id": str(r.get("table_id") or ""),
            "value_text": str(r.get("value_text") or ""),
            "snapshot_id": str(r.get("snapshot_id") or ""),
        }
        for r in rows
    ]


def list_join_status(source_id: str | None = None, status: str | None = None) -> list[dict]:
    """列出 join 人工确认记录；Release/live 共用行来源和过滤路径。"""
    from ..release import reader

    def live_rows() -> list[dict]:
        _ensure()
        conds: list[str] = []
        params: list[Any] = []
        if source_id:
            conds.append("source_id=?")
            params.append(source_id)
        if status:
            conds.append("status=?")
            params.append(status)
        sql = "SELECT * FROM dw_semantic_join_status"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY confirmed_at DESC LIMIT ?"
        params.append(500)
        conn = _connect()
        try:
            return _fetch_dicts(conn, sql, tuple(params))
        finally:
            conn.close()

    rows = [dict(row) for row in reader.current_rows("semantic_join_status", live_rows)]
    if source_id:
        rows = [row for row in rows if str(row.get("source_id") or "") == source_id]
    if status:
        rows = [row for row in rows if str(row.get("status") or "") == status]
    rows.sort(key=lambda row: str(row.get("confirmed_at") or ""), reverse=True)
    return rows[:500]
