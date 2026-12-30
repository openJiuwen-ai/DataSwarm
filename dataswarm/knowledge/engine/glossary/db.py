# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""glossary/db.py —— 术语库元数据 CRUD（dw_ontology_terms，真相源）。

表结构见 deploy/schema/ddl/dw_ontology_terms.ddl.*（双方言）。
连接层沿用 metrics/db.py 的惯例：定义 CRUD 走系统元数据库（_connect），
首次访问幂等 ensure 表结构。归一化别名冲突在写入口校验（方案 P0 §4.3）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import unicodedata
import uuid
from typing import Any, cast

from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _now

logger = logging.getLogger(__name__)

_write_lock = threading.Lock()

# scope_json 中的列表键：来源并集按这些键逐项去重（update_term_scope 消费）
_SCOPE_LIST_KEYS = ("source_ids", "table_ids", "column_ids")

# 进程内每元库 ref 只 ensure 一次（对齐 metrics/db.py 的 _ensured_once 模式）
_ensured_refs: set[str] = set()


# ==========================================================================
# 归一化与指纹（单一实现：写入口校验与对账共用）
# ==========================================================================


def normalize_alias(text: str) -> str:
    """别名归一化：NFKC（全角→半角）+ lower + 压缩内部空白。

    Args:
        text: 原始别名/术语名。

    Returns:
        归一化后的字符串；空输入返回空串。
    """
    normalized = unicodedata.normalize("NFKC", str(text or "")).lower().strip()
    return " ".join(normalized.split())


def compute_fingerprint(name: str, definition: str, synonyms: list[str]) -> str:
    """内容指纹：name + definition + 排序后 synonyms 的 sha256（启动对账判变更用）。"""
    body = "|".join([name.strip(), definition.strip(), ",".join(sorted(synonyms))])
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def parse_synonyms(raw: Any) -> list[str]:
    """synonyms 解析：list / JSON 数组字符串 / 逗号分隔字符串 → 去空去重的列表。"""
    if raw is None:
        return []
    items: list[str] = []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError(f"synonyms 不是合法 JSON 数组: {text[:50]}") from exc
            items = [str(item) for item in parsed] if isinstance(parsed, list) else []
        else:
            items = [part for part in text.replace("，", ",").split(",")]
    elif isinstance(raw, list):
        items = [str(item) for item in raw]
    else:
        raise ValueError("synonyms 必须是数组或字符串")
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not item.strip():
            continue
        if item in seen:
            continue
        seen.add(item)
        out.append(item.strip())
    return out


def parse_scope(raw: Any) -> dict:
    """scope 解析：dict / JSON 对象字符串 / None → dict（空/缺省 → {}）。"""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError(f"scope 不是合法 JSON 对象: {text[:50]}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("scope 必须是 JSON 对象")
        return parsed
    raise ValueError("scope 必须是对象")


def new_term_id() -> str:
    return f"term_{uuid.uuid4().hex[:12]}"


# ==========================================================================
# 表结构 ensure（对齐 dashboard/db.py 的懒 ensure 惯例）
# ==========================================================================


def forget_ensured(db_ref: str) -> None:
    """丢弃「该元库 schema 已就绪」的结论（元库物理文件被销毁时调用）。

    删除工作空间会级联删掉元库文件，重建同 id 空间复用同一 ``workspace_<id>.db`` 路径，
    旧结论会让新空库炸在 no such table。与 ``knowledge.store.forget_ensured`` 同口径。
    """
    _ensured_refs.discard(db_ref)


def _ensure_table() -> None:
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ref = _resolve_meta_ref()
    if ref in _ensured_refs:
        return
    ensure_system_schema(ref)
    # ensure_system_schema 只建缺失表、不 ALTER 已存在表：存量库的 scope_json
    # 必须在这里幂等补齐（方案 §3.2；先例 inspection_service._add_missing_columns）。
    _ensure_scope_column(ref)
    _ensured_refs.add(ref)


def _ensure_scope_column(meta_ref: str) -> None:
    """存量库幂等补 scope_json 列（首装新 DDL 库 no-op）。双方言。"""
    from dataswarm.knowledge.engine.access import db_connector

    try:
        cols = {
            c.get("name")
            for c in db_connector.schema(meta_ref, "dw_ontology_terms").get("columns", [])
        }
    except Exception as exc:  # noqa: BLE001 —— 探测失败不阻断：新 DDL 建的表本就有该列
        logger.warning("[glossary][warn] dw_ontology_terms 结构探测失败，跳过补列: %s", exc)
        return
    if "scope_json" in cols:
        return
    is_sqlite = db_connector.parse_db_ref(meta_ref).get("type") == "sqlite"
    conn = _connect(meta_ref)
    try:
        if is_sqlite:
            _exec(
                conn,
                "ALTER TABLE dw_ontology_terms ADD COLUMN scope_json TEXT NOT NULL DEFAULT '{}'",
            )
        else:
            # MySQL/TEXT 无常量默认值（照抄 dw_business_knowledge 的 scope_json 写法），
            # 补列后回填存量行，保证历史词条的 scope 语义为「空 scope」而非空串。
            _exec(conn, "ALTER TABLE dw_ontology_terms ADD COLUMN scope_json LONGTEXT NOT NULL")
            _exec(
                conn,
                "UPDATE dw_ontology_terms SET scope_json='{}' "
                "WHERE scope_json IS NULL OR scope_json=''",
            )
        conn.commit()
    finally:
        conn.close()


def _resolve_meta_ref() -> str:
    """目标元库 ref（与 _connect 无参同链：工作空间上下文 → legacy 常量）。"""
    from dataswarm.knowledge.engine.common import workspace_context

    try:
        return workspace_context.current_workspace().metadata_db_ref
    except Exception:  # noqa: BLE001 —— 多工作空间未设上下文等，回退模块级常量
        from dataswarm.knowledge.engine.common.meta_db import META_DB_REF

        return META_DB_REF


# ==========================================================================
# 查询
# ==========================================================================


def _decorate(term: dict) -> dict:
    """JSON 字符串列解析为对象，供 API 层直接消费（对齐 metrics/db.py）。

    ``scope_json`` 原样保留（向后兼容），另给出解析后的 ``scope`` 对象。
    """
    if not term:
        return term
    term["synonyms_list"] = parse_synonyms(term.get("synonyms"))
    term["scope"] = parse_scope(term.get("scope_json"))
    return term


def _current_term(conn, row: dict) -> dict:
    from dataswarm.knowledge.engine.common import workspace_context

    from ..semantic import associations

    term = _decorate(row)
    projected = associations.active_scope(
        conn, workspace_context.current_workspace().workspace_id or "default",
        "term", term["term_id"], term["scope"])
    return _project_term(term, projected)


def _project_term(term: dict, projected: dict) -> dict:
    """Use one visibility and invalid-target rule for live and installed term rows."""
    original_scope = term["scope"]
    had_sources = bool(original_scope.get("source_ids") or original_scope.get("physical_associations"))
    term["scope"] = projected

    def targets(scope: dict) -> set[tuple[str, str, str]]:
        return {(item["source_id"], item["target_kind"], item["target_id"])
                for item in scope.get("physical_associations") or []}

    term["physical_associations_invalid"] = had_sources and (
        any(original_scope.get(key) and original_scope.get(key) != term["scope"].get(key)
            for key in ("source_ids", "table_ids", "column_ids"))
        or not targets(original_scope).issubset(targets(term["scope"])))
    # scope_json is also consumed by vector/BM25F backfills; expose the same current view.
    term["scope_json"] = json.dumps(term["scope"], ensure_ascii=False)
    return term


def _inactive_knowledge_terms(conn, term_ids: list[str]) -> set[str]:
    """Only terms created by inactive assets are hidden; shared alignments stay active.

    Keep the stored glossary status unchanged so switching back cannot undo a
    manual retirement. Graph/vector readers must still revalidate via this DAO.
    """
    prefix = "term_knowledge_"
    asset_ids = list({term_id[len(prefix) :] for term_id in term_ids if term_id.startswith(prefix)})
    rows = []
    # Bound parameters to stay below SQLite's variable limit for large lists.
    for start in range(0, len(asset_ids), 500):
        batch = asset_ids[start : start + 500]
        rows.extend(
            _fetch_dicts(
                conn,
                "SELECT asset_id FROM dw_business_knowledge WHERE active=0 AND asset_id IN ("
                + ",".join("?" for _ in batch)
                + ")",
                tuple(batch),
            )
        )
    return {"term_knowledge_" + row["asset_id"] for row in rows}


def list_terms(
    keyword: str | None = None,
    status: str | None = None,
    include_deprecated: bool = False,
    *,
    include_inactive: bool = False,
) -> list[dict]:
    """默认隐藏停用源术语；显式 inactive 筛选/管理查询返回计算后的状态。"""
    from ..release import context as release_context

    pin = release_context.current()
    if pin is not None:
        from . import release_view

        return release_view.terms(
            pin[0], pin[1], status=status, include_deprecated=include_deprecated, keyword=keyword,
        )
    _ensure_table()
    conn = _connect()
    try:
        sql = "SELECT * FROM dw_ontology_terms"
        conds: list[str] = []
        params: list[Any] = []
        if status:
            conds.append("status=?")
            params.append("active" if status == "inactive" else status)
        elif not include_deprecated:
            conds.append("status != 'deprecated'")
        if keyword:
            kw = f"%{keyword}%"
            conds.append("(name LIKE ? OR synonyms LIKE ? OR definition LIKE ?)")
            params.extend([kw, kw, kw])
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY updated_at DESC"
        rows = _fetch_dicts(conn, sql, tuple(params))
        inactive = _inactive_knowledge_terms(conn, [row["term_id"] for row in rows])
        result = []
        for row in rows:
            if row["term_id"] in inactive and row["status"] == "active":
                row["status"] = "inactive"
            projected = _current_term(conn, row)
            if status and projected["status"] != status:
                continue
            if projected["status"] == "inactive" and status != "inactive" and not include_inactive:
                continue
            result.append(projected)
        return result
    finally:
        conn.close()


def list_terms_page(
    *,
    page: int = 0,
    page_size: int = 0,
    keyword: str | None = None,
    status: str | None = None,
    include_deprecated: bool = False,
    include_inactive: bool = False,
) -> dict:
    """分页版术语列表（过滤口径同 list_terms）。

    过滤链含停用源标记（内存态，SQL LIMIT 无法表达），分页必须在过滤完成后
    切片，否则 total 与可见行数不一致；术语量级小，内存切片无额外成本。

    Args:
        page: 从 1 开始；<=0 表示不分页（全量，兼容旧调用方）。
        page_size: 每页条数；<=0 表示不分页。

    Returns:
        {terms, total, page, page_size}。
    """
    terms = list_terms(keyword, status, include_deprecated, include_inactive=include_inactive)
    total = len(terms)
    if page > 0 and page_size > 0:
        start = (int(page) - 1) * int(page_size)
        terms = terms[start : start + int(page_size)]
    return {"terms": terms, "total": total, "page": int(page), "page_size": int(page_size)}


def resolve_term_for_binding(term_id: str) -> tuple[dict[str, Any] | None, str]:
    """指标术语绑定前置校验的术语解析：返回 (术语行, 失败原因)。

    失败原因：``""`` 成功 / ``"missing"`` 不存在 / ``"inactive"`` 源未激活 /
    ``"deprecated"`` 已废弃。
    错误文案与异常类型由调用方（指标绑定层）定义——glossary 只裁决
    「术语是否可绑定」，不越界到指标域的异常体系。
    """
    term = get_term(str(term_id or "").strip())
    if term is None:
        return None, "missing"
    if term.get("status") == "inactive":
        return None, "inactive"
    if str(term.get("status") or "active") != "active":
        return None, "deprecated"
    return term, ""


def get_term(term_id: str) -> dict | None:
    from ..release import context as release_context

    pin = release_context.current()
    if pin is not None:
        from . import release_view

        return release_view.term(pin[0], pin[1], term_id)
    _ensure_table()
    conn = _connect()
    try:
        row = _fetch_one_dict(conn, "SELECT * FROM dw_ontology_terms WHERE term_id=?", (term_id,))
        if row and row["status"] == "active" and term_id in _inactive_knowledge_terms(conn, [term_id]):
            row["status"] = "inactive"
        return _current_term(conn, row) if row else None
    finally:
        conn.close()


def _alias_owner_map(exclude_term_id: str | None = None) -> dict[str, str]:
    """全表别名空间：归一化别名 → 拥有它的 term_id（冲突校验用，术语量小走内存）。"""
    conn = _connect()
    try:
        rows = _fetch_dicts(conn, "SELECT term_id, name, synonyms FROM dw_ontology_terms")
        inactive = _inactive_knowledge_terms(conn, [row["term_id"] for row in rows])
        rows = [row for row in rows if row["term_id"] not in inactive]
    finally:
        conn.close()
    owner: dict[str, str] = {}
    for row in rows:
        if exclude_term_id and row["term_id"] == exclude_term_id:
            continue
        owner[normalize_alias(row["name"])] = row["term_id"]
        for synonym in parse_synonyms(row.get("synonyms")):
            owner[normalize_alias(synonym)] = row["term_id"]
    return owner


# ==========================================================================
# 写入（校验 → 落库；投影同步由 service 层在落库后调用）
# ==========================================================================


def _validate_term(name: str, definition: str, synonyms: list[str], exclude_term_id: str | None = None) -> None:
    """写入口校验（方案 P0 §4.3）：非空、长度、术语内去重、跨术语别名冲突。"""
    if not name or not name.strip():
        raise ValueError("术语名（name）不能为空")
    if len(name) > 200:
        raise ValueError("术语名长度不能超过 200")
    if not definition or not definition.strip():
        raise ValueError("定义（definition）不能为空")
    if len(definition) > 4000:
        raise ValueError("定义长度不能超过 4000")
    normalized_name = normalize_alias(name)
    if not normalized_name:
        raise ValueError("术语名不能只由空白/控制字符组成")
    seen: set[str] = set()
    for synonym in synonyms:
        normalized = normalize_alias(synonym)
        if not normalized:
            raise ValueError(f"别名不能只由空白组成: {synonym!r}")
        if normalized == normalized_name:
            raise ValueError(f"别名 {synonym!r} 与术语名自身重复")
        if normalized in seen:
            raise ValueError(f"别名 {synonym!r} 在同一术语内重复")
        seen.add(normalized)
    conflicts = _check_alias_conflicts([name, *synonyms], exclude_term_id)
    if conflicts:
        raise ValueError("别名冲突: " + "; ".join(conflicts))


def _check_alias_conflicts(aliases: list[str], exclude_term_id: str | None) -> list[str]:
    """跨术语冲突：返回 "X 已是术语「Y」的别名" 列表（空 = 无冲突）。"""
    owner = _alias_owner_map(exclude_term_id=exclude_term_id)
    conn = _connect()
    try:
        names = {
            row["term_id"]: row["name"] for row in _fetch_dicts(conn, "SELECT term_id, name FROM dw_ontology_terms")
        }
    finally:
        conn.close()
    conflicts: list[str] = []
    for alias in aliases:
        holder = owner.get(normalize_alias(alias))
        if holder and holder != exclude_term_id:
            conflicts.append(f"「{alias}」已是术语「{names.get(holder, holder)}」的别名")
    return conflicts


def create_term(data: dict, *, conn=None) -> dict:
    """新建术语。传入 conn 时不提交/关闭，供实体结构同事务保存；校验失败抛 ValueError。"""
    _ensure_table()  # 存量库首次操作也可能是 create：必须先补 scope_json 列
    name = str(data.get("name", "")).strip()
    definition = str(data.get("definition", "")).strip()
    synonyms = parse_synonyms(data.get("synonyms"))
    scope = parse_scope(data.get("scope"))
    _validate_term(name, definition, synonyms)
    term_id = data.get("term_id") or new_term_id()
    now = _now()
    fingerprint = compute_fingerprint(name, definition, synonyms)
    own = conn is None
    with _write_lock:
        conn = conn or _connect()
        try:
            _exec(
                conn,
                """INSERT INTO dw_ontology_terms
                   (term_id,name,definition,synonyms,status,owner,source,tags,fingerprint,
                    scope_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    term_id,
                    name,
                    definition,
                    json.dumps(synonyms, ensure_ascii=False),
                    "active",
                    str(data.get("owner", "") or ""),
                    str(data.get("source", "") or "manual"),
                    str(data.get("tags", "") or ""),
                    fingerprint,
                    json.dumps(scope, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            from dataswarm.knowledge.engine.common import workspace_context

            from ..semantic import associations

            associations.record_scope(conn, workspace_context.current_workspace().workspace_id or "default",
                                      "term", term_id, scope, explicit_write=True)
            if own:
                conn.commit()
            created = _decorate(_fetch_one_dict(conn, "SELECT * FROM dw_ontology_terms WHERE term_id=?", (term_id,)))
        finally:
            if own:
                conn.close()
    return cast(dict, get_term(term_id)) if own else created


def update_term(term_id: str, data: dict, *, expected_fingerprint: str | None = None) -> dict | None:
    """更新术语并重算指纹；可选 expected_fingerprint 在 UPDATE 中原子比较，避免旧页覆盖。"""
    existing = get_term(term_id)
    if not existing:
        return None
    if expected_fingerprint is not None and existing.get("fingerprint") != expected_fingerprint:
        raise ValueError("定义已变化，请刷新后重新编辑")
    name = str(data.get("name", existing["name"])).strip()
    definition = str(data.get("definition", existing["definition"])).strip()
    synonyms = parse_synonyms(data.get("synonyms")) if "synonyms" in data else existing["synonyms_list"]
    _validate_term(name, definition, synonyms, exclude_term_id=term_id)
    fingerprint = compute_fingerprint(name, definition, synonyms)
    now = _now()
    with _write_lock:
        conn = _connect()
        try:
            updated = _exec(
                conn,
                """UPDATE dw_ontology_terms
                   SET name=?, definition=?, synonyms=?, owner=?, tags=?, fingerprint=?, updated_at=?
                   WHERE term_id=?"""
                + (" AND fingerprint=?" if expected_fingerprint is not None else ""),
                (
                    name,
                    definition,
                    json.dumps(synonyms, ensure_ascii=False),
                    str(data.get("owner", existing.get("owner", "")) or ""),
                    str(data.get("tags", existing.get("tags", "")) or ""),
                    fingerprint,
                    now,
                    term_id,
                )
                + ((expected_fingerprint,) if expected_fingerprint is not None else ()),
            )
            if expected_fingerprint is not None and updated.rowcount != 1:
                conn.rollback()
                raise ValueError("定义已变化，请刷新后重新编辑")
            conn.commit()
        finally:
            conn.close()
    return get_term(term_id)


def _union_scope(current: dict, incoming: dict) -> dict:
    """来源并集：source_ids/table_ids/column_ids 列表去重合并，其余键覆盖。

    ``physical_associations`` 是 active_scope 的推导结果而非用户输入，union
    合并来源列表后必须清除——否则 ``record_scope`` 的 ``_targets`` 优先采用
    旧关联，合并进来的新 source/table/column 不会被重新推导（新源丢失）。
    """
    merged = dict(current)
    for key, value in incoming.items():
        if key in _SCOPE_LIST_KEYS:
            items = list(merged.get(key) or [])
            seen = {str(item) for item in items}
            for item in value or []:
                text = str(item)
                if text not in seen:
                    seen.add(text)
                    items.append(text)
            merged[key] = items
        else:
            merged[key] = value
    merged.pop("physical_associations", None)
    return merged


def update_term_scope(term_id: str, scope: dict, *, union: bool = True, conn=None) -> dict | None:
    """只更新术语来源范围（scope_json）：定义/别名/指纹保持不动。

    Args:
        term_id: 术语 ID；不存在返回 None。
        scope: 待写入的来源范围（source_ids/table_ids/column_ids 等）。
        union: True 时与现有 scope 做来源并集（P2-U2 对齐路径），False 时整体替换。

    Returns:
        更新后的术语行（含解析后的 ``scope``）；术语不存在返回 None。
    """
    existing = get_term(term_id) if conn is None else _decorate(
        _fetch_one_dict(conn, "SELECT * FROM dw_ontology_terms WHERE term_id=?", (term_id,)) or {})
    if not existing:
        return None
    incoming = parse_scope(scope)
    current = existing.get("scope") or {}
    merged = _union_scope(current, incoming) if union else incoming
    now = _now()
    with _write_lock:
        own = conn is None
        conn = conn or _connect()
        try:
            _exec(
                conn,
                "UPDATE dw_ontology_terms SET scope_json=?, updated_at=? WHERE term_id=?",
                (json.dumps(merged, ensure_ascii=False), now, term_id),
            )
            from dataswarm.knowledge.engine.common import workspace_context

            from ..semantic import associations

            if not union:
                # 整体替换：先失效该术语既有 active 物理关联（保留原行，标 invalid），
                # 再 record 新 scope——否则旧关联残留，active_scope 会把旧源也推导出来
                workspace_id = workspace_context.current_workspace().workspace_id or "default"
                _exec(
                    conn,
                    "UPDATE dw_physical_associations SET status='invalid', invalid_reason='scope_replaced', "
                    "updated_at=? WHERE workspace_id=? AND asset_kind='term' AND asset_id=? AND status='active'",
                    (now, workspace_id, term_id),
                )

            associations.record_scope(conn, workspace_context.current_workspace().workspace_id or "default",
                                      "term", term_id, merged, explicit_write=True)
            if own:
                conn.commit()
        finally:
            if own:
                conn.close()
    return get_term(term_id) if own else _decorate(
        _fetch_one_dict(conn, "SELECT * FROM dw_ontology_terms WHERE term_id=?", (term_id,)) or {})


def update_term_synonyms(term_id: str, synonyms: list[str]) -> dict | None:
    """只更新术语别名（synonyms 列）：名称/定义/scope 保持不动，重算指纹。

    发布别名并入（设计 §4-L2「发布即收敛」）专用入口，与 ``update_term_scope``
    对偶：别名是全库唯一性约束字段，与 ``update_term`` 同门槛做写前校验
    （术语内去重、跨术语冲突），校验失败抛 ValueError；调用方可先行过滤
    （如发布路径对冲突提案跳过不并入）。

    Args:
        term_id: 术语 ID；不存在返回 None。
        synonyms: 完整别名列表（调用方合并后的最终形态，非增量）。

    Returns:
        更新后的术语行（含解析后的 ``synonyms_list``）；术语不存在返回 None。

    Raises:
        ValueError: 别名非法或与既有术语冲突（同 ``create_term`` 校验口径）。
    """
    existing = get_term(term_id)
    if not existing:
        return None
    merged = parse_synonyms(synonyms)
    name, definition = str(existing.get("name") or ""), str(existing.get("definition") or "")
    _validate_term(name, definition, merged, exclude_term_id=term_id)
    fingerprint = compute_fingerprint(name, definition, merged)
    now = _now()
    with _write_lock:
        conn = _connect()
        try:
            _exec(
                conn,
                "UPDATE dw_ontology_terms SET synonyms=?, fingerprint=?, updated_at=? WHERE term_id=?",
                (json.dumps(merged, ensure_ascii=False), fingerprint, now, term_id),
            )
            conn.commit()
        finally:
            conn.close()
    return get_term(term_id)


def delete_term(term_id: str) -> dict | None:
    """软删：status=deprecated（图投影置 tombstone、向量删除，由 service 层处理）。"""
    existing = get_term(term_id)
    if not existing:
        return None
    with _write_lock:
        conn = _connect()
        try:
            _exec(
                conn,
                "UPDATE dw_ontology_terms SET status='deprecated', updated_at=? WHERE term_id=?",
                (_now(), term_id),
            )
            conn.commit()
        finally:
            conn.close()
    return get_term(term_id)


def import_terms(items: list[dict]) -> dict:
    """批量导入（方案 P0 §4.4）：按归一化 name 幂等，单条失败不阻断整批。

    返回 {imported, updated, failed}。
    """
    imported = 0
    updated = 0
    failed: list[dict] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            failed.append({"index": index, "reason": "条目不是对象"})
            continue
        name = str(item.get("term") or item.get("name") or "").strip()
        definition = item.get("definition")
        if definition is None:
            definition = item.get("defenition")  # 兼容拼写（方案 P0 §3.1）
        if not name:
            failed.append({"index": index, "reason": "术语名（term/name）缺失"})
            continue
        if definition is None or not str(definition).strip():
            failed.append({"index": index, "name": name, "reason": "定义（definition）缺失"})
            continue
        payload = {
            "name": name,
            "definition": str(definition).strip(),
            "synonyms": parse_synonyms(item.get("synonyms")),
            "owner": item.get("owner", ""),
            "tags": item.get("tags", ""),
            "source": "import",
        }
        try:
            existing = _find_by_normalized_name(name)
            if existing:
                result = update_term(existing["term_id"], payload)
                if not result:  # pragma: no cover —— existing 刚查到不会消失
                    raise ValueError("更新失败")
                updated += 1
            else:
                create_term(payload)
                imported += 1
        except ValueError as exc:
            failed.append({"index": index, "name": name, "reason": str(exc)})
    return {"imported": imported, "updated": updated, "failed": failed}


def _find_by_normalized_name(name: str) -> dict | None:
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT term_id, name FROM dw_ontology_terms WHERE status != 'deprecated'",
        )
        inactive = _inactive_knowledge_terms(conn, [row["term_id"] for row in rows])
        rows = [row for row in rows if row["term_id"] not in inactive]
    finally:
        conn.close()
    target = normalize_alias(name)
    for row in rows:
        if normalize_alias(row["name"]) == target:
            return get_term(row["term_id"])
    return None
