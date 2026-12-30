# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/store/defs.py —— 指标定义（dw_metric_defs）CRUD 与词法检索（自 store.py 巨石按实体拆分，纯搬运）。

连接层沿用 ``metrics/db.py`` 惯例（见 ``_db.py``）：占位符统一写 ``?``，
由 ``_exec`` 按连接类型自动适配 sqlite/MySQL；写函数接受可选 ``conn``
供发布流程在同一连接上原子多写。
"""
from __future__ import annotations

from typing import Any

from dataswarm.knowledge.engine.common.meta_db import _exec, _fetch_dicts, _fetch_one_dict, _now

from ..model import (
    MetricDef,
    as_list,
)
from ._db import _commit_if_own, _conn_or, _write_lock, new_id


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
    """按主键取指标身份；Release/live 只切换行来源，统一走同一转换器。"""
    from ...release import reader

    def live_rows() -> list[dict]:
        c, own = _conn_or(conn)
        try:
            return _fetch_dicts(c, "SELECT * FROM dw_metric_defs WHERE metric_id = ?", (metric_id,))
        finally:
            if own:
                c.close()

    rows = reader.current_rows("metric_defs", live_rows)
    row = next((item for item in rows if str(item.get("metric_id") or "") == metric_id), None)
    return _row_to_def(row) if row else None


def get_def_by_key(workspace_id: str, metric_key: str, *, conn: Any = None) -> MetricDef | None:
    """按 (workspace, metric_key) 取指标身份；Release/live 共用行转换路径。"""
    from ...release import reader

    def live_rows() -> list[dict]:
        c, own = _conn_or(conn)
        try:
            return _fetch_dicts(c, "SELECT * FROM dw_metric_defs WHERE workspace_id = ? AND metric_key = ?",
                                (workspace_id, metric_key))
        finally:
            if own:
                c.close()

    rows = reader.current_rows("metric_defs", live_rows)
    row = next((item for item in rows if item.get("workspace_id") == workspace_id and item.get("metric_key") == metric_key), None)
    return _row_to_def(row) if row else None


def list_defs(
    workspace_id: str, *, keyword: str | None = None, conn: Any = None
) -> list[MetricDef]:
    """列出指标身份；Release/live 共用行来源和过滤。"""
    from ...release import reader

    def live_rows() -> list[dict]:
        c, own = _conn_or(conn)
        try:
            text = (keyword or "").strip()
            if text:
                pattern = f"%{text}%"
                return _fetch_dicts(
                    c,
                    "SELECT * FROM dw_metric_defs WHERE workspace_id=? "
                    "AND (metric_key LIKE ? OR name LIKE ? OR description LIKE ?) ORDER BY metric_key",
                    (workspace_id, pattern, pattern, pattern),
                )
            return _fetch_dicts(c, "SELECT * FROM dw_metric_defs WHERE workspace_id=? ORDER BY metric_key",
                                (workspace_id,))
        finally:
            if own:
                c.close()

    rows = reader.current_rows("metric_defs", live_rows)
    text = (keyword or "").strip().lower()
    return [_row_to_def(row) for row in rows
            if row["workspace_id"] == workspace_id and (not text or any(text in str(row.get(key) or "").lower()
                               for key in ("metric_key", "name", "description")))]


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
        status: 按当前修订的 published/outdated 状态筛选；draft 为其余状态。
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
        if status in {"published", "outdated"}:
            where.append(
                "EXISTS (SELECT 1 FROM dw_metric_revisions r"
                " WHERE r.revision_id = d.current_revision_id AND r.status = ?)")
            params.append(status)
        elif status == "draft":
            where.append(
                "NOT EXISTS (SELECT 1 FROM dw_metric_revisions r"
                " WHERE r.revision_id = d.current_revision_id AND r.status IN ('published','outdated'))")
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
            " AND r.revision_id = d.current_revision_id AND r.status = 'published') AS published_count,"
            " (SELECT r.status FROM dw_metric_revisions r WHERE r.revision_id=d.current_revision_id)"
            " AS current_revision_status"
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
            " SUM(CASE WHEN r.status = 'published' THEN 1 ELSE 0 END) AS published,"
            " SUM(CASE WHEN r.status = 'outdated' THEN 1 ELSE 0 END) AS outdated,"
            " SUM(CASE WHEN r.status IS NULL OR r.status NOT IN ('published','outdated')"
            " THEN 1 ELSE 0 END) AS draft"
            " FROM dw_metric_defs d"
            " LEFT JOIN dw_metric_revisions r ON r.revision_id = d.current_revision_id"
            " WHERE d.workspace_id = ?",
            (workspace_id,),
        ) or {}
        return {
            "rows": [{
                "def": _row_to_def(row),
                "revision_count": int(row.get("revision_count") or 0),
                "has_published": int(row.get("published_count") or 0) > 0,
                "current_revision_status": row.get("current_revision_status"),
            } for row in rows],
            "total": total,
            "page": int(page),
            "page_size": int(page_size),
            "status_counts": {
                "published": int(counts_row.get("published") or 0),
                "draft": int(counts_row.get("draft") or 0),
                "outdated": int(counts_row.get("outdated") or 0),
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
    from ...release import reader

    text = (query or "").strip()
    if not text:
        return []
    terms = [t for t in _tokenize(text) if len(t) >= 2] or [text]

    def live_rows() -> list[dict]:
        c, own = _conn_or(conn)
        try:
            return _fetch_dicts(
                c,
                "SELECT d.*, r.display_name AS rev_display, r.synonyms AS rev_synonyms"
                " FROM dw_metric_defs d LEFT JOIN dw_metric_revisions r"
                " ON r.revision_id=d.current_revision_id WHERE d.workspace_id=?",
                (workspace_id,),
            )
        finally:
            if own:
                c.close()

    rows = reader.current_rows("metric_defs", live_rows)
    if any("rev_display" not in row for row in rows):
        revisions = {str(row.get("revision_id") or ""): row
                     for row in reader.current_rows("metric_revisions", list)}
        rows = [{**row, "rev_display": (revisions.get(str(row.get("current_revision_id") or "")) or {}).get("display_name", ""),
                 "rev_synonyms": (revisions.get(str(row.get("current_revision_id") or "")) or {}).get("synonyms", "")}
                for row in rows]
    scored: list[tuple[MetricDef, float, str]] = []
    for row in rows:
        if row["workspace_id"] != workspace_id:
            continue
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
            elif any(tl in str(s).lower() for s in synonyms) and score < 0.7:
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
        for segment in re.split(r"([A-Za-z0-9_.\-]+)", chunk):
            if re.fullmatch(r"[A-Za-z0-9_.\-]+", segment):
                out.append(segment)
            else:
                out.extend(segment[i:i + 2] for i in range(len(segment) - 1))
    return out


