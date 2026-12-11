# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/store.py —— ``dw_metric_*`` 六表的 CRUD。

连接层沿用 ``metrics/db.py`` 的惯例：走系统元数据库（``orchestration.db._connect``），
占位符统一写 ``?``，由 ``_exec`` 按连接类型自动适配 sqlite/MySQL。

所有写函数都接受可选 ``conn``：发布流程需要在同一连接上原子地写
release + 改修订状态 + 记录投影结果，不传则各自开连接。
"""
from __future__ import annotations

import json
import threading
import uuid
from typing import Any

from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _now

from .errors import MetricNotFound, ReleaseNotFound
from .model import (
    Binding,
    ConceptMapping,
    ExpressionSpec,
    MetricDef,
    MetricRevision,
    Release,
    as_list,
    canonical_json,
)

_write_lock = threading.Lock()


def new_id(prefix: str) -> str:
    """生成 ``<prefix>_<uuid12>`` 形式的主键。"""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _conn_or(conn: Any) -> tuple[Any, bool]:
    """返回 (连接, 是否本函数自建)。自建的需要调用方提交与关闭。"""
    if conn is not None:
        return conn, False
    return _connect(), True


def _commit_if_own(conn: Any, own: bool) -> None:
    if own:
        conn.commit()


# ==========================================================================
# dw_metric_defs —— 指标身份
# ==========================================================================
def create_def(
    *,
    workspace_id: str,
    metric_key: str,
    name: str,
    description: str = "",
    owner: str = "",
    conn: Any = None,
) -> MetricDef:
    """新建指标身份。同一 workspace 下 ``metric_key`` 已存在时返回既有记录。

    Args:
        workspace_id: 工作空间 ID。
        metric_key: 指标业务键，如 ``commerce.gmv``。
        name: 展示名。
        description: 业务说明。
        owner: 负责人。
        conn: 可选的既有连接。

    Returns:
        新建或既有的 :class:`~.model.MetricDef`。
    """
    c, own = _conn_or(conn)
    try:
        existing = get_def_by_key(workspace_id, metric_key, conn=c)
        if existing is not None:
            return existing
        now = _now()
        metric = MetricDef(
            metric_id=new_id("met"),
            workspace_id=workspace_id,
            metric_key=metric_key,
            name=name,
            description=description,
            owner=owner,
            status="draft",
            created_at=now,
            updated_at=now,
        )
        with _write_lock:
            _exec(
                c,
                "INSERT INTO dw_metric_defs (metric_id, workspace_id, metric_key, name,"
                " description, owner, status, current_revision_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (metric.metric_id, metric.workspace_id, metric.metric_key, metric.name,
                 metric.description, metric.owner, metric.status, metric.current_revision_id,
                 metric.created_at, metric.updated_at),
            )
            _commit_if_own(c, own)
        return metric
    finally:
        if own:
            c.close()


def _row_to_def(row: dict) -> MetricDef:
    return MetricDef(
        metric_id=row["metric_id"],
        workspace_id=row["workspace_id"],
        metric_key=row["metric_key"],
        name=row["name"],
        description=row.get("description") or "",
        owner=row.get("owner") or "",
        status=row.get("status") or "draft",
        current_revision_id=row.get("current_revision_id"),
        created_at=row.get("created_at") or "",
        updated_at=row.get("updated_at") or "",
    )


def get_def(metric_id: str, *, conn: Any = None) -> MetricDef | None:
    """按主键取指标身份。"""
    c, own = _conn_or(conn)
    try:
        row = _fetch_one_dict(c, "SELECT * FROM dw_metric_defs WHERE metric_id = ?", (metric_id,))
        return _row_to_def(row) if row else None
    finally:
        if own:
            c.close()


def get_def_by_key(workspace_id: str, metric_key: str, *, conn: Any = None) -> MetricDef | None:
    """按 (workspace, metric_key) 取指标身份。"""
    c, own = _conn_or(conn)
    try:
        row = _fetch_one_dict(
            c,
            "SELECT * FROM dw_metric_defs WHERE workspace_id = ? AND metric_key = ?",
            (workspace_id, metric_key),
        )
        return _row_to_def(row) if row else None
    finally:
        if own:
            c.close()


def list_defs(
    workspace_id: str, *, keyword: str | None = None, conn: Any = None
) -> list[MetricDef]:
    """列出工作空间下的指标身份，可按关键词过滤。

    Args:
        workspace_id: 工作空间。
        keyword: 非空时对 ``metric_key`` / ``name`` / ``description`` 做包含匹配
            （参数化 LIKE，供管理页搜索；空白关键词等价于不过滤）。
        conn: 可选的既有连接。
    """
    c, own = _conn_or(conn)
    try:
        text = (keyword or "").strip()
        if text:
            pattern = f"%{text}%"
            rows = _fetch_dicts(
                c,
                "SELECT * FROM dw_metric_defs WHERE workspace_id = ?"
                " AND (metric_key LIKE ? OR name LIKE ? OR description LIKE ?)"
                " ORDER BY metric_key",
                (workspace_id, pattern, pattern, pattern),
            )
        else:
            rows = _fetch_dicts(
                c,
                "SELECT * FROM dw_metric_defs WHERE workspace_id = ? ORDER BY metric_key",
                (workspace_id,),
            )
        return [_row_to_def(r) for r in rows]
    finally:
        if own:
            c.close()


_DEF_SORT_COLUMNS = {
    "metric_key": "d.metric_key",
    "name": "d.name",
    "updated_at": "d.updated_at",
    "revision_count": "revision_count",
}


def list_defs_page(
    workspace_id: str,
    *,
    keyword: str | None = None,
    status: str | None = None,
    sort: str = "metric_key",
    order: str = "asc",
    page: int = 0,
    page_size: int = 0,
    conn: Any = None,
) -> dict:
    """指标管理页的分页查询：筛选/排序/分页下推 SQL。

    Args:
        workspace_id: 工作空间。
        keyword: 对 ``metric_key`` / ``name`` / ``description`` 的包含匹配。
        status: ``published`` = 存在已发布修订；``draft`` = 没有；其他值不过滤。
        sort: 白名单列（metric_key / name / updated_at / revision_count）。
        order: ``asc`` / ``desc``；非法值按 asc。
        page: 从 1 开始；``<=0`` 表示不分页（兼容 dwcli 等全量调用方）。
        page_size: 每页条数；``<=0`` 表示不分页。
        conn: 可选的既有连接。

    Returns:
        ``{"rows": [{"def", "revision_count", "has_published"}], "total",
        "page", "page_size", "status_counts"}``——``status_counts`` 是全空间
        计数（不受筛选影响，供 KPI/筛选徽章）。
    """
    c, own = _conn_or(conn)
    try:
        where = ["d.workspace_id = ?"]
        params: list[Any] = [workspace_id]
        text = (keyword or "").strip()
        if text:
            pattern = f"%{text}%"
            where.append("(d.metric_key LIKE ? OR d.name LIKE ? OR d.description LIKE ?)")
            params.extend([pattern, pattern, pattern])
        if status == "published":
            where.append(
                "EXISTS (SELECT 1 FROM dw_metric_revisions r"
                " WHERE r.metric_id = d.metric_id AND r.status = 'published')")
        elif status == "draft":
            where.append(
                "NOT EXISTS (SELECT 1 FROM dw_metric_revisions r"
                " WHERE r.metric_id = d.metric_id AND r.status = 'published')")
        clause = " WHERE " + " AND ".join(where)
        limit_clause = ""
        query_params: list[Any] = list(params)
        if page > 0 and page_size > 0:
            limit_clause = " LIMIT ? OFFSET ?"
            query_params += [int(page_size), (int(page) - 1) * int(page_size)]
        sort_expr = _DEF_SORT_COLUMNS.get(sort, _DEF_SORT_COLUMNS["metric_key"])
        direction = "DESC" if str(order).lower() == "desc" else "ASC"
        rows = _fetch_dicts(
            c,
            "SELECT d.*,"
            " (SELECT COUNT(*) FROM dw_metric_revisions r WHERE r.metric_id = d.metric_id)"
            " AS revision_count,"
            " (SELECT COUNT(*) FROM dw_metric_revisions r WHERE r.metric_id = d.metric_id"
            " AND r.status = 'published') AS published_count"
            " FROM dw_metric_defs d" + clause
            + f" ORDER BY {sort_expr} {direction}, d.metric_key ASC" + limit_clause,
            tuple(query_params),
        )
        total = int(_fetch_one_dict(
            c,
            "SELECT COUNT(*) AS n FROM dw_metric_defs d" + clause,
            tuple(params),
        )["n"])
        counts_row = _fetch_one_dict(
            c,
            "SELECT"
            " SUM(CASE WHEN COALESCE(p.n, 0) > 0 THEN 1 ELSE 0 END) AS published,"
            " SUM(CASE WHEN COALESCE(p.n, 0) = 0 THEN 1 ELSE 0 END) AS draft"
            " FROM dw_metric_defs d"
            " LEFT JOIN (SELECT metric_id, COUNT(*) AS n FROM dw_metric_revisions"
            " WHERE status = 'published' GROUP BY metric_id) p"
            " ON p.metric_id = d.metric_id"
            " WHERE d.workspace_id = ?",
            (workspace_id,),
        ) or {}
        return {
            "rows": [{
                "def": _row_to_def(row),
                "revision_count": int(row.get("revision_count") or 0),
                "has_published": int(row.get("published_count") or 0) > 0,
            } for row in rows],
            "total": total,
            "page": int(page),
            "page_size": int(page_size),
            "status_counts": {
                "published": int(counts_row.get("published") or 0),
                "draft": int(counts_row.get("draft") or 0),
            },
        }
    finally:
        if own:
            c.close()


def update_def(
    metric_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    owner: str | None = None,
    conn: Any = None,
) -> MetricDef | None:
    """更新指标身份的可变字段（口径在修订里，不在此处）。

    Args:
        metric_id: 指标主键。
        name: 新展示名；None 表示不改。
        description: 新业务说明；None 表示不改。
        owner: 新负责人；None 表示不改。

    Returns:
        更新后的指标身份；指标不存在时为 None。
    """
    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = name
    if description is not None:
        updates["description"] = description
    if owner is not None:
        updates["owner"] = owner
    if updates:
        updates["updated_at"] = _now()
    c, own = _conn_or(conn)
    try:
        if updates:
            assignments = ", ".join(f"{key} = ?" for key in updates)
            with _write_lock:
                _exec(
                    c,
                    f"UPDATE dw_metric_defs SET {assignments} WHERE metric_id = ?",
                    (*updates.values(), metric_id),
                )
                _commit_if_own(c, own)
        return get_def(metric_id, conn=c)
    finally:
        if own:
            c.close()


def delete_def(metric_id: str, *, conn: Any = None) -> int:
    """删除指标身份行，返回删除行数（级联由调用方按修订逐层清理）。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            cursor = _exec(
                c, "DELETE FROM dw_metric_defs WHERE metric_id = ?", (metric_id,))
            deleted = int(getattr(cursor, "rowcount", 0) or 0)
            _commit_if_own(c, own)
        return deleted
    finally:
        if own:
            c.close()


def touch_def(metric_id: str, *, conn: Any = None) -> None:
    """只刷新 ``updated_at``（新建修订等身份未变但内容变化的场景）。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "UPDATE dw_metric_defs SET updated_at = ? WHERE metric_id = ?",
                (_now(), metric_id),
            )
            _commit_if_own(c, own)
    finally:
        if own:
            c.close()


def set_current_revision(
    metric_id: str, revision_id: str, *, status: str = "active", conn: Any = None
) -> None:
    """把指标身份的当前修订指向 ``revision_id``。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "UPDATE dw_metric_defs SET current_revision_id = ?, status = ?, updated_at = ?"
                " WHERE metric_id = ?",
                (revision_id, status, _now(), metric_id),
            )
            _commit_if_own(c, own)
    finally:
        if own:
            c.close()


# ==========================================================================
# dw_metric_revisions —— 不可变口径版本
# ==========================================================================
_REV_COLS = (
    "revision_id, metric_id, workspace_id, revision_no, metric_type, datatype, unit,"
    " display_name, synonyms, expression_json, fixed_filters_json, time_dimension,"
    " allowed_dimensions_json, time_grains_json, timezone, calendar, dependencies_json,"
    " zero_denominator, additivity_json, subject_iri, status, source_type, ossie_raw,"
    " definition_ref, definition_hash, created_at"
)


def create_revision(rev: MetricRevision, *, conn: Any = None) -> MetricRevision:
    """写入一条修订。调用方须已算好 ``definition_hash`` 与 ``definition_ref``。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                f"INSERT INTO dw_metric_revisions ({_REV_COLS})"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rev.revision_id, rev.metric_id, rev.workspace_id, rev.revision_no,
                    rev.metric_type, rev.datatype, rev.unit, rev.display_name,
                    canonical_json(list(rev.synonyms)), canonical_json(rev.expression.to_json_obj()),
                    canonical_json([dict(f) for f in rev.fixed_filters]), rev.time_dimension,
                    canonical_json(list(rev.allowed_dimensions)), canonical_json(list(rev.time_grains)),
                    rev.timezone, rev.calendar, canonical_json(list(rev.dependencies)),
                    rev.zero_denominator, canonical_json(dict(rev.additivity)), rev.subject_iri,
                    rev.status, rev.source_type, rev.ossie_raw, rev.definition_ref,
                    rev.definition_hash, rev.created_at,
                ),
            )
            _commit_if_own(c, own)
        return rev
    finally:
        if own:
            c.close()


def _row_to_revision(row: dict) -> MetricRevision:
    return MetricRevision(
        revision_id=row["revision_id"],
        metric_id=row["metric_id"],
        workspace_id=row["workspace_id"],
        revision_no=int(row.get("revision_no") or 0),
        metric_type=row.get("metric_type") or "atomic",
        datatype=row.get("datatype") or "",
        unit=row.get("unit") or "",
        display_name=row.get("display_name") or "",
        synonyms=tuple(as_list(row.get("synonyms"))),
        expression=ExpressionSpec.from_json_obj(row.get("expression_json")),
        fixed_filters=tuple(dict(f) for f in as_list(row.get("fixed_filters_json"))),
        time_dimension=row.get("time_dimension") or "",
        allowed_dimensions=tuple(as_list(row.get("allowed_dimensions_json"))),
        time_grains=tuple(as_list(row.get("time_grains_json"))),
        timezone=row.get("timezone") or "",
        calendar=row.get("calendar") or "",
        dependencies=tuple(as_list(row.get("dependencies_json"))),
        zero_denominator=row.get("zero_denominator") or "",
        additivity=_parse_json_dict(row.get("additivity_json")),
        subject_iri=row.get("subject_iri") or "",
        status=row.get("status") or "draft",
        source_type=row.get("source_type") or "manual",
        ossie_raw=row.get("ossie_raw") or "",
        definition_ref=row.get("definition_ref") or "",
        definition_hash=row.get("definition_hash") or "",
        created_at=row.get("created_at") or "",
    )


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    """把 JSON 串或 dict 统一成 dict；无法解析时返回空 dict（不抛）。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def get_revision(revision_id: str, *, conn: Any = None) -> MetricRevision | None:
    """按主键取修订。"""
    c, own = _conn_or(conn)
    try:
        row = _fetch_one_dict(
            c, "SELECT * FROM dw_metric_revisions WHERE revision_id = ?", (revision_id,))
        return _row_to_revision(row) if row else None
    finally:
        if own:
            c.close()


def get_revision_or_raise(revision_id: str, *, conn: Any = None) -> MetricRevision:
    """按主键取修订，不存在抛 :class:`~.errors.MetricNotFound`。"""
    rev = get_revision(revision_id, conn=conn)
    if rev is None:
        raise MetricNotFound(f"修订 {revision_id} 不存在")
    return rev


def list_revisions(metric_id: str, *, conn: Any = None) -> list[MetricRevision]:
    """列出某指标的全部修订，按版本号倒序。"""
    c, own = _conn_or(conn)
    try:
        rows = _fetch_dicts(
            c,
            "SELECT * FROM dw_metric_revisions WHERE metric_id = ? ORDER BY revision_no DESC",
            (metric_id,),
        )
        return [_row_to_revision(r) for r in rows]
    finally:
        if own:
            c.close()


def list_revisions_by_ids(revision_ids: list[str], *, conn: Any = None) -> list[MetricRevision]:
    """按 ID 集合批量取修订。空集合直接返回空列表（不发 SQL）。"""
    if not revision_ids:
        return []
    c, own = _conn_or(conn)
    try:
        placeholders = ", ".join("?" for _ in revision_ids)
        rows = _fetch_dicts(
            c,
            f"SELECT * FROM dw_metric_revisions WHERE revision_id IN ({placeholders})",
            tuple(revision_ids),
        )
        return [_row_to_revision(r) for r in rows]
    finally:
        if own:
            c.close()


def next_revision_no(metric_id: str, *, conn: Any = None) -> int:
    """下一个修订号，从 1 开始。"""
    c, own = _conn_or(conn)
    try:
        row = _fetch_one_dict(
            c,
            "SELECT MAX(revision_no) AS max_no FROM dw_metric_revisions WHERE metric_id = ?",
            (metric_id,),
        )
        return int((row or {}).get("max_no") or 0) + 1
    finally:
        if own:
            c.close()


def update_revision_status(revision_id: str, status: str, *, conn: Any = None) -> None:
    """改修订状态。修订口径本身不可变，只有状态可变。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "UPDATE dw_metric_revisions SET status = ? WHERE revision_id = ?",
                (status, revision_id),
            )
            _commit_if_own(c, own)
    finally:
        if own:
            c.close()


def find_revision_by_hash(
    workspace_id: str, definition_hash: str, *, conn: Any = None
) -> MetricRevision | None:
    """按定义哈希查已存在修订，用于导入幂等。"""
    c, own = _conn_or(conn)
    try:
        row = _fetch_one_dict(
            c,
            "SELECT * FROM dw_metric_revisions WHERE workspace_id = ? AND definition_hash = ?"
            " ORDER BY revision_no DESC",
            (workspace_id, definition_hash),
        )
        return _row_to_revision(row) if row else None
    finally:
        if own:
            c.close()


def delete_revisions_for_metric(metric_id: str, *, conn: Any = None) -> int:
    """删除某指标的全部修订，返回删除行数（绑定/映射由调用方先级联清理）。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            cursor = _exec(
                c, "DELETE FROM dw_metric_revisions WHERE metric_id = ?", (metric_id,))
            deleted = int(getattr(cursor, "rowcount", 0) or 0)
            _commit_if_own(c, own)
        return deleted
    finally:
        if own:
            c.close()


# ==========================================================================
# dw_metric_bindings —— 物理绑定
# ==========================================================================
def create_binding(binding: Binding, *, conn: Any = None) -> Binding:
    """写入一条绑定。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "INSERT INTO dw_metric_bindings (binding_id, revision_id, workspace_id,"
                " datasource_alias, datasource_ref, source_table, column_map_json,"
                " verify_status, verify_detail, verified_at, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (binding.binding_id, binding.revision_id, binding.workspace_id,
                 binding.datasource_alias, binding.datasource_ref, binding.source_table,
                 canonical_json(dict(binding.column_map)), binding.verify_status,
                 binding.verify_detail, binding.verified_at, binding.created_at),
            )
            _commit_if_own(c, own)
        return binding
    finally:
        if own:
            c.close()


def _row_to_binding(row: dict) -> Binding:
    column_map = _parse_json_dict(row.get("column_map_json"))
    return Binding(
        binding_id=row["binding_id"],
        revision_id=row["revision_id"],
        workspace_id=row["workspace_id"],
        datasource_alias=row.get("datasource_alias") or "",
        datasource_ref=row.get("datasource_ref") or "",
        source_table=row.get("source_table") or "",
        column_map={str(k): str(v) for k, v in column_map.items()},
        verify_status=row.get("verify_status") or "unbound",
        verify_detail=row.get("verify_detail") or "",
        verified_at=row.get("verified_at") or "",
        created_at=row.get("created_at") or "",
    )


def list_bindings(revision_id: str, *, conn: Any = None) -> list[Binding]:
    """列出某修订的绑定。"""
    c, own = _conn_or(conn)
    try:
        rows = _fetch_dicts(
            c, "SELECT * FROM dw_metric_bindings WHERE revision_id = ?", (revision_id,))
        return [_row_to_binding(r) for r in rows]
    finally:
        if own:
            c.close()


def update_binding_status(
    binding_id: str, verify_status: str, *, verify_detail: str = "", conn: Any = None
) -> None:
    """更新绑定校验状态；``verified`` 时打时间戳。"""
    c, own = _conn_or(conn)
    verified_at = _now() if verify_status == "verified" else None
    try:
        with _write_lock:
            _exec(
                c,
                "UPDATE dw_metric_bindings SET verify_status = ?, verify_detail = ?,"
                " verified_at = ? WHERE binding_id = ?",
                (verify_status, verify_detail, verified_at, binding_id),
            )
            _commit_if_own(c, own)
    finally:
        if own:
            c.close()


def rebind_datasource_refs(
    workspace_id: str, old_ref: str, new_ref: str, *, conn: Any = None
) -> int:
    """数据源换绑后级联改写绑定引用：与 ``old_ref`` 物理等价的行统一指向 ``new_ref``。

    数据源编辑换 ref（如 MySQL 迁移 IP）时 workspace 的 business_db_ref 会
    级联换绑，但历史指标绑定若仍指向旧 ref，metric query 按绑定 ref 做
    权限校验会以「db_ref is not allowed」被拒——绑定必须跟着源走。

    Args:
        workspace_id: 工作空间 ID（限定改写范围）。
        old_ref: 换绑前的数据源 ref。
        new_ref: 换绑后的数据源 ref。
        conn: 可选的既有连接。

    Returns:
        实际改写的绑定行数。
    """
    from dataswarm.knowledge.engine.common.workspace_context import same_physical_ref

    c, own = _conn_or(conn)
    try:
        rows = _fetch_dicts(
            c, "SELECT DISTINCT datasource_ref FROM dw_metric_bindings WHERE workspace_id = ?",
            (workspace_id,))
        updated = 0
        with _write_lock:
            for row in rows:
                ref = str(row.get("datasource_ref") or "")
                if not ref or not same_physical_ref(ref, old_ref):
                    continue
                cur = _exec(
                    c,
                    "UPDATE dw_metric_bindings SET datasource_ref = ?"
                    " WHERE workspace_id = ? AND datasource_ref = ?",
                    (new_ref, workspace_id, ref))
                updated += int(getattr(cur, "rowcount", 0) or 0)
            _commit_if_own(c, own)
        return updated
    finally:
        if own:
            c.close()


def delete_bindings_for_revision(revision_id: str, *, conn: Any = None) -> int:
    """删除某修订的全部物理绑定，返回删除行数（指标删除级联用）。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            cursor = _exec(
                c, "DELETE FROM dw_metric_bindings WHERE revision_id = ?", (revision_id,))
            deleted = int(getattr(cursor, "rowcount", 0) or 0)
            _commit_if_own(c, own)
        return deleted
    finally:
        if own:
            c.close()


# ==========================================================================
# dw_metric_releases —— 发布批次
# ==========================================================================
def create_release(release: Release, *, conn: Any = None) -> Release:
    """写入一个发布批次。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "INSERT INTO dw_metric_releases (release_id, workspace_id, label, status,"
                " revision_ids_json, manifest_json, checksum, projection_graph,"
                " projection_status, error_code, error_message, projected_at, published_at,"
                " published_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (release.release_id, release.workspace_id, release.label, release.status,
                 canonical_json(list(release.revision_ids)), canonical_json(dict(release.manifest)),
                 release.checksum, release.projection_graph, release.projection_status,
                 release.error_code, release.error_message, release.projected_at,
                 release.published_at, release.published_by, release.created_at),
            )
            _commit_if_own(c, own)
        return release
    finally:
        if own:
            c.close()


def _row_to_release(row: dict) -> Release:
    manifest = _parse_json_dict(row.get("manifest_json"))
    return Release(
        release_id=row["release_id"],
        workspace_id=row["workspace_id"],
        label=row.get("label") or "",
        status=row.get("status") or "draft",
        revision_ids=tuple(as_list(row.get("revision_ids_json"))),
        manifest=manifest,
        checksum=row.get("checksum") or "",
        projection_graph=row.get("projection_graph") or "",
        projection_status=row.get("projection_status") or "pending",
        error_code=row.get("error_code") or "",
        error_message=row.get("error_message") or "",
        projected_at=row.get("projected_at") or "",
        published_at=row.get("published_at") or "",
        published_by=row.get("published_by") or "",
        created_at=row.get("created_at") or "",
    )


def get_release(release_id: str, *, conn: Any = None) -> Release | None:
    """按主键取发布批次。"""
    c, own = _conn_or(conn)
    try:
        row = _fetch_one_dict(
            c, "SELECT * FROM dw_metric_releases WHERE release_id = ?", (release_id,))
        return _row_to_release(row) if row else None
    finally:
        if own:
            c.close()


def get_release_or_raise(release_id: str, *, conn: Any = None) -> Release:
    """按主键取发布批次，不存在抛 :class:`~.errors.ReleaseNotFound`。"""
    release = get_release(release_id, conn=conn)
    if release is None:
        raise ReleaseNotFound(f"发布批次 {release_id} 不存在")
    return release


def get_active_release(workspace_id: str, *, conn: Any = None) -> Release | None:
    """取当前生效的发布批次（``status=published`` 里最新的一个）。"""
    c, own = _conn_or(conn)
    try:
        row = _fetch_one_dict(
            c,
            "SELECT * FROM dw_metric_releases WHERE workspace_id = ? AND status = 'published'"
            " ORDER BY created_at DESC",
            (workspace_id,),
        )
        return _row_to_release(row) if row else None
    finally:
        if own:
            c.close()


def list_releases(workspace_id: str, *, conn: Any = None) -> list[Release]:
    """列出工作空间下的发布批次，按创建时间倒序。"""
    c, own = _conn_or(conn)
    try:
        rows = _fetch_dicts(
            c,
            "SELECT * FROM dw_metric_releases WHERE workspace_id = ? ORDER BY created_at DESC",
            (workspace_id,),
        )
        return [_row_to_release(r) for r in rows]
    finally:
        if own:
            c.close()


def update_release(release_id: str, **fields: Any) -> None:
    """按列名更新发布批次。列名取自白名单，杜绝 SQL 注入。"""
    allowed = {
        "label", "status", "revision_ids_json", "manifest_json", "checksum",
        "projection_graph", "projection_status", "error_code", "error_message",
        "projected_at", "published_at", "published_by",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    assignments = ", ".join(f"{k} = ?" for k in updates)
    conn = _connect()
    try:
        with _write_lock:
            _exec(
                conn,
                f"UPDATE dw_metric_releases SET {assignments} WHERE release_id = ?",
                (*updates.values(), release_id),
            )
            conn.commit()
    finally:
        conn.close()


def revoke_other_releases(workspace_id: str, keep_release_id: str, *, conn: Any = None) -> int:
    """把除 ``keep_release_id`` 外的已发布批次标记为 revoked。返回受影响行数。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            cur = _exec(
                c,
                "UPDATE dw_metric_releases SET status = 'revoked' WHERE workspace_id = ?"
                " AND status = 'published' AND release_id <> ?",
                (workspace_id, keep_release_id),
            )
            _commit_if_own(c, own)
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
    finally:
        if own:
            c.close()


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
    """列出某修订的映射，可按状态过滤。"""
    c, own = _conn_or(conn)
    try:
        if status:
            rows = _fetch_dicts(
                c,
                "SELECT * FROM dw_metric_concept_map WHERE revision_id = ? AND status = ?",
                (revision_id, status),
            )
        else:
            rows = _fetch_dicts(
                c, "SELECT * FROM dw_metric_concept_map WHERE revision_id = ?", (revision_id,))
        return [_row_to_mapping(r) for r in rows]
    finally:
        if own:
            c.close()


def list_confirmed_maps(
    revision_ids: list[str], *, conn: Any = None
) -> list[ConceptMapping]:
    """批量取多个修订的已确认映射。空集合直接返回空列表。"""
    if not revision_ids:
        return []
    c, own = _conn_or(conn)
    try:
        placeholders = ", ".join("?" for _ in revision_ids)
        rows = _fetch_dicts(
            c,
            "SELECT * FROM dw_metric_concept_map WHERE status = 'confirmed'"
            f" AND revision_id IN ({placeholders})",
            tuple(revision_ids),
        )
        return [_row_to_mapping(r) for r in rows]
    finally:
        if own:
            c.close()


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
    """按目标反查映射（术语 → 哪些指标绑了它）。

    绑定接口据此提示「该术语已被别的指标绑定」——一个术语链到多个指标时
    分析入口无法直达（短路判定的链分叉条件）。
    """
    c, own = _conn_or(conn)
    try:
        sql = ("SELECT * FROM dw_metric_concept_map WHERE workspace_id = ?"
               " AND relation_type = ? AND target_ref = ?")
        params: tuple[Any, ...] = (workspace_id, relation_type, target_ref)
        if status:
            sql += " AND status = ?"
            params = (*params, status)
        return [_row_to_mapping(r) for r in _fetch_dicts(c, sql, params)]
    finally:
        if own:
            c.close()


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


# ==========================================================================
# dw_metric_query_log —— 查询追溯
# ==========================================================================
def log_query(record: dict[str, Any], *, conn: Any = None) -> str:
    """写一条查询追溯记录。成功与失败都要写。

    Args:
        record: 列名 → 值。缺 ``query_id`` / ``created_at`` 时自动补。
        conn: 可选的既有连接。

    Returns:
        query_id。
    """
    query_id = record.get("query_id") or new_id("mq")
    created_at = record.get("created_at") or _now()
    columns = (
        "query_id, workspace_id, session_id, question, query_spec_json, path, authoritative,"
        " release_id, revision_ids_json, generated_sql, sql_params_json, dialect,"
        " validation_json, executed, row_count, elapsed_ms, model_name, context_digest,"
        " schema_snapshot_id, degraded_reason, feedback, error_code, error_message, created_at"
    )
    values = (
        query_id, record.get("workspace_id") or "", record.get("session_id"),
        record.get("question"), record.get("query_spec_json"), record.get("path"),
        1 if record.get("authoritative", True) else 0, record.get("release_id"),
        record.get("revision_ids_json"), record.get("generated_sql"),
        record.get("sql_params_json"), record.get("dialect"), record.get("validation_json"),
        1 if record.get("executed") else 0, record.get("row_count"), record.get("elapsed_ms"),
        record.get("model_name"), record.get("context_digest"), record.get("schema_snapshot_id"),
        record.get("degraded_reason"), record.get("feedback") or "none",
        record.get("error_code"), record.get("error_message"), created_at,
    )
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                f"INSERT INTO dw_metric_query_log ({columns})"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
            _commit_if_own(c, own)
        return query_id
    finally:
        if own:
            c.close()


def list_queries(workspace_id: str, *, limit: int = 50, conn: Any = None) -> list[dict]:
    """列出最近的查询追溯记录。"""
    c, own = _conn_or(conn)
    try:
        return _fetch_dicts(
            c,
            "SELECT * FROM dw_metric_query_log WHERE workspace_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (workspace_id, int(limit)),
        )
    finally:
        if own:
            c.close()


# ==========================================================================
# 词法召回（指标身份 + 当前发布修订的关键词匹配）
# ==========================================================================
def search_defs(
    workspace_id: str, query: str, *, limit: int = 20, conn: Any = None
) -> list[tuple[MetricDef, float, str]]:
    """按关键词召回指标，返回 (指标, 分数, 命中字段)。

    打分权重：name > metric_key > 同义词 > 描述（沿旧 ``search_metrics``
    的口径，作用于新表）。分值归一到 0~1。

    Args:
        workspace_id: 工作空间。
        query: 自然语言问题或关键词。
        limit: 返回上限。
        conn: 可选的既有连接。

    Returns:
        ``(MetricDef, score, matched_on)`` 列表，按分数降序。
    """
    text = (query or "").strip()
    if not text:
        return []
    terms = [t for t in _tokenize(text) if len(t) >= 2] or [text]
    c, own = _conn_or(conn)
    try:
        rows = _fetch_dicts(
            c,
            "SELECT d.*, r.display_name AS rev_display, r.synonyms AS rev_synonyms"
            " FROM dw_metric_defs d"
            " LEFT JOIN dw_metric_revisions r ON r.revision_id = d.current_revision_id"
            " WHERE d.workspace_id = ?",
            (workspace_id,),
        )
    finally:
        if own:
            c.close()
    scored: list[tuple[MetricDef, float, str]] = []
    for row in rows:
        name = (row.get("rev_display") or row.get("name") or "").strip()
        key = (row.get("metric_key") or "").strip()
        synonyms = as_list(row.get("rev_synonyms"))
        score = 0.0
        matched = ""
        for term in terms:
            tl = term.lower()
            if tl and tl in name.lower():
                if score < 0.9:
                    score, matched = 0.9, "name"
            elif tl and tl in key.lower():
                if score < 0.8:
                    score, matched = 0.8, "metric_key"
            elif any(tl in str(s).lower() for s in synonyms):
                if score < 0.7:
                    score, matched = 0.7, "synonym"
        if score > 0:
            row.pop("rev_display", None)
            row.pop("rev_synonyms", None)
            scored.append((_row_to_def(row), score, matched))
    scored.sort(key=lambda item: (-item[1], item[0].metric_key))
    return scored[:limit]


def _tokenize(text: str) -> list[str]:
    """粗分词：按空白与常见标点切，英文整词保留，中文按 2-gram。"""
    import re

    out: list[str] = []
    for chunk in re.split(r"[\s,，。;；?？!！、/|]+", text):
        if not chunk:
            continue
        if re.fullmatch(r"[A-Za-z0-9_.\-]+", chunk):
            out.append(chunk)
        else:
            out.extend(chunk[i:i + 2] for i in range(len(chunk) - 1))
    return out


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
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (verified_id, record.get("workspace_id") or "", record.get("revision_ids_json"),
                 record.get("query_spec_digest"), record.get("sql_text"),
                 record.get("dialect"), record.get("scope_json"),
                 record.get("schema_snapshot_id"), record.get("release_id"),
                 record.get("confirmed_by"), record.get("confirmed_at") or _now(),
                 int(record.get("hit_count") or 0), record.get("created_at") or _now()),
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
    c, own = _conn_or(conn)
    try:
        return _fetch_one_dict(
            c,
            "SELECT * FROM dw_metric_verified_sql WHERE workspace_id = ?"
            " AND query_spec_digest = ? ORDER BY hit_count DESC",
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


def list_verified_sql(workspace_id: str, *, limit: int = 20, conn: Any = None) -> list[dict]:
    """列出已确认 SQL 池（few-shot 用，按命中数降序）。"""
    c, own = _conn_or(conn)
    try:
        return _fetch_dicts(
            c,
            "SELECT * FROM dw_metric_verified_sql WHERE workspace_id = ?"
            " ORDER BY hit_count DESC, created_at DESC LIMIT ?",
            (workspace_id, int(limit)),
        )
    finally:
        if own:
            c.close()


def update_query_feedback(query_id: str, feedback: str, *, conn: Any = None) -> None:
    """更新查询追溯行的反馈标记（none/verified/rejected）。"""
    c, own = _conn_or(conn)
    try:
        with _write_lock:
            _exec(
                c,
                "UPDATE dw_metric_query_log SET feedback = ? WHERE query_id = ?",
                (feedback, query_id),
            )
            _commit_if_own(c, own)
    finally:
        if own:
            c.close()


def get_query(query_id: str, *, conn: Any = None) -> dict | None:
    """按主键取查询追溯行。"""
    c, own = _conn_or(conn)
    try:
        return _fetch_one_dict(
            c, "SELECT * FROM dw_metric_query_log WHERE query_id = ?", (query_id,))
    finally:
        if own:
            c.close()


def has_verified_sql_for(
    workspace_id: str, metric_keys: list[str], *, conn: Any = None
) -> bool:
    """该 workspace 是否有覆盖这些 metric_key 的已确认 SQL（候选打分的第三路）。"""
    if not metric_keys:
        return False
    c, own = _conn_or(conn)
    try:
        for key in metric_keys:
            # 按 scope_json 里的 metric_keys 查：池行钉的是 revision_ids，
            # 对 revision_ids_json LIKE key 永远不命中（verified 通道曾因此静默死掉）
            row = _fetch_one_dict(
                c,
                "SELECT verified_id FROM dw_metric_verified_sql WHERE workspace_id = ?"
                " AND scope_json LIKE ? LIMIT 1",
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
