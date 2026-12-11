# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis/execute.py —— L3 统一执行前 guard 组合 + 执行委托。

guard 顺序（方案 L3③）：撤销状态 → 只读单语句 → 授权 → 结构兼容复验 →
行数上限，全过才委托 ``sql/service.run_sql``（source_id 通道自带 workspace
校验与截断 envelope）。CSV 落盘由编排层脚本完成（服务端不产文件）。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import sqlglot

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

from ..access.connectors.sql_guard import validate_read_only_sql
from ..access.connectors.errors import ConnectorError
from ..metrics.guard import out_of_scope_tables
from ..sql import service as sql_service
from .checks import temp_scope_tables_of, uses_temp_scope
from .source import source_type_of as _source_type_of
from .model import (
    CHECK_FAIL,
    CHECK_PASS,
    GROUNDING_G1,
    GROUNDING_G2,
    GROUNDING_G3,
    NON_AUTHORITY_NO_PROVIDER,
    CheckResult,
)

logger = logging.getLogger(__name__)

# 执行行数上限（方案：执行器另设超时、行数与成本上限）
DEFAULT_EXECUTE_LIMIT = 500
MAX_EXECUTE_LIMIT = 5000


def execute_request(body: dict[str, Any]) -> dict[str, Any]:
    """统一执行（execute 端点入口）。

    Args:
        body: ``{"analysis_id"?, "component_id"?, "sql", "source_id"?,
        "db_ref"?, "selected"?[{metric_key}], "temp_scope"?, "limit"?}``；
        或编译产物通道 ``{"compile_query_id", "sql_template", "params",
        "selected", ...}``（compile 端点产出——服务端按追溯记录验证并重导出
        可执行 SQL，客户端不提交可执行文本）。

    Returns:
        ``{"ok", "rows", "columns", "row_count", "truncated", "elapsed_ms",
        "db_ref", "grounding_level", "non_authoritative_reasons", "guard"}``——
        guard 失败时 ``ok=False`` 且带 ``guard`` 明细（不再执行）；编译产物
        通道验证通过时产物标 ``authoritative=true`` / ``grounding_level=G1``。
        临时 scope 查询成功时附 ``semantic_collection``，返回回流任务或跳过原因。
    """
    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    compile_query_id = str(body.get("compile_query_id") or "")
    sql_template = str(body.get("sql_template") or "")
    compiled_channel = bool(compile_query_id or sql_template)
    if compiled_channel:
        if not (compile_query_id and sql_template):
            raise ValueError("compile_query_id 与 sql_template 必须成对提供")
        verify_detail = _verify_compile_record(workspace_id, compile_query_id, sql_template, body)
        if verify_detail is not None:
            blocked = _blocked(sql_template, [CheckResult("compile_record", CHECK_FAIL, verify_detail).to_dict()])
            blocked["retry_hint"] = (
                "重新调用 compile 取得新的 query_id、sql_template 和 params 后再执行；不要修改旧记录。"
            )
            return blocked
        from ..metrics import service as metric_service

        sql = metric_service.inline_params(sql_template, tuple(body.get("params") or ()))
    else:
        sql = str(body.get("sql") or "").strip()
        if not sql:
            raise ValueError("sql 不能为空")
    limit = max(1, min(int(body.get("limit") or DEFAULT_EXECUTE_LIMIT), MAX_EXECUTE_LIMIT))
    source_id = str(body.get("source_id") or "")
    if not source_id:
        return _blocked(sql, [CheckResult("authorization", CHECK_FAIL, "source_id is required").to_dict()])
    db_ref = str(body.get("db_ref") or "")

    guard: list[dict[str, str]] = []

    # ---- guard 1：撤销状态（选定指标任一非 published → 拒绝执行）----
    revoked = _revoked_selected(workspace_id, body.get("selected") or ())
    if revoked:
        guard.append(
            CheckResult("revocation", CHECK_FAIL, f"指标 {revoked} 已撤销或非 published——撤销立即阻断新执行").to_dict()
        )
        return _blocked(sql, guard)
    guard.append(CheckResult("revocation", CHECK_PASS, "").to_dict())

    # ---- guard 2：只读单语句 ----
    try:
        source_type = _source_type_of(source_id, db_ref)
    except (ValueError, PermissionError, ConnectorError) as exc:
        return _blocked(sql, [CheckResult("authorization", CHECK_FAIL, str(exc)).to_dict()])
    try:
        validate_read_only_sql(sql, source_type=source_type)
        guard.append(CheckResult("read_only", CHECK_PASS, "").to_dict())
    except Exception as exc:  # noqa: BLE001 —— QueryValidationError 等，统一挡下
        guard.append(CheckResult("read_only", CHECK_FAIL, str(exc)).to_dict())
        return _blocked(sql, guard)

    # ---- guard 3：授权（source → db_ref 必须归属当前 workspace）----
    authorized_ref = _authorized_ref(workspace_id, source_id, db_ref)
    if authorized_ref is None:
        guard.append(
            CheckResult(
                "authorization", CHECK_FAIL, f"数据源 {source_id or db_ref} 不在当前工作空间授权范围内"
            ).to_dict()
        )
        return _blocked(sql, guard)
    guard.append(CheckResult("authorization", CHECK_PASS, "").to_dict())

    # ---- guard 4：结构兼容复验（引用对象 ⊆ 当前快照 ∪ 临时 scope）----
    scope_detail = _structure_compatible(sql, body.get("temp_scope") or {}, source_type=source_type)
    if scope_detail is not None:
        guard.append(CheckResult("structure_compatibility", CHECK_FAIL, scope_detail).to_dict())
        return _blocked(sql, guard)
    guard.append(CheckResult("structure_compatibility", CHECK_PASS, "").to_dict())

    # ---- 委托统一执行通道 ----
    def physical_read():
        from .transient import is_transient

        for index in range(2):
            value = sql_service.run_sql(
                authorized_ref, sql, limit=limit, workspace_id=workspace_id, source_id=source_id)
            if not value.get("ok") and re.search(
                    r"readtimeout|timed? out|lost connection|connection (?:reset|aborted)|server has gone away",
                    str(value.get("error")), re.I):
                return {"ok": False, "error": "query_execution_indeterminate", "guard": [{
                    "name": "query_indeterminate", "status": "fail",
                    "detail": "数据库返回中断，无法确认原SQL是否已结束，不自动重发"}]}
            # Only the owner retries a completed, explicitly failed read. An
            # exception/unknown remote outcome is never automatically reissued.
            if value.get("ok") or index or not key or not is_transient(value.get("error")):
                return value
        raise RuntimeError("unreachable physical query retry")

    analysis_id = str(body.get("analysis_id") or "")
    key = None
    if analysis_id and not body.get("temp_scope"):
        from . import query_coordinator, task_store
        from ..datasource import store as source_store
        from ..semantic import repository

        state = task_store.get(analysis_id)
        source = source_store.find_source(source_id, workspace_id=workspace_id) if source_id else {}
        snapshot = repository.latest_published_snapshot(source_id) if source_id else None
        key = query_coordinator.query_key(sql, sqlglot_dialect(source_type), {
            "workspace_id": workspace_id, "analysis_id": analysis_id,
            "source_id": source_id, "authorized_ref": authorized_ref,
            "source_config": source or {}, "limit": limit, "dialect": source_type,
            "snapshot_id": snapshot.snapshot_id if snapshot else None,
            "semantic_versions": (state.get("context") or {}).get("semantic_versions", {}),
            "selected": body.get("selected") or [], "params": body.get("params") or []})

    def still_authorized():
        if _authorized_ref(workspace_id, source_id, db_ref) != authorized_ref:
            return False
        if _revoked_selected(workspace_id, body.get("selected") or ()):
            return False
        if compiled_channel and _verify_compile_record(workspace_id, compile_query_id, sql_template, body):
            return False
        if key and source_id:
            current = repository.latest_published_snapshot(source_id)
            if (current.snapshot_id if current else None) != (snapshot.snapshot_id if snapshot else None):
                return False
            if source_store.find_source(source_id, workspace_id=workspace_id) != source:
                return False
        return True

    result = query_coordinator.run(analysis_id, key, physical_read, still_authorized) if key else physical_read()
    if result.get("error") == "query_execution_indeterminate":
        return result
    result.setdefault("ok", False)
    result["analysis_id"] = str(body.get("analysis_id") or "")
    result["component_id"] = str(body.get("component_id") or "")
    result["guard"] = guard
    if compiled_channel:
        # 编译产物：构造即正确（compiler 当第一个 Provider）——G1 + 权威，
        # 免六项口径检查；guard（撤销/只读/授权/结构）照常复验
        result["grounding_level"] = GROUNDING_G1
        result["definition_grounded"] = True
        result["query_semantics_verified"] = True
        result["authoritative"] = True
        result["non_authoritative_reasons"] = []
        return result
    # 产物标注（LLM 生成路径 P0 全部非权威）：引用了临时 scope 对象 → G3；
    # 否则按快照归属 G2（G1 资格由 check 端点判定——execute 不重复六项口径检查）
    temp_tables = temp_scope_tables_of(body.get("temp_scope"))
    uses_temp = _uses_temp_scope(sql, temp_tables, source_type=source_type)
    selected = body.get("selected") or []
    reasons = [NON_AUTHORITY_NO_PROVIDER]
    if uses_temp:
        reasons.append("temporary_scope")
    result["grounding_level"] = GROUNDING_G3 if uses_temp else GROUNDING_G2
    result["non_authoritative_reasons"] = reasons
    # G1 资格：带 selected 且未用临时 scope 时重跑程序化推导（sqlglot 毫秒级）——
    # 修复 check=G1 但 execute 降级 G2 的不一致（同 SQL 同指标，等级必须一致）
    if result.get("ok") and selected and not uses_temp:
        try:
            from . import checks as analysis_checks

            check_outcome = analysis_checks.check_request(
                {
                    "sql": sql,
                    "selected": selected,
                    "source_id": source_id,
                    "db_ref": db_ref,
                    "temp_scope": body.get("temp_scope") or None,
                    "time": body.get("time"),
                }
            )
            result["grounding_level"] = check_outcome["grounding_level"]
            result["non_authoritative_reasons"] = check_outcome["non_authoritative_reasons"]
            result["grounding_checks"] = check_outcome["checks"]
        except Exception as exc:  # noqa: BLE001 —— 推导失败保底 G2，不阻断执行
            result["grounding_derive_error"] = f"{type(exc).__name__}: {exc}"
    # 探索发现异步回流增量采集（方案：新发现触发增量采集，下次不再需要临时 scope）
    if result.get("ok") and uses_temp and source_id and _has_new_scope(source_id, temp_tables):
        result["semantic_collection"] = _trigger_incremental_collection(source_id, workspace_id)
    return result


def _has_new_scope(source_id: str, temporary: dict[str, list[str]]) -> bool:
    """Re-describing known fields must not publish a new snapshot mid-analysis."""
    from ..semantic import repository

    snapshot = repository.latest_published_snapshot(source_id)
    if snapshot is None:
        return True
    known = {table.name: {c.name for c in table.columns if c.status == "active"}
             for table in snapshot.tables if table.status == "active"}
    return any(table not in known or not set(columns) <= known[table]
               for table, columns in temporary.items())


def _trigger_incremental_collection(source_id: str, workspace_id: str) -> dict:
    """临时 scope 执行成功后返回可追踪的采集任务或明确的跳过原因。

    语义服务负责后台采集与工作空间内同源任务复用；此处只做轻量启动，
    不为不支持的源额外创建线程。启动失败作为响应附加状态，不改变查询结果。
    """
    from ..datasource.service import trigger_semantic_collection

    return trigger_semantic_collection(source_id, workspace_id, trigger_type="query_feedback")


def _verify_compile_record(workspace_id: str, query_id: str, sql_template: str, body: dict | None = None) -> str | None:
    """编译追溯记录验证：存在、workspace 一致、权威、模板一致。

    编译通道的信任根是 ``dw_metric_queries`` 追溯记录（compile 端点写入），
    而不是客户端回传——模板与记录不符即拒（产物被改写或版本漂移）。

    Returns:
        验证失败原因；通过返回 None。
    """
    from ..metrics import store

    record = store.get_query(query_id)
    if record is None:
        return f"编译追溯记录 {query_id} 不存在（产物过期或未经过 compile 端点）"
    if str(record.get("workspace_id") or "") != workspace_id:
        return "编译追溯记录不属于当前工作空间"
    if not record.get("authoritative"):
        return "编译追溯记录非权威产物"
    if record.get("error_code") or record.get("error_message"):
        return "编译追溯记录已失败，请重新编译"
    if str(record.get("generated_sql") or "") != sql_template:
        return "SQL 模板与编译追溯记录不一致（产物被改写或版本漂移）"
    from ..knowledge.lifecycle import source_key

    body = body or {}
    try:
        params = json.loads(record.get("sql_params_json") or "null")
        validation = json.loads(record.get("validation_json") or "{}")
        identity = validation.get("compile_identity") or {}
        revisions = identity.get("revision_ids")
        if not isinstance(params, list) or not revisions or not identity.get("source_key"):
            return "旧编译记录缺少完整身份，请重新编译"
        if json.dumps(params, sort_keys=True) != json.dumps(body.get("params", []), sort_keys=True):
            return "参数与编译追溯记录不一致，请重新编译"
        release = store.get_active_release(workspace_id)
        if not release or release.status != "published" or release.release_id != record.get("release_id"):
            return "编译发布批次已失效，请重新编译"
        if not set(revisions).issubset(release.revision_ids):
            return "编译修订不属于当前发布批次"
        physical_bindings = []
        for rid in revisions:
            revision = store.get_revision(rid)
            if not revision or revision.status != "published":
                return "编译指标已撤销或删除"
            metric = store.get_def(revision.metric_id)
            if not metric or metric.current_revision_id != rid or metric.status in {"archived", "retired"}:
                return "编译指标已删除或修订已变更"
            bindings = store.list_bindings(rid)
            physical_bindings.extend(bindings)
            # Ratios/derived metrics need not own a binding: their dependency
            # revisions carry the physical objects used by the compiler.
            if any(source_key(b.datasource_ref) != identity["source_key"] for b in bindings):
                return "指标物理绑定已变更，请重新编译"
        if not physical_bindings:
            return "编译指标的物理绑定已删除"
        target = _authorized_ref(workspace_id, str(body.get("source_id") or ""), str(body.get("db_ref") or ""))
        if not target or source_key(target) != identity["source_key"]:
            return "执行数据源与编译目标不一致"
    except (TypeError, ValueError, KeyError):
        return "编译记录身份无效，请重新编译"
    return None


def _uses_temp_scope(
    sql: str,
    temp_tables: dict[str, list[str]],
    source_type: str = "mysql",
) -> bool:
    """SQL 引用对象是否落在临时 scope 内（G3 判定；扫描原子共用 checks.uses_temp_scope）。"""
    if not temp_tables:
        return False
    try:
        parsed = sqlglot.parse_one(sql, read=sqlglot_dialect(source_type))
    except Exception:  # noqa: BLE001 —— 解析失败在 guard 已拦，这里保守 False
        return False
    return uses_temp_scope(parsed, temp_tables)


def _blocked(sql: str, guard: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "guard_blocked",
        "guard": guard,
        "sql": sql,
        "row_count": 0,
        "rows": [],
        "columns": [],
    }


def _revoked_selected(workspace_id: str, selected) -> str | None:
    """选定指标任一撤销/归档/非 published → 返回该 metric_key。"""
    from ..metrics import store

    release_revoked: bool | None = None  # 惰性回源一次：无有效候选不查 release
    for item in selected or ():
        if not isinstance(item, dict):
            continue
        metric_key = str(item.get("metric_key") or "")
        if not metric_key:
            continue
        if store.published_revision_of(workspace_id, metric_key) is None:
            return metric_key
        if release_revoked is None:
            release = store.get_active_release(workspace_id)
            release_revoked = release is not None and release.status == "revoked"
        if release_revoked:
            return metric_key
    return None


def _authorized_ref(workspace_id: str, source_id: str, db_ref: str) -> str | None:
    """source/db_ref 归属校验（business 角色）；返回规范化 ref 或 None。"""
    from ..datasource.access import resolve_source

    try:
        return str(resolve_source(source_id, db_ref, workspace_id or None).row.get("db_ref") or "") or None
    except (ValueError, PermissionError):
        return None
    except ConnectorError:
        return None


def _structure_compatible(
    sql: str,
    temp_scope: dict[str, Any],
    source_type: str = "mysql",
) -> str | None:
    """结构兼容复验：SQL 引用对象 ⊆ 当前快照 ∪ 临时 scope。

    Returns:
        不兼容时返回越界明细；兼容返回 None。无快照时（源未采集）退化为
        只验临时 scope（探索链路合法路径）。
    """
    from .checks import _snapshot_scope_tables

    try:
        parsed = sqlglot.parse_one(sql, read=sqlglot_dialect(source_type))
    except Exception as exc:  # noqa: BLE001 —— 解析失败在只读 guard 已拦，这里兜底
        return f"SQL 解析失败: {exc}"
    temp_tables = temp_scope_tables_of(temp_scope)
    snapshot_tables = _snapshot_scope_tables()
    union_tables = set(snapshot_tables) | set(temp_tables)
    if not union_tables:
        return None  # 无快照无临时 scope：探索链路由授权/只读兜底
    violations = [f"表 {name}" for name in out_of_scope_tables(parsed, union_tables)]
    if violations:
        return "、".join(violations)
    return None
