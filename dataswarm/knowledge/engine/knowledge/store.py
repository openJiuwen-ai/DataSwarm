# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-scoped candidate assets, immutable review events and publication.

Metric/Term definitions remain in their existing stores. This table owns their
document proposals and links, together with Rule/Example/Entity/Mapping assets.
"""

from __future__ import annotations

import json
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _now

from . import lifecycle

KINDS = {"rule", "example", "mapping", "term", "metric"}
_SCOPE_LISTS = {
    "source_ids",
    "metric_keys",
    "term_ids",
    "entity_ids",
    "column_ids",
    "table_ids",
    "dimensions",
    "scenarios",
    "release_ids",
    "snapshot_ids",
    "dialects",
}


def _workspace() -> str:
    return workspace_context.current_workspace().workspace_id or "default"


# 进程内 ensure 缓存（对齐 glossary/db.py::_ensured_refs 惯例）：本模块读函数在评审列表的
# 最内层循环里被反复调用，而 ensure 每次都要读全部 DDL 文件并重执行幂等 CREATE INDEX——
# 同一元库确认过一次即可。元库引用变化（切工作空间 / 测试换 tmp 库）自然重新 ensure。
_ensured_refs: set[str] = set()


def forget_ensured(db_ref: str) -> None:
    """丢弃「该元库 schema 已就绪」的结论（元库物理文件被销毁时调用）。

    删除工作空间会级联删掉元库文件，而重建同 id 的空间会复用同一
    ``workspace_<id>.db`` 路径——留着旧结论会让新空库上的读写炸在 no such table。
    """
    _ensured_refs.discard(db_ref)


def _ensure() -> None:
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ref = workspace_context.current_workspace().metadata_db_ref
    if ref in _ensured_refs:
        return
    ensure_system_schema(ref)
    _ensured_refs.add(ref)


def _upgrade_source_keys(conn) -> None:
    """Resolve legacy redacted refs only when registered provenance is unambiguous.

    Never guess a physical target from a basename/database name. Unresolvable
    assets remain stored but inactive until their provenance is repaired.
    """
    rows = _fetch_dicts(
        conn,
        "SELECT asset_id,scope_json,source_json,source_ref,created_at FROM dw_business_knowledge "
        "WHERE workspace_id=? AND source_ref NOT LIKE 'physical:%' AND "
        "source_ref NOT LIKE 'unresolved:%'",
        (_workspace(),),
    )
    if not rows:
        return
    from ..datasource import store as sources

    for row in rows:
        scope, source = json.loads(row["scope_json"]), json.loads(row["source_json"])
        if source.get("origin") != "schema_auto":
            continue
        legacy_ref = row["source_ref"] or (source.get("schema") or {}).get("db_ref") or ""
        keys = set()
        for sid in scope.get("source_ids") or []:
            registered = sources.find_source(sid, workspace_id=_workspace())
            ref = (registered or {}).get("db_ref") or ""
            # A source may have been edited to another host with the same
            # database name. Its current ref then cannot prove old provenance.
            unchanged = (
                not (registered or {}).get("updated_at") or (registered or {})["updated_at"] <= row["created_at"]
            )
            if ref and unchanged and workspace_context.sanitize_ref(ref) == legacy_ref:
                keys.add(lifecycle.source_key(ref))
        key = next(iter(keys)) if len(keys) == 1 else "unresolved:" + row["asset_id"]
        source.setdefault("schema", {})["source_key"] = key
        _exec(
            conn,
            "UPDATE dw_business_knowledge SET source_ref=?,source_json=?,active=0 WHERE workspace_id=? AND asset_id=?",
            (
                key,
                json.dumps(source, ensure_ascii=False),
                _workspace(),
                row["asset_id"],
            ),
        )


@lifecycle.serialized
def _decode(row: dict | None) -> dict | None:
    if row:
        row["lineage_id"] = row.get("lineage_id") or row["asset_id"]
        if row.get("payload_version", 1) != 1:
            raise ValueError("unsupported knowledge payload version")
        for field in ("scope_json", "source_json", "payload_json", "validation_json"):
            if field in row:
                row[field.removesuffix("_json")] = json.loads(row.pop(field) or "{}")
    return row


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


def validate_scope(scope: Any) -> dict:
    if not isinstance(scope, dict):
        raise ValueError("scope must be an object")
    for key in _SCOPE_LISTS:
        if key in scope and (
            not isinstance(scope[key], list) or any(not isinstance(x, str) or not x.strip() for x in scope[key])
        ):
            raise ValueError(f"scope.{key} must be an array of nonempty strings")
    if "metric_revisions" in scope and (
        not isinstance(scope["metric_revisions"], dict)
        or any(not isinstance(v, str) for v in scope["metric_revisions"].values())
    ):
        raise ValueError("scope.metric_revisions must map metric keys to revision ids")
    from datetime import datetime

    dates = {}
    for key in ("valid_from", "valid_to"):
        if scope.get(key):
            try:
                dates[key] = datetime.fromisoformat(str(scope[key]).replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError) as exc:
                raise ValueError(f"scope.{key} must be an ISO date/time") from exc
    if len(dates) == 2 and dates["valid_from"] >= dates["valid_to"]:
        raise ValueError("valid_to must follow valid_from")
    return scope


def _event(conn, asset_id: str, action: str, actor: str, payload: dict) -> None:
    _exec(
        conn,
        "INSERT INTO dw_knowledge_events "
        "(event_id,workspace_id,asset_id,action,actor,payload_json,created_at) VALUES (?,?,?,?,?,?,?)",
        (
            f"ke_{uuid.uuid4().hex}",
            _workspace(),
            asset_id,
            action,
            actor,
            json.dumps(payload, ensure_ascii=False),
            _now(),
        ),
    )


def events(asset_id: str) -> list[dict]:
    _ensure()
    conn = _connect()
    try:
        return _fetch_dicts(
            conn,
            "SELECT * FROM dw_knowledge_events WHERE workspace_id=? AND asset_id=? ORDER BY created_at,event_id",
            (_workspace(), asset_id),
        )
    finally:
        conn.close()


def record_event(asset_id: str, action: str, actor: str, payload: dict, *, conn=None) -> None:
    """追加一条知识审计事件（写前确保 schema）。

    供非候选写入链路（如 glossary 新建消歧）复用 ``dw_knowledge_events``。
    事件属可观测性而非合规门禁：**best-effort 由调用方负责**——本函数如实
    上抛异常，调用方捕获后记日志/指标，不得阻断主流程（与
    ``publication._record_alignment_override`` 的合规上抛语义不同）。

    Args:
        asset_id: 事件归属 ID（术语 ID 或预生成的候选 ID）。
        action: 事件动作，如 ``glossary_term_create``。
        actor: 操作者标记，如 ``glossary-create``。
        payload: 事件载荷（调用方保证不含正文/凭据）。

    Raises:
        Exception: 元库不可用/写入失败时向上抛出（调用方按 best-effort 处理）。
    """
    _ensure()
    own = conn is None
    conn = conn or _connect()
    try:
        _event(conn, asset_id, action, actor, payload)
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def mark_physical_association_invalid(asset_id: str, source_id: str, reason: str, *, conn) -> bool:
    """Record source-level impact without deleting the original knowledge scope."""
    row = _fetch_one_dict(conn, "SELECT scope_json,validation_json FROM dw_business_knowledge "
                          "WHERE workspace_id=? AND asset_id=?", (_workspace(), asset_id))
    if not row:
        return False
    scope = json.loads(row["scope_json"] or "{}")
    if source_id not in scope.get("source_ids", []):
        return False
    validation = json.loads(row["validation_json"] or "{}")
    invalid = validation.setdefault("invalid_source_associations", {})
    if invalid.get(source_id) == reason:
        return False
    invalid[source_id] = reason
    _exec(conn, "UPDATE dw_business_knowledge SET validation_json=?,updated_at=? "
          "WHERE workspace_id=? AND asset_id=?",
          (json.dumps(validation, ensure_ascii=False), _now(), _workspace(), asset_id))
    _event(conn, asset_id, "physical_association_invalid", "source-impact",
           {"source_id": source_id, "reason": reason})
    return True


@lifecycle.serialized
def create_candidate(data: dict[str, Any]) -> dict:
    lifecycle.check()
    kind = str(data.get("asset_type") or "")
    if kind not in KINDS:
        raise ValueError(f"unsupported asset_type: {kind}")
    title, content = (
        str(data.get("title") or "").strip(),
        str(data.get("content") or "").strip(),
    )
    if not title or len(title) > 512 or not content:
        raise ValueError("title (1..512 characters) and content are required")
    scope = validate_scope(data.get("scope") or {})
    from .payload import validate as validate_payload

    typed_payload = validate_payload(kind, data.get("payload"))
    source = data.get("source") or {}
    if not isinstance(source, dict):
        raise ValueError("source must be an object")
    if kind == "mapping":
        from .names import mapping_source

        source = mapping_source(content, typed_payload, source)
    _ensure()
    # 可选 asset_id：可复现重建（fixture/迁移）需要稳定 ID，随机 UUID 会让
    # 外部引用（评测断言、跨系统链接）每次重建必漂移；未传时行为不变。
    # 幂等：同 ID 资产已存在时直接返回，不重复创建（fixture 语义）。
    now = _now()
    explicit_id = str(data.get("asset_id") or "").strip()
    if explicit_id:
        existing = get_asset(explicit_id)
        if existing is not None:
            return existing
    asset_id = explicit_id or f"bk_{uuid.uuid4().hex[:20]}"
    # 新派生资产使用 source_key；旧脱敏 ref 在下一次换绑时按出处升级。
    # manual / 文档抽取
    # 知识无此字段 → source_ref=''，不参与换源伪删除/激活（与数据源无关）
    source_ref = str((source.get("schema") or {}).get("source_key") or (source.get("schema") or {}).get("db_ref") or "")
    conn = _connect()
    try:
        _exec(
            conn,
            "INSERT INTO dw_business_knowledge "
            "(asset_id,workspace_id,asset_type,title,content,scope_json,source_json,status,revision,owner,"
            "created_at,updated_at,published_at,active,source_ref,payload_json,validation_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)",
            (
                asset_id,
                _workspace(),
                kind,
                title,
                content,
                json.dumps(scope, ensure_ascii=False),
                json.dumps(source, ensure_ascii=False),
                "candidate",
                1,
                str(data.get("owner") or ""),
                now,
                now,
                "",
                source_ref,
                json.dumps(typed_payload, ensure_ascii=False),
                "{}",
            ),
        )
        _exec(conn, "UPDATE dw_business_knowledge SET lineage_id=asset_id WHERE asset_id=? AND workspace_id=?",
              (asset_id, _workspace()))
        _exec(conn, "UPDATE dw_business_knowledge SET payload_json=? WHERE asset_id=? AND workspace_id=?",
              (json.dumps(typed_payload, ensure_ascii=False), asset_id, _workspace()))
        _event(conn, asset_id, "create", str(data.get("owner") or ""), data)
        from ..semantic import associations

        associations.record_scope(conn, _workspace(), "knowledge", asset_id, scope, explicit_write=True)
        conn.commit()
    finally:
        conn.close()
    return get_asset(asset_id) or {}


@lifecycle.serialized
def clone_candidate(asset_id: str, *, actor: str = "") -> dict:
    """Create a fresh reviewed version without editing the outdated audit row."""
    old = get_asset(asset_id)
    if (
        not old
        or old["asset_type"] not in {"mapping", "rule", "example"}
        or old["status"] not in {"outdated", "published"}
    ):
        raise ValueError("only published or outdated knowledge can be cloned for revision")
    import copy

    data = {key: copy.deepcopy(old[key]) for key in ("asset_type", "title", "content", "scope", "source", "payload")}
    # Evidence remains; review/alignment outcomes must be made again.
    for key in ("conflict_verdicts", "alignment_decision", "alignment_suggestion"):
        data["source"].pop(key, None)
    data["owner"] = actor or old.get("owner", "")
    data["asset_id"] = f"bk_{uuid.uuid4().hex[:20]}"
    lineage = old.get("lineage_id") or old["asset_id"]
    conn = _connect()
    try:
        from dataswarm.knowledge.engine.common.meta_db import _is_sqlite_conn

        sqlite = _is_sqlite_conn(conn)
        _exec(conn, "BEGIN IMMEDIATE" if sqlite else "START TRANSACTION")
        _fetch_one_dict(conn, "SELECT asset_id FROM dw_business_knowledge WHERE asset_id=? AND workspace_id=?"
                        + ("" if sqlite else " FOR UPDATE"), (lineage, _workspace()))
        latest = _fetch_one_dict(conn, "SELECT MAX(version_no) AS n FROM dw_business_knowledge "
                                "WHERE workspace_id=? AND lineage_id=?", (_workspace(), lineage))
        now = _now()
        _exec(conn, "INSERT INTO dw_business_knowledge "
              "(asset_id,workspace_id,asset_type,title,content,scope_json,source_json,status,revision,owner,"
              "created_at,updated_at,published_at,active,source_ref,payload_json,validation_json,"
              "lineage_id,version_no,supersedes_asset_id) VALUES (?,?,?,?,?,?,?,'candidate',1,?,?,?,'',1,?,?,'{}',?,?,?)",
              (data["asset_id"], _workspace(), data["asset_type"], data["title"], data["content"],
               json.dumps(data["scope"], ensure_ascii=False), json.dumps(data["source"], ensure_ascii=False),
               data["owner"], now, now, "", json.dumps(data["payload"], ensure_ascii=False),
               lineage, int((latest or {}).get("n") or 1) + 1, asset_id))
        # Old associations are references for editing, never rebound automatically.
        _event(conn, data["asset_id"], "clone_candidate", actor, {"supersedes_asset_id": asset_id})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_asset(data["asset_id"]) or {}


def incoming_references(asset_id: str) -> list[dict]:
    """List knowledge references for manual confirmation, including inactive audit rows."""
    _ensure()
    conn = _connect()
    try:
        rows = _fetch_dicts(conn, "SELECT asset_id,title,status,scope_json FROM dw_business_knowledge "
                            "WHERE workspace_id=? AND asset_id<>?", (_workspace(), asset_id))
        return [{"asset_id": row["asset_id"], "title": row["title"], "status": row["status"]}
                for row in rows if asset_id in json.loads(row["scope_json"] or "{}").get("entity_ids", [])]
    finally:
        conn.close()


def release_assets(workspace_id: str, release_id: str) -> list[dict]:
    """Decode one Release's knowledge rows without mutating the cached snapshot."""
    from ..release import reader

    assets: list[dict] = []
    for raw in reader.rows(workspace_id, release_id, "knowledge_assets"):
        decoded = _decode(dict(raw))
        if decoded is not None:
            assets.append(decoded)
    return assets


def list_assets(*, status: str | None = None, asset_type: str | None = None) -> list[dict]:
    """列出活跃知识资产；Release/live 只切换行来源，过滤与物理范围裁决共用。"""
    from ..release import reader
    from ..semantic import associations

    def live_rows() -> list[dict]:
        _ensure()
        where, args = ["workspace_id=?", "active=1"], [_workspace()]
        for col, val in (("status", status), ("asset_type", asset_type)):
            if val:
                where.append(f"{col}=?")
                args.append(val)
        conn = _connect()
        try:
            return _fetch_dicts(
                conn,
                "SELECT * FROM dw_business_knowledge WHERE " + " AND ".join(where)
                + " ORDER BY updated_at DESC,asset_id", tuple(args),
            )
        finally:
            conn.close()

    assets = [decoded for row in reader.current_rows("knowledge_assets", live_rows)
              if (decoded := _decode(dict(row))) is not None]
    checked = []
    workspace_id = _workspace()
    for asset in assets:
        if status and asset.get("status") != status:
            continue
        if asset_type and asset.get("asset_type") != asset_type:
            continue
        if not asset.get("active"):
            continue
        if asset.get("status") == "published":
            had_sources = bool(asset.get("scope", {}).get("source_ids")
                               or asset.get("scope", {}).get("physical_associations"))
            asset["scope"] = associations.active_scope(None, workspace_id, "knowledge",
                                                        asset["asset_id"], asset["scope"])
            if (had_sources and not asset["scope"].get("source_ids")
                    and not (asset.get("asset_type") == "rule"
                             and asset["scope"].get("workspace_wide") is True)):
                asset["active"] = 0
        if asset.get("active"):
            checked.append(asset)
    checked.sort(key=lambda asset: str(asset.get("asset_id") or ""))
    checked.sort(key=lambda asset: str(asset.get("updated_at") or ""), reverse=True)
    return checked


def list_assets_page(
    *,
    status: str | None = None,
    asset_type: str | None = None,
    page: int = 0,
    page_size: int = 0,
) -> dict:
    """分页 + 聚合计数的候选列表（筛选下推 SQL）。

    Args:
        status / asset_type: SQL WHERE 筛选（None = 不过滤）。
        page: 从 1 开始；<=0 表示不分页（全量，兼容旧调用方）。
        page_size: 每页条数；<=0 表示不分页。

    Returns:
        {assets, total, page, page_size, status_counts, type_counts}——
        status_counts 为全库各状态计数（含 retired，「已退役」chip 需要）；
        type_counts 只统计活跃条目（candidate/approved/published），供类型
        chips 与 KPI，避免退役条目把「全部/术语/指标」的数字越堆越大。
        ``status="active"`` 是特殊筛选值：排除 retired 的活跃视图。
    """
    _ensure()
    where = ["workspace_id=?", "(active=1 OR status='outdated')"]
    args: list[Any] = [_workspace()]
    if status == "active":
        where.append("status <> 'retired'")
    elif status == "candidate":
        # approved 是兼容中间态（新流程不再产生），前端呈现归入「待审核」
        where.append("status IN ('candidate','approved')")
    elif status:
        where.append("status=?")
        args.append(status)
    if asset_type:
        where.append("asset_type=?")
        args.append(asset_type)
    clause = " WHERE " + " AND ".join(where)
    limit_clause = ""
    if page > 0 and page_size > 0:
        limit_clause = " LIMIT ? OFFSET ?"
        args = [*args, int(page_size), (int(page) - 1) * int(page_size)]
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT * FROM dw_business_knowledge" + clause + " ORDER BY updated_at DESC,asset_id" + limit_clause,
            tuple(args),
        )
        total_row = _fetch_one_dict(
            conn,
            "SELECT COUNT(*) AS n FROM dw_business_knowledge" + clause,
            tuple(args[: len(args) - 2] if limit_clause else args),
        )
        total = int((total_row or {"n": 0})["n"])
        status_counts = {
            row["status"]: int(row["n"])
            for row in _fetch_dicts(
                conn,
                "SELECT status, COUNT(*) AS n FROM dw_business_knowledge "
                "WHERE workspace_id=? AND (active=1 OR status='outdated') GROUP BY status",
                (_workspace(),),
            )
        }
        type_counts = {
            row["asset_type"]: int(row["n"])
            for row in _fetch_dicts(
                conn,
                "SELECT asset_type, COUNT(*) AS n FROM dw_business_knowledge "
                "WHERE workspace_id=? AND (active=1 OR status='outdated') AND status <> 'retired' GROUP BY asset_type",
                (_workspace(),),
            )
        }
        return {
            "assets": [_decode(row) for row in rows],
            "total": total,
            "page": int(page),
            "page_size": int(page_size),
            "status_counts": status_counts,
            "type_counts": type_counts,
        }
    finally:
        conn.close()


def retired_sources() -> list[dict]:
    """按来源文档聚合已退役条目，供「按文档清理」下拉。

    Returns:
        [{document_version_id, name, count}]，按条数降序；无来源（人工退役）
        的条目不出现在这里（用按时间或全部清理）。
    """
    _ensure()
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT source_json FROM dw_business_knowledge WHERE workspace_id=? AND status='retired'",
            (_workspace(),),
        )
    finally:
        conn.close()
    grouped: dict[str, dict] = {}
    for row in rows:
        try:
            source = json.loads(row["source_json"] or "{}")
        except (TypeError, ValueError):
            continue
        version_id = str(source.get("document_version_id") or "")
        if not version_id:
            continue
        item = grouped.setdefault(
            version_id,
            {
                "document_version_id": version_id,
                "name": str(source.get("name") or "未知文档"),
                "count": 0,
            },
        )
        item["count"] += 1
    return sorted(grouped.values(), key=lambda item: (-item["count"], item["name"]))


def purge_retired(
    *,
    older_than_days: int | None = None,
    document_version_id: str = "",
    purge_all: bool = False,
) -> dict:
    """物理删除已退役资产行（``dw_knowledge_events`` 审计事件保留）。

    Args:
        older_than_days: 只清理 ``updated_at`` 早于 N 天的退役条目。
        document_version_id: 只清理来源文档版本匹配的退役条目。
        purge_all: 清理当前工作空间全部退役条目。

    Returns:
        {deleted: 删除条数, asset_ids: 被删除的 id（最多 200 个）}。

    Raises:
        ValueError: 三个条件都未指定（防误清空整个工作空间）。
    """
    if older_than_days is None and not document_version_id and not purge_all:
        raise ValueError("purge requires older_than_days, document_version_id, or all=true")
    _ensure()
    where, args = ["workspace_id=?", "status='retired'"], [_workspace()]
    if older_than_days is not None:
        from datetime import datetime, timedelta

        cutoff = (datetime.now().astimezone() - timedelta(days=max(0, int(older_than_days)))).isoformat(
            timespec="seconds"
        )
        where.append("updated_at < ?")
        args.append(cutoff)
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT asset_id,source_json FROM dw_business_knowledge WHERE " + " AND ".join(where),
            tuple(args),
        )
        if document_version_id:
            rows = [
                row
                for row in rows
                if json.loads(row["source_json"] or "{}").get("document_version_id") == document_version_id
            ]
        asset_ids = [str(row["asset_id"]) for row in rows]
        for start in range(0, len(asset_ids), 200):
            chunk = asset_ids[start : start + 200]
            placeholders = ",".join("?" * len(chunk))
            _exec(
                conn,
                "DELETE FROM dw_business_knowledge WHERE workspace_id=? AND status='retired' "
                f"AND asset_id IN ({placeholders})",
                (_workspace(), *chunk),
            )
        conn.commit()
    finally:
        conn.close()
    return {"deleted": len(asset_ids), "asset_ids": asset_ids[:200]}


def sync_activation(source_ref: str) -> dict:
    """[deprecated] 换源切换知识激活——生产链路已退役，仅测试兼容保留。

    多源下按源独立激活，此「切换」语义仅存于历史测试；新代码不应调用。
    """
    ref = lifecycle.source_key(str(source_ref or "").strip())
    lifecycle.select(_workspace(), ref)
    _ensure()
    conn = _connect()
    try:
        _upgrade_source_keys(conn)
        cur = _exec(
            conn,
            "UPDATE dw_business_knowledge SET active=0,updated_at=? "
            "WHERE workspace_id=? AND active=1 AND source_ref!='' AND source_ref!=?",
            (_now(), _workspace(), ref),
        )
        deactivated = int(getattr(cur, "rowcount", 0) or 0)
        cur = _exec(
            conn,
            "UPDATE dw_business_knowledge SET active=1,updated_at=? WHERE workspace_id=? AND active=0 AND source_ref=?",
            (_now(), _workspace(), ref),
        )
        reactivated = int(getattr(cur, "rowcount", 0) or 0)
        conn.commit()
    finally:
        conn.close()
    if deactivated or reactivated:
        from ..glossary.sync import invalidate_activation

        invalidate_activation(_workspace())
    return {"deactivated": deactivated, "reactivated": reactivated}


def deactivate_source(source_ref: str) -> dict:
    """[deprecated] 删源后伪删除其派生知识。生产链路已退役，仅测试兼容保留。"""
    ref = lifecycle.source_key(str(source_ref or "").strip())
    if not ref:
        return {"deactivated": 0}
    lifecycle.select(_workspace(), "")
    _ensure()
    conn = _connect()
    try:
        _upgrade_source_keys(conn)
        cur = _exec(
            conn,
            "UPDATE dw_business_knowledge SET active=0,updated_at=? WHERE workspace_id=? AND active=1 AND source_ref=?",
            (_now(), _workspace(), ref),
        )
        conn.commit()
        deactivated = int(getattr(cur, "rowcount", 0) or 0)
    finally:
        conn.close()
    if deactivated:
        from ..glossary.sync import invalidate_activation

        invalidate_activation(_workspace())
    return {"deactivated": deactivated}


def get_asset(asset_id: str, *, active_only: bool = False) -> dict | None:
    """Read within the workspace; public readers require an active asset."""
    from ..release import reader

    workspace_id = _workspace()

    def live_rows() -> list[dict]:
        _ensure()
        conn = _connect()
        try:
            return _fetch_dicts(conn, "SELECT * FROM dw_business_knowledge WHERE asset_id=? AND workspace_id=?"
                                + (" AND active=1" if active_only else ""), (asset_id, workspace_id))
        finally:
            conn.close()

    row = next((r for r in reader.current_rows("knowledge_assets", live_rows)
                if r["workspace_id"] == workspace_id and r["asset_id"] == asset_id
                and (not active_only or r.get("active"))), None)
    return _decode(dict(row)) if row else None


@dataclass(frozen=True)
class ConflictIndex:
    """一次列表请求内复用的同名比对素材（``conflicts`` 的加速索引）。

    ``conflicts`` 每调一次就把活跃资产全集、活跃术语全集、指标全集各扫一遍；评审列表
    一页十行要调两遍（逐行标记 + 待决策角标在全集上再一遍），同一批数据被重扫几十遍，
    成本是「候选数 × 术语数」的笛卡尔比对。本索引把装载收敛为一次，逐行只查名字索引。

    Attributes:
        assets: 装载时的活跃资产全集（``list_assets()`` 原序，含 published）。
        peer_slots: ``(asset_type, 归一标题)`` → ``assets`` 下标列表（保持原序）。
        terms: 活跃术语列表；None = 装载时池内无 term 资产故未装载，该分支回退现查。
        term_slots: 归一名称/别名 → ``terms`` 下标列表（同键内一术语只出现一次）。
        metric_defs: 本工作空间指标定义；None = 池内无 metric 资产故未装载。
        metric_slots: 归一名称/metric_key → ``metric_defs`` 下标列表。
    """

    assets: list[dict]
    peer_slots: dict[tuple[str, str], list[int]]
    terms: list[dict] | None
    term_slots: dict[str, list[int]]
    metric_defs: list[Any] | None
    metric_slots: dict[str, list[int]]


def build_conflict_index(assets: list[dict] | None = None) -> ConflictIndex:
    """装载同名比对素材并按归一名字建索引（一次请求内复用，勿逐行重建）。

    Args:
        assets: 预载的活跃资产；None 时自行 ``list_assets()``。

    Returns:
        可传给 ``conflicts`` 的索引。术语 / 指标目录只在池内存在该类型资产时装载——
        与 ``conflicts`` 的触发条件一致，不给无相关类型的空间凭空加一次术语库查询。
    """
    rows = list_assets() if assets is None else assets
    peer_slots: dict[tuple[str, str], list[int]] = {}
    for pos, row in enumerate(rows):
        if row.get("status") == "retired":
            continue
        peer_slots.setdefault((str(row.get("asset_type") or ""), normalize(row.get("title") or "")), []).append(pos)

    terms: list[dict] | None = None
    term_slots: dict[str, list[int]] = {}
    if any(str(row.get("asset_type") or "") == "term" for row in rows):
        from ..glossary import db as glossary_db

        terms = glossary_db.list_terms(status="active")
        for pos, term in enumerate(terms):
            for key in {normalize(term.get("name") or ""), *(normalize(s) for s in term.get("synonyms_list") or [])}:
                term_slots.setdefault(key, []).append(pos)

    metric_defs: list[Any] | None = None
    metric_slots: dict[str, list[int]] = {}
    if any(str(row.get("asset_type") or "") == "metric" for row in rows):
        from ..metrics import store as metrics

        metric_defs = metrics.list_defs(_workspace())
        for pos, metric in enumerate(metric_defs):
            for key in {normalize(metric.name), normalize(metric.metric_key)}:
                metric_slots.setdefault(key, []).append(pos)

    return ConflictIndex(
        assets=rows,
        peer_slots=peer_slots,
        terms=terms,
        term_slots=term_slots,
        metric_defs=metric_defs,
        metric_slots=metric_slots,
    )


def conflicts(asset: dict, index: ConflictIndex | None = None) -> list[dict]:
    """Deterministic name/definition checks; unresolved proposals never publish.

    Args:
        asset: 待判定的知识资产。
        index: 一次请求内复用的比对素材（``build_conflict_index``）；None 时按需现查
            （写路径与单条判定沿用现状）。两条路径产出的条目集合与顺序一致。

    Returns:
        同名冲突条目列表（``document_definition_conflict`` /
        ``existing_term_conflict`` / ``existing_metric_requires_alignment``）。
    """
    out = []
    if index is None:
        peers = list_assets()
    else:
        key = (str(asset.get("asset_type") or ""), normalize(asset.get("title") or ""))
        peers = [index.assets[pos] for pos in index.peer_slots.get(key, [])]
    for other in peers:
        if (other["asset_id"] == asset["asset_id"] or other["status"] == "retired"
                or other.get("lineage_id", other["asset_id"]) == asset.get("lineage_id", asset["asset_id"])):
            continue
        if other["asset_type"] != asset["asset_type"] or normalize(other["title"]) != normalize(asset["title"]):
            continue
        left, right = asset.get("scope") or {}, other.get("scope") or {}
        if any(left.get(k) and right.get(k) and not set(left[k]) & set(right[k]) for k in ("source_ids", "scenarios")):
            continue
        if normalize(other["content"]) != normalize(asset["content"]) or (
                asset.get("payload") and other.get("payload") and asset["payload"] != other["payload"]):
            out.append(
                {
                    "asset_id": other["asset_id"],
                    "kind": "document_definition_conflict",
                    "title": other["title"],
                    "content": other["content"],
                    "status": other["status"],
                    "evidence": (other.get("source") or {}).get("evidence_quote", ""),
                    "name": (other.get("source") or {}).get("name", ""),
                }
            )
    if asset["asset_type"] == "term":
        from ..glossary import db

        title_key = normalize(asset["title"])
        if index is not None and index.terms is not None:
            term_rows = [index.terms[pos] for pos in index.term_slots.get(title_key, [])]
        else:
            term_rows = db.list_terms(status="active")
        for term in term_rows:
            if title_key in {
                normalize(term["name"]),
                *map(normalize, term.get("synonyms_list") or []),
            }:
                if normalize(asset["content"]) != normalize(term["definition"]):
                    out.append(
                        {
                            "asset_id": term["term_id"],
                            "kind": "existing_term_conflict",
                            "title": term["name"],
                            "content": term["definition"],
                        }
                    )
    if asset["asset_type"] == "metric":
        from ..metrics import store as metrics

        title_key = normalize(asset["title"])
        if index is not None and index.metric_defs is not None:
            metric_rows = [index.metric_defs[pos] for pos in index.metric_slots.get(title_key, [])]
        else:
            metric_rows = metrics.list_defs(_workspace())
        for metric in metric_rows:
            if title_key in {
                normalize(metric.name),
                normalize(metric.metric_key),
            }:
                out.append(
                    {
                        "asset_id": metric.metric_id,
                        "kind": "existing_metric_requires_alignment",
                        "title": metric.name,
                        "revision_id": metric.current_revision_id,
                    }
                )
    return out


# 待澄清发布门禁的判定动作档（与 api._GROUP_ACTIONS 同口径）
_CLARIFY_VERDICT_ACTIONS = {"alert", "block"}
# 双向调和只认 allow 产自的 relation（conflict_judge.relation_action：allow 只
# 产自 independent/exact_match；close_match/broad/narrow 恒 alert、conflict 恒
# block——这些 relation 无 allow 侧，永不调和，conflict(block) 尤其永不降级）
_RECONCILABLE_RELATIONS = frozenset({"independent", "exact_match"})


def _verdict_reconciled(entry: dict, other: dict, asset_id: str) -> bool:
    """正向 alert/block 判定是否已被对方的反向 allow 判定调和（读时双向补偿）。

    判定按候选逐条跑、同一对词条双向各判一次且互不知晓：两侧 prose 结论一致
    （如并列口径变体两侧都判 independent、不应合并）时，单侧置信低于阈值会把
    本不该澄清的一条卡在待澄清。调和规则：对方 ``conflict_verdicts`` 中存在
    指向本候选（other_id 为 ``asset_id``，兼容 ``term_knowledge_<asset_id>``
    投影两形态）的反向 verdict，且 relation 与正向一致、action=allow、置信
    **严格大于**正向 → 该条判定视为已调和；反向 relation 不一致 / 无反向 /
    非 allow / 置信不占优 → 维持保守阻塞。

    边界：只影响 independent/exact_match 的 allow 侧（close_match/conflict 无
    allow，恒阻塞）；反向 verdict 只查 ``conflict_verdicts``——
    alignment_suggestion 只收 alert/block，allow 侧不会落那里。
    """
    relation = str(entry.get("relation") or "")
    if not asset_id or relation not in _RECONCILABLE_RELATIONS:
        return False
    try:
        confidence = float(str(entry.get("confidence")))
    except (TypeError, ValueError):
        return False
    source = other.get("source")
    source = source if isinstance(source, dict) else {}
    reverse_verdicts = source.get("conflict_verdicts")
    if not isinstance(reverse_verdicts, list):
        return False
    for reverse in reverse_verdicts:
        if not isinstance(reverse, dict):
            continue
        if str(reverse.get("other_id") or "") not in {asset_id, f"term_knowledge_{asset_id}"}:
            continue
        if str(reverse.get("relation") or "") != relation:
            continue
        if str(reverse.get("action") or "") != "allow":
            continue
        try:
            reverse_confidence = float(str(reverse.get("confidence")))
        except (TypeError, ValueError):
            continue
        if reverse_confidence > confidence:
            return True
    return False


def _verdict_blocks(entry: dict, asset_id: str) -> bool:
    """单条 alert/block 判定是否仍阻塞待澄清（对方活跃且未被双向调和）。

    待澄清判定口径的单条收敛点：``review_projection.is_resolution_pending``（待澄清分区 /
    pending_count / 行标记）与 ``_unresolved_clarification``（发布守卫）共用，
    两处结论恒一致——否则会出现「卡片离开待澄清页签但发布仍被拦」的分裂。
    对方解析链与 ``review_projection.resolve_other`` 同款（知识资产 active 且未退役，或
    glossary 术语 ``status=active``，含 ``term_knowledge_<asset_id>`` 投影
    形态）；对方为知识资产时复用同一次 ``get_asset`` 查询做
    ``_verdict_reconciled`` 调和，不新增查询；对方是 glossary 术语（无判定
    缓存、无反向可查）时活跃即阻塞。
    """
    if str(entry.get("action") or "") not in _CLARIFY_VERDICT_ACTIONS:
        return False
    other_id = str(entry.get("other_id") or "")
    if not other_id:
        return False
    other = get_asset(other_id)
    if other is not None:
        active = bool(other.get("active", 1)) and str(other.get("status") or "") != "retired"
        return active and not _verdict_reconciled(entry, other, asset_id)
    try:
        from ..glossary import db as glossary_db

        term = glossary_db.get_term(other_id)
    except Exception:  # noqa: BLE001 — 术语库不可用时按不存在处理，不阻断
        return False
    if not term:
        return False
    return str(term.get("status") or "active") == "active"


def _unresolved_clarification(asset: dict) -> bool:
    """候选是否存在未完成澄清的判定（publish 门禁：待澄清条目不允许发布）。

    口径与 ``review_projection.is_resolution_pending`` 的 b 分支一致（单条判定收敛于
    ``_verdict_blocks``）：``conflict_verdicts`` / ``alignment_suggestion`` 中
    存在未调和的 alert/block 且对方条目仍活跃的判定，且候选未携带决策完成
    标记（``source.clarify_done``）。标记代表澄清流程已完成，alert 判定降级
    为参考信息，不再拦截发布；无判定的候选不受影响（直接发布）。同名门禁
    （``conflicts``）的既有拦截与本守卫并存。
    """
    source = asset.get("source")
    source = source if isinstance(source, dict) else {}
    if bool(source.get("clarify_done")):
        return False
    asset_id = str(asset.get("asset_id") or "")
    for key in ("conflict_verdicts", "alignment_suggestion"):
        entries = source.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and _verdict_blocks(entry, asset_id):
                return True
    return False


@lifecycle.serialized
def _update_candidate_locked(
    asset_id: str, data: dict, *, expected_revision: int | None = None
) -> tuple[dict | None, bool, bool]:
    """``update_candidate`` 的库写层（进程锁内）：校验 + UPDATE + 事件 + commit。

    Returns:
        ``(更新后的资产 dict, content_changed, had_verdict_cache)``；资产缺失或
        CAS 失配时资产为 None，两个条件标记按本次入参照常返回（供锁外重判判定）。
    """
    lifecycle.check()
    asset = get_asset(asset_id)
    if asset is None:
        return None, False, False
    if not asset.get("active", 1):
        raise ValueError("inactive source knowledge cannot be edited; bind its source first")
    if expected_revision is not None and (
        asset["revision"] != expected_revision or asset["status"] != "candidate" or not asset.get("active", 1)
    ):
        return None, False, False
    if asset["status"] not in {"candidate", "approved"}:
        raise ValueError("published assets are immutable; create a new candidate version")
    scope = validate_scope(data.get("scope", asset["scope"]))
    from .payload import validate as validate_payload

    typed_payload = validate_payload(asset["asset_type"], data.get("payload", asset.get("payload")))
    if "scope" in data and asset["asset_type"] == "mapping" and typed_payload:
        from .publication import align_mapping_payload

        typed_payload = align_mapping_payload({**asset, "scope": scope, "payload": typed_payload})
    # source 合并而非整体替换：评审场景只需补 alignment_decision/synonyms 等
    # 评审字段；蒸馏写入的证据链（document_version_id/evidence_*）不在请求体里，
    # 整体替换会把它们静默抹掉，直到 publish 才被门禁拦下且错误不指向根因。
    incoming_source = data.get("source")
    if incoming_source is None:
        source = asset["source"]
    elif isinstance(incoming_source, dict):
        source = {**asset["source"], **incoming_source}
    else:
        raise ValueError("source must be an object")
    title, content = (
        str(data.get("title", asset["title"])).strip(),
        str(data.get("content", asset["content"])).strip(),
    )
    if not title or len(title) > 512 or not content or not isinstance(source, dict):
        raise ValueError("invalid candidate content or source")
    # 判定缓存与内容绑定（R3 复用的前提是「判定对象没变」）：标题/定义/scope
    # 实际变更即失效——旧判定/建议随新内容一起展示会误导评审。仅补评审字段
    # （alignment_decision 等）的更新不触发。失效的缓存由公开层在锁外以更新后
    # 的资产重判刷新（设计 §4-L1「缓存与编辑失效」：保存后重新判定，评审界面
    # 的判定原因同步刷新）；无既有缓存的候选无需重判——发布路径
    # ``_cached_verdicts`` 缓存缺失时会重新 evaluate。
    content_changed = (
        title != str(asset.get("title") or "").strip()
        or content != str(asset.get("content") or "").strip()
        or scope != asset.get("scope")
    )
    had_verdict_cache = "conflict_verdicts" in source or "alignment_suggestion" in source
    if content_changed:
        source.pop("conflict_verdicts", None)
        source.pop("alignment_suggestion", None)
    if asset["asset_type"] == "mapping":
        from .names import mapping_source

        source = mapping_source(content, typed_payload, source)
    _ensure()
    conn = _connect()
    try:
        cursor = _exec(
            conn,
            "UPDATE dw_business_knowledge SET title=?,content=?,scope_json=?,source_json=?,"
            "status='candidate',revision=revision+1,updated_at=? "
            "WHERE asset_id=? AND workspace_id=? AND revision=?"
            + (" AND status='candidate' AND active=1" if expected_revision is not None else ""),
            (
                title,
                content,
                json.dumps(scope, ensure_ascii=False),
                json.dumps(source, ensure_ascii=False),
                _now(),
                asset_id,
                _workspace(),
                asset["revision"],
            ),
        )
        if cursor.rowcount != 1:
            # 与 transition() 同纪律：并发编辑时后写者匹配 0 行，静默返回他人
            # 版本等于丢稿——回滚 + 抛错让调用方重读
            conn.rollback()
            if expected_revision is not None:
                return None, content_changed, had_verdict_cache
            raise ValueError("candidate changed concurrently; reload before editing")
        _exec(conn, "UPDATE dw_business_knowledge SET payload_json=? WHERE asset_id=? AND workspace_id=?",
              (json.dumps(typed_payload, ensure_ascii=False), asset_id, _workspace()))
        _event(conn, asset_id, "update", str(data.get("actor") or ""), data)
        conn.commit()
    finally:
        conn.close()
    return get_asset(asset_id), content_changed, had_verdict_cache


def update_candidate(asset_id: str, data: dict, *, expected_revision: int | None = None) -> dict | None:
    """更新候选（title/content/scope/source/payload），内容变更的 term 候选在锁外重判。

    进程锁（``lifecycle.serialized``）只护库写层 ``_update_candidate_locked``；
    判定重跑（``landing.refresh_verdicts``，同步 LLM 最长 180s+）在锁外执行——
    锁内跑同步 LLM 会阻塞全进程知识写操作。锁外的并发安全由既有机制收敛：
    判定缓存 ``judged_revision`` 版本校验（发布路径 ``_cached_verdicts`` 失配即
    重跑 evaluate）+ ``merge_candidate_source`` 的 revision CAS（并发双刷新幂等，
    并发编辑时 refresh 返回 None 保持清空态=留评审，编辑流程不中断）。

    Args:
        asset_id: 候选 asset id。
        data: 更新字段（title/content/scope/source/payload/actor）；source 为
            合并语义（评审字段补写不吞蒸馏证据链）。
        expected_revision: 可选 revision CAS；当前 revision 不一致返回 None。

    Returns:
        更新后的资产 dict（内容变更且既有判定缓存的 term 候选为重判写回后的
        结果）；资产缺失、已停用或 CAS 失配返回 None。

    Raises:
        ValueError: 资产不可编辑（published / 非 active）、内容或 source 形态
            非法、无 CAS 时并发编辑匹配 0 行。
    """
    result, content_changed, had_verdict_cache = _update_candidate_locked(
        asset_id, data, expected_revision=expected_revision)
    if result is not None and content_changed and had_verdict_cache and result["asset_type"] == "term":
        # 编辑重判（设计 §4-L1「缓存与编辑失效」）：以更新后的资产重判并写回缓存。
        # merge_candidate_source 不推进 revision → judged_revision 恰等于编辑后
        # revision，发布路径 ``_cached_verdicts`` 按版本校验直接复用（每个内容版本
        # 恰好一次 LLM 终审）。重判失败（判定异常/并发编辑，refresh 返回 None）保持
        # 清空态=留评审，编辑流程不中断。term 边界与落库判定管道一致
        # （landing.judge_landed 同门：rule/mapping 判定语义单列，不进本管道）。
        from . import landing

        refreshed = landing.refresh_verdicts(result)
        if refreshed is not None:
            result = refreshed
    return result


def merge_candidate_source(asset_id: str, fields: dict, *, expected_revision: int | None = None) -> dict | None:
    """合并 source 子字段且不推进 revision（判定缓存写路径）。

    与 ``update_candidate`` 的差异：revision 不递增——判定缓存的 ``judged_revision``
    必须等于写入后的当前 revision（缓存与内容版本对齐；缓存推进 revision 会让
    judged_revision 永远落后一位，发布校验恒失配）。expected_revision 语义与
    ``update_candidate`` 相同：并发编辑匹配 0 行返回 None，调用方按并发处理。
    标题与内容不受本路径影响（只合并 source 子字段）。

    Args:
        asset_id: 候选 asset id。
        fields: 要合并进 source 的子字段（如 conflict_verdicts / alignment_suggestion）。
            值为 ``None`` 表示**删除该 source 键**（作废写路径，如同伴判定后的空缓存
            作废）；空列表是合法覆盖值（「已判定无命中」缓存），不清除——删除语义
            只认 ``None``，避免调用方误清。
        expected_revision: 可选 revision CAS；当前 revision 不一致返回 None。

    Returns:
        更新后的资产 dict；资产缺失、已停用或 CAS 失配返回 None。
    """
    lifecycle.check()
    asset = get_asset(asset_id)
    if asset is None:
        return None
    if not asset.get("active", 1):
        raise ValueError("inactive source knowledge cannot be edited; bind its source first")
    if asset["status"] not in {"candidate", "approved"}:
        raise ValueError("published assets are immutable; create a new candidate version")
    if expected_revision is not None and asset["revision"] != expected_revision:
        return None
    merged = {**asset["source"], **{key: value for key, value in fields.items() if value is not None}}
    for key, value in fields.items():
        if value is None:
            merged.pop(key, None)
    _ensure()
    conn = _connect()
    try:
        cursor = _exec(
            conn,
            "UPDATE dw_business_knowledge SET source_json=?,updated_at=? "
            "WHERE asset_id=? AND workspace_id=? AND revision=?",
            (
                json.dumps(merged, ensure_ascii=False),
                _now(),
                asset_id,
                _workspace(),
                asset["revision"],
            ),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return None
        _event(conn, asset_id, "update", "knowledge-landing", {"source": fields})
        conn.commit()
    finally:
        conn.close()
    return get_asset(asset_id)


def transition(asset_id: str, action: str, *, actor: str = "", resolution: str = "") -> dict | None:
    if action in {"approve", "publish"}:
        lifecycle.check()
    target = {"approve": "approved", "publish": "published", "retire": "retired"}.get(action)
    if not target:
        raise ValueError("action must be approve, publish, or retire")
    asset = get_asset(asset_id)
    if not asset:
        return None
    if not asset.get("active", 1) and action in {"approve", "publish"}:
        raise ValueError("inactive source knowledge cannot be reviewed; bind its source first")
    # publish 允许 candidate 直接发布（一次人工审核即发布，resolution 即审核结论）；
    # approve 保留为兼容动作：存量 approved 资产补发布、既有测试与外部调用链仍走
    # approve → publish 两步，语义不变
    allowed = {
        "approve": {"candidate"},
        "publish": {"candidate", "approved"},
        "retire": {"published", "approved", "candidate", "outdated"},
    }
    if asset["status"] == target:
        return asset
    if asset["status"] not in allowed[action]:
        raise ValueError(f"cannot {action} asset in {asset['status']} status")
    # scope 归一化只发生在 publish 分支；approve/retire 路径必须预置 False，
    # 否则下方 UPDATE 分支引用未赋值变量（8b3cb6e79 引入的缺陷）。
    scope_pinned = False
    conflict_rows = conflicts(asset) if action in {"approve", "publish"} else []
    if conflict_rows and not (
        resolution.strip()
        or any(
            json.loads(event["payload_json"]).get("resolution")
            for event in events(asset_id)
            if event["action"] == "approve"
        )
    ):
        raise ValueError("unresolved knowledge conflicts: record resolution or revise the candidate")
    # 状态模型定稿：【待澄清】与【待审核】互斥同层，待澄清条目不允许发布——
    # 存在未完成澄清的判定（alert/block 且对方仍活跃、无 clarify_done 标记）时
    # 拒绝发布，引导回待澄清流程；前端禁用发布按钮之外的后端真实边界（API 直
    # 调同样拦截）。同名门禁（上方 conflicts）与本守卫并存，互不替代。
    if action == "publish" and _unresolved_clarification(asset):
        raise ValueError("存在待澄清的判定关系，请先完成处理")
    if action == "publish":
        from .publication import normalize_scope_refs, validate_publication

        validate_publication(asset)
        # Publication is the reviewed moment to pin logical table.column refs
        # to snapshot node IDs; the normalized scope is what read-side
        # expansion and graph projection consume.
        if asset["asset_type"] == "mapping":
            from .publication import pin_physical_targets

            normalized = pin_physical_targets(asset)
        elif asset["asset_type"] == "rule":
            from .publication import pin_rule_targets

            normalized = pin_rule_targets(asset)
        else:
            normalized = normalize_scope_refs(asset)
        scope_pinned = normalized["scope"] != asset["scope"]
        asset = normalized
    metric_dependencies, metric_sources = {}, set()
    if action == "publish" and asset["asset_type"] == "rule":
        from .publication import rule_metric_dependencies

        metric_dependencies, metric_sources = rule_metric_dependencies(asset)
    authority_result = None
    if action == "publish" and asset["asset_type"] in {"term", "metric"}:
        lifecycle.check()
        from .publication import publish_authority_asset

        # Authority projection is idempotent (new term IDs derive from asset_id)
        # and is prepared outside the catalog transaction. A concurrent catalog
        # update therefore cannot leave an open SQL transaction around a graph or
        # glossary write; a retry reconciles the same authority reference.
        authority_result = publish_authority_asset(asset)
    conn = _connect()
    try:
        if action == "publish":
            lifecycle.check()
            # Serialize siblings on their immutable lineage root (also cross-process).
            from dataswarm.knowledge.engine.common.meta_db import _is_sqlite_conn

            sqlite = _is_sqlite_conn(conn)
            _exec(conn, "BEGIN IMMEDIATE" if sqlite else "START TRANSACTION")
            # Source locks precede consistent reads, sharing the lifecycle lock order.
            for source_id in sorted(set(asset["scope"].get("source_ids") or []) | metric_sources):
                current_source = _fetch_one_dict(conn, "SELECT * FROM dw_datasources WHERE workspace_id=? AND source_id=?"
                                                + ("" if sqlite else " FOR UPDATE"), (_workspace(), source_id))
                anchors = [item for item in asset["scope"].get("physical_associations") or []
                           if item["source_id"] == source_id]
                if source_id in metric_sources and (not current_source or not current_source.get("enabled")):
                    raise ValueError("rule metric source changed during review")
                if anchors and (not current_source or any(
                        item.get("binding_generation") != current_source["binding_generation"] or
                        item.get("snapshot_id") != current_source.get("current_snapshot_id") for item in anchors)):
                    raise ValueError("physical target changed during review; reload and revalidate")
            root = asset.get("lineage_id") or asset_id
            _fetch_one_dict(conn, "SELECT asset_id FROM dw_business_knowledge WHERE asset_id=? AND workspace_id=?"
                            + ("" if sqlite else " FOR UPDATE"), (root, _workspace()))
            for metric_key, revision_id in metric_dependencies.items():
                dependency = _fetch_one_dict(conn, "SELECT d.current_revision_id,r.status FROM dw_metric_defs d "
                                            "JOIN dw_metric_revisions r ON r.revision_id=d.current_revision_id "
                                            "WHERE d.workspace_id=? AND d.metric_key=?"
                                            + ("" if sqlite else " FOR UPDATE"), (_workspace(), metric_key))
                if not dependency or dependency["current_revision_id"] != revision_id or dependency["status"] == "outdated":
                    raise ValueError("rule metric dependency changed during review")
            sibling = _fetch_one_dict(conn, "SELECT asset_id FROM dw_business_knowledge WHERE workspace_id=? "
                                      "AND lineage_id=? AND status='published' AND asset_id<>?",
                                      (_workspace(), root, asset_id))
            if sibling:
                if sibling["asset_id"] != asset.get("supersedes_asset_id"):
                    raise ValueError("another version of this lineage is already published")
                _exec(
                    conn,
                    "UPDATE dw_business_knowledge SET status='retired',revision=revision+1,updated_at=? "
                    "WHERE asset_id=? AND workspace_id=? AND status='published'",
                    (_now(), sibling["asset_id"], _workspace()),
                )
                _event(conn, sibling["asset_id"], "superseded", actor, {"replacement_asset_id": asset_id})
            from ..semantic import associations

            _exec(conn, "DELETE FROM dw_physical_associations WHERE workspace_id=? AND asset_kind='knowledge' AND asset_id=?",
                  (_workspace(), asset_id))
            associations.record_scope(conn, _workspace(), "knowledge", asset_id, asset["scope"], explicit_write=True)
        if scope_pinned:
            cursor = _exec(
                conn,
                "UPDATE dw_business_knowledge SET status=?,revision=revision+1,updated_at=?,"
                "published_at=?,scope_json=? WHERE asset_id=? AND workspace_id=? "
                "AND revision=? AND status=?",
                (
                    target,
                    _now(),
                    _now(),
                    json.dumps(asset["scope"], ensure_ascii=False),
                    asset_id,
                    _workspace(),
                    asset["revision"],
                    asset["status"],
                ),
            )
        else:
            cursor = _exec(
                conn,
                "UPDATE dw_business_knowledge SET status=?,revision=revision+1,"
                "updated_at=?,published_at=? "
                "WHERE asset_id=? AND workspace_id=? AND revision=? AND status=?",
                (
                    target,
                    _now(),
                    _now() if target == "published" else asset.get("published_at", ""),
                    asset_id,
                    _workspace(),
                    asset["revision"],
                    asset["status"],
                ),
            )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ValueError("candidate changed concurrently; reload before reviewing")
        if action == "publish":
            _exec(conn, "UPDATE dw_business_knowledge SET validation_json=? WHERE asset_id=? AND workspace_id=?",
                  (json.dumps({"status": "passed", "payload_version": asset.get("payload_version", 1),
                               "validated_at": _now(), "scope": asset["scope"],
                               "typed_references_checked": bool(asset.get("payload"))}, ensure_ascii=False),
                   asset_id, _workspace()))
        _event(
            conn,
            asset_id,
            action,
            actor,
            {
                "resolution": resolution,
                "conflicts": conflict_rows,
                "revision": asset["revision"] + 1,
                "authority_result": authority_result,
            },
        )
        conn.commit()
    finally:
        conn.close()
    result = get_asset(asset_id)
    if result is None:
        return None
    if action in {"publish", "retire"}:
        from .publication import project_asset

        if result["asset_type"] in {"metric", "term"}:
            result["projection"] = authority_result or {"status": "retired"}
        else:
            result["projection"] = project_asset(result)
        conn = _connect()
        try:
            _event(conn, asset_id, "projection", actor, result["projection"])
            conn.commit()
        finally:
            conn.close()
    if action == "retire" and result["asset_type"] == "term":
        from .publication import retire_authority_asset

        result["authority_retirement"] = retire_authority_asset(asset_id, events(asset_id))
    return result


def resolve_for_plan(plan: dict[str, Any]) -> dict[str, Any]:
    from .selection import resolve_for_plan as resolve

    return resolve(plan)
