# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Multi-source semantic collection, diff, graph publish and impact orchestration."""

from __future__ import annotations

import json
import logging
import os
import threading
import unicodedata
import uuid
from typing import Any

from dataswarm.knowledge.engine.common import timeutil
from dataswarm.knowledge.engine.datasource import store as datasource_store
from dataswarm.knowledge.engine.access import db_connector
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.access.dialect_registry import TEXT, logical_type, quote_ident
from ..common.redact import mask_sensitive
from dataswarm.knowledge.engine.common.meta_db import _connect

from . import impact, repository, vector_store
from .adapters import MySQLMetadataAdapter as MySQLMetadataAdapter, metadata_adapter_for
from .adapters.base import CollectionOptions, is_identifier_column as _is_identifier_column
from .fingerprint import diff_snapshots
from .graph import add_deprecated_tombstones, build_projection
from .semantica import SemanticaAdapter, from_environment, graph_projection_enabled

logger = logging.getLogger(__name__)

_running_lock = threading.Lock()
_running_sources: dict[tuple[str, str], str] = {}

# 维值字典抽取门槛（L1 第四路召回的数据面）：低基数非敏感文本列，采样源仅保留观察值。
# 阈值可经 env 校准（方案建议初值 1000）。
VALUE_DICT_DEFAULT_MAX_DISTINCT = 1000
# 参与字典的列类型族：字符串/枚举族。日期族（date/time/year）曾有意纳入，
# 实证为无效召回：问句时间表述分词后与日期值子串互撞（「2017 年 8 月」→
# '2017-07-14 00:00:00'），时间过滤走 SQL WHERE 且时间列已由 schema 路
# timeField 识别，维值路只负责跨语言/简称映射——日期值入字典是三重浪费
# （污染 top-N、撑大 EMB 语料、模型噪音），full-merge-1021 取证后移除。
# 列名含这些 token 的整列排除：邮编/电话/证件号是标识与通信类，值多为
# 纯数字串——对问句召回无语义（「按邮编查数」不存在跨语言映射需求），
# seller_zip_code_prefix 曾以 879 行占字典 44%（同一轮取证）。ID 列
# （_id 结尾）同理：标识符无枚举语义。按「列」而不是「纯数字值」过滤，
# 避免误杀评分/季度/月份等小整数枚举域。
VALUE_DICT_EXCLUDE_COLUMN_TOKENS = ("zip", "postal", "phone", "cpf", "cnpj", "ssn", "fax")


def _authorized_source(source_id: str, workspace_id: str) -> dict | None:
    """Return an active registration owned by the selected workspace."""
    try:
        source = datasource_store.find_local_source(source_id, workspace_id=workspace_id)
        return source if source and source.get("workspace_id") == workspace_id else None
    except Exception:
        return None


def start_run(data: dict, adapter: SemanticaAdapter | None = None, synchronous: bool = False) -> dict:
    """Create a collection run and execute it asynchronously by default."""
    source_id = str(data.get("source_id") or "").strip()
    if not source_id:
        raise ValueError("source_id is required")
    workspace_id = workspace_context.current_workspace().workspace_id
    source = _authorized_source(source_id, workspace_id)
    if not source or not source.get("enabled", True):
        raise ValueError("source_not_available")
    metadata_adapter_for(source)  # Validate declared capabilities before creating a run; no source I/O.
    schemas = tuple(str(item).strip() for item in data.get("schemas", []) if str(item).strip())
    if len(schemas) > 3:
        raise ValueError("semantic collection supports at most 3 schemas per run")
    options = CollectionOptions(
        schemas=schemas,
        include_profile=bool(data.get("include_profile", True)),
        profile_max_columns_per_table=max(0, min(int(data.get("profile_max_columns_per_table", 20)), 100)),
        profile_top_k=max(0, min(int(data.get("profile_top_k", 10)), 50)),
        profile_sample_rows=max(100, min(int(data.get("profile_sample_rows", 10000)), 100000)),
    )
    run_id = str(data.get("run_id") or f"semantic-run-{uuid.uuid4().hex}")
    with _running_lock:
        key = (workspace_id, source_id)
        existing = _running_sources.get(key)
        if existing:
            return repository.get_run(existing) or {"run_id": existing, "status": "running"}
        _running_sources[key] = run_id
    try:
        repository.create_run(
            run_id,
            source_id,
            str(data.get("trigger_type") or "manual"),
            {"schemas": list(schemas), "source_type": source.get("source_type")},
        )
        if synchronous:
            _execute(workspace_id, source, run_id, options, adapter)
        else:
            thread = threading.Thread(
                target=_execute,
                args=(workspace_id, source, run_id, options, adapter),
                name=f"semantic-{source_id}",
                daemon=True,
            )
            thread.start()
    except Exception:
        with _running_lock:
            _running_sources.pop(key, None)
        raise
    return get_run(run_id) or {"run_id": run_id, "status": "queued"}


def start_run_for_binding(source_id: str, workspace_id: str) -> dict:
    """Start the first asynchronous collection after a workspace binding.

    The workspace context is installed explicitly because binding requests may
    carry the target workspace in the JSON body rather than in the request
    header. Any validation or persistence failure is handled by the caller so
    a successful binding is never rolled back by collection startup.
    """
    return _start_automatic_run(source_id, workspace_id, "binding")


def start_run_for_query(source_id: str, workspace_id: str) -> dict:
    """Queue collection after a successful query discovers temporary-scope objects."""
    return _start_automatic_run(source_id, workspace_id, "query_feedback")


def _start_automatic_run(source_id: str, workspace_id: str, trigger_type: str) -> dict:
    """Return explicit non-start reasons while keeping binding/query success independent."""
    unavailable = {
        "status": "source_not_available",
        "reason": "source_not_available",
        "warnings": ["source_not_available"],
    }
    try:
        context = workspace_context.resolve(workspace_id)
        token = workspace_context.set_current(context.workspace_id)
    except Exception:
        return unavailable
    try:
        source = _authorized_source(source_id, context.workspace_id)
        if not source:
            return unavailable
        if not source.get("enabled", True):
            return {"status": "disabled", "reason": "source_disabled", "warnings": ["source_disabled"]}
        try:
            metadata_adapter_for(source)
        except ValueError:
            return {
                "status": "unsupported",
                "reason": "semantic_source_unsupported",
                "warnings": ["semantic_source_unsupported"],
            }
        return start_run(
            {
                "source_id": source_id,
                "trigger_type": trigger_type,
                "include_profile": True,
            }
        )
    finally:
        workspace_context.reset(token)


def _execute(
    workspace_id: str,
    source: dict,
    run_id: str,
    options: CollectionOptions,
    adapter: SemanticaAdapter | None,
) -> None:
    token = workspace_context.set_current(workspace_id)
    key = (workspace_id, source["source_id"])
    collector = None
    phase = "collect"
    try:
        repository.update_run(run_id, status="running")
        previous = repository.latest_published_snapshot(source["source_id"])
        snapshot_id = f"snapshot:{source['source_id']}:{run_id}"
        collector = metadata_adapter_for(source)
        snapshot = collector.collect(source, run_id, snapshot_id, options)
        snapshot.scope["binding_generation"] = int(source.get("binding_generation") or 1)
        if not repository.snapshot_is_current(snapshot):
            raise ValueError("source_generation_changed")
        _validate_collection_size(previous, snapshot)
        events = diff_snapshots(previous, snapshot)
        # 维值字典抽取（L1 第四路）：快照 staged 前落库，随 snapshot_id 版本化。
        # 字典是召回增强——抽取失败只记日志，绝不阻断采集/发布（对齐向量同步降级纪律）
        value_status: dict[str, Any] = {}
        try:
            dict_rows = extract_value_dict(
                str(source.get("db_ref") or ""), snapshot, collector=collector, diagnostics=value_status
            )
        except Exception as exc:
            dict_rows = []
            value_status.update(
                status="failed", reason="value_dictionary_collection_failed", error=type(exc).__name__, rows=0
            )
        snapshot.scope["value_dictionary"] = value_status
        if dict_rows:
            try:
                repository.save_value_dict(source["source_id"], snapshot.snapshot_id, dict_rows)
            except Exception as exc:  # noqa: BLE001 —— 落库失败降级为无字典
                value_status.update(
                    status="failed", reason="value_dictionary_persistence_failed", error=type(exc).__name__
                )
                logger.warning("[semantic.service][warn] 维值字典落库失败: %s: %s", type(exc).__name__, exc)
        phase = "stage"
        repository.save_snapshot(snapshot, "staged")
        repository.save_profiles(snapshot)
        projection = add_deprecated_tombstones(build_projection(snapshot), previous, events)
        projection.workspace_id = workspace_id or "default"
        projection.release_id = ""
        # 图投影（可重建衍生品）：知识服务的图谱开关（默认关）
        # 关 → 整段降级，快照照常发布，配好 Neo4j 并打开开关后下一次采集自动重建
        # （元数据库是真相源，召回不读图）；开 → from_environment 照常构造，
        # 图侧失败让 run 失败（配置了就该工作，失败要暴露）
        graph_status: dict[str, Any] = {"status": "ok"}
        graph_version = ""
        graph_adapter = adapter
        if graph_adapter is None and graph_projection_enabled():
            graph_adapter = from_environment()
        if graph_adapter is not None:
            if not repository.snapshot_is_current(snapshot):
                raise ValueError("source_generation_changed")
            graph_prefix = f"physical/{workspace_id or 'default'}/{source['source_id']}"
            generation = int(snapshot.scope["binding_generation"])
            namespace = f"{graph_prefix}/generation-{generation}"
            stage_id = graph_adapter.stage(namespace, snapshot_id, projection)
            repository.update_run(
                run_id,
                status="staged",
                base_snapshot_id=previous.snapshot_id if previous else None,
                current_snapshot_id=snapshot.snapshot_id,
                semantica_stage_id=stage_id,
            )
            graph_adapter.validate(stage_id)
            phase = "publish"
            result = graph_adapter.publish(stage_id)
            graph_version = result.version
        else:
            graph_status = {"status": "unavailable", "reason": "graph_projection_disabled"}
            # 无 stage_id 可记，仍落 base/current snapshot 关联（终态 update 不含这两个字段）
            repository.update_run(
                run_id,
                status="staged",
                base_snapshot_id=previous.snapshot_id if previous else None,
                current_snapshot_id=snapshot.snapshot_id,
            )
            phase = "publish"
        if not repository.snapshot_is_current(snapshot):
            raise ValueError("source_generation_changed")
        phase = "impact"
        impact_status: dict[str, Any] = {"status": "ok"}
        impact_conn = _connect()
        try:
            from dataswarm.knowledge.engine.common.meta_db import _exec, _is_sqlite_conn

            _exec(impact_conn, "BEGIN IMMEDIATE" if _is_sqlite_conn(impact_conn) else "START TRANSACTION")
            repository.save_snapshot(snapshot, "published", graph_version, enforce_generation=True, conn=impact_conn)
            repository.save_change_events(run_id, source["source_id"], events, conn=impact_conn)
            alerts = impact.propagate(source["source_id"], events, str(source.get("db_ref") or ""), conn=impact_conn)
            impact_conn.commit()
        except Exception:
            impact_conn.rollback()
            raise
        finally:
            impact_conn.close()
        if graph_adapter is not None and generation > 1:
            try:
                graph_adapter.delete_graph_nodes(graph_prefix)
                for old_generation in range(1, generation):
                    graph_adapter.delete_graph_nodes(f"{graph_prefix}/generation-{old_generation}")
            except Exception as exc:  # noqa: BLE001 - current generation is already published
                logger.warning("[semantic.service] old graph cleanup failed: %s", type(exc).__name__)
        # 发布成功后清理旧快照的字典行（字典只保留最新 published 一代）
        try:
            repository.purge_value_dict(source["source_id"], keep_snapshot_ids=[snapshot.snapshot_id])
        except Exception as exc:  # noqa: BLE001 —— 清理失败只留冗余行，不影响读（按快照过滤）
            logger.warning("[semantic.service][warn] 维值字典旧快照清理失败: %s: %s", type(exc).__name__, exc)
        vector_status = _sync_vectors(workspace_id, source, snapshot)
        from . import side_effects

        side_effects.schedule(workspace_id)
        repository.update_run(
            run_id,
            status="published",
            semantica_version=graph_version,
            finished_at=timeutil.now_iso(),
            error_json=json.dumps(
                {
                    "alerts": len(alerts),
                    "value_dictionary": value_status,
                    "vectors": vector_status,
                    "impact": impact_status,
                    "collection_scope": snapshot.scope,
                    "collection_warnings": snapshot.errors,
                    "graph": graph_status,
                },
                ensure_ascii=False,
            ),
        )
    except Exception as exc:
        # F-083 P2：异常消息必须随 run 落库——只留类名的 error_json 曾让排障
        # 被迫独立进程复现（「no excel files」找了一小时）；服务日志同步留全栈。
        # detail 过 mask_sensitive：异常文本可能携带连接串（凭据红线，
        # test_failed_recollection_keeps_previous_snapshot_and_dictionary 锁定）。
        logger.exception("[semantic.service] collection failed: run=%s phase=%s", run_id, phase)
        repository.update_run(
            run_id,
            status="failed",
            finished_at=timeutil.now_iso(),
            error_json=json.dumps(
                {
                    "type": type(exc).__name__,
                    "phase": phase,
                    "detail": mask_sensitive(str(exc))[:500],
                    "reason": "semantic_collection_failed",
                },
                ensure_ascii=False,
            ),
        )
    finally:
        if collector is not None and hasattr(collector, "close"):
            try:
                collector.close()
            except Exception as exc:
                logger.warning("[semantic.service][warn] connector close failed: %s", type(exc).__name__)
        with _running_lock:
            _running_sources.pop(key, None)
        workspace_context.reset(token)


def get_run(run_id: str) -> dict | None:
    """Return one semantic run."""
    run = repository.get_run(run_id)
    if run and run.get("error_json"):
        try:
            run["diagnostics"] = json.loads(run["error_json"])
        except (TypeError, ValueError):
            pass
    return run


def _sync_vectors(workspace_id: str, source: dict, snapshot) -> dict:
    """publish 后同步 schema 向量；返回诊断，失败不影响快照发布。

    向量通道是召回增强而非采集主流程——失败（embed 端点挂了/FAISS 异常）只
    降级语义召回，run 照常 published（设计文档 §3 降级矩阵）。``sync``
    自身已按降级契约返回状态不抛，这里再兜一层 FAISS 层的意外异常。
    """
    try:
        status = vector_store.sync_workspace_vectors(workspace_id, str(source["source_id"]), snapshot,
                                                     enforce_generation=True)
    except Exception as exc:  # noqa: BLE001 —— 向量失败绝不阻断发布
        status = {"status": "failed", "reason": "vector_sync_failed", "error": type(exc).__name__}
    if status.get("status") != "ok":
        logger.warning("[semantic.service][warn] schema 向量同步未完成: %s", status)
    return status


def field_context(data: dict) -> dict:
    """Read published profiles for explicitly selected fields of an authorized source.

    Resolves names within the current snapshot; ambiguous table names fail rather
    than choosing a schema. Performs no business query, sampling or recollection.
    """
    source_id = str(data.get("source_id") or "")
    source = _require_current_source(source_id, str(data.get("db_ref") or ""))
    requested = data.get("tables")
    if not isinstance(requested, list) or len(requested) > 10:
        raise ValueError("tables must be a list of at most 10 selected tables")
    snapshot = repository.latest_published_snapshot(source_id)
    result = {
        "source_id": source_id,
        "source_type": source.get("source_type"),
        "semantic_versions": {"snapshots": []},
        "packs": {"schema_tables": []},
        "warnings": [],
    }
    if snapshot is None:
        result["warnings"].append("field_profiles_missing_snapshot")
        return result
    result["semantic_versions"]["snapshots"] = [{"source_id": source_id, "snapshot_id": snapshot.snapshot_id}]
    from dataswarm.knowledge.engine.access.ref_codec import table_identifier_parts
    from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

    selected = []
    remaining = 30
    for item in requested:
        if not isinstance(item, dict) or not isinstance(item.get("columns"), list):
            raise ValueError("selected table requires table and columns")
        parts = list(
            table_identifier_parts(
                str(item.get("table") or ""), sqlglot_dialect(str(source.get("source_type") or "duckdb"))
            )
        )
        tables = [
            t for t in snapshot.tables if t.status == "active" and (parts == [t.name] or parts == [t.database, t.name])
        ]
        if len(tables) != 1:
            raise ValueError("selected table is absent or ambiguous in published snapshot")
        table = tables[0]
        names = item["columns"]
        if not all(isinstance(name, str) for name in names):
            raise ValueError("column names must be strings")
        columns = [c for c in table.columns if c.status == "active" and c.name in names][:remaining]
        remaining -= len(columns)
        selected.append((table, columns))
    profiles = repository.read_field_profiles(
        source_id, snapshot.snapshot_id, [c.node_id for _, columns in selected for c in columns]
    )
    for table, columns in selected:
        result["packs"]["schema_tables"].append(
            {
                "source_id": source_id,
                "snapshot_id": snapshot.snapshot_id,
                "table_id": table.node_id,
                "table": table.name,
                "columns": [
                    {
                        "name": c.name,
                        "node_id": c.node_id,
                        "field_context": repository.field_context_of(profiles.get(c.node_id), snapshot.snapshot_id),
                    }
                    for c in columns
                ],
            }
        )
    return result


def vector_recall(source_id: str, query: str, limit: int = 20, *, db_ref: str = "") -> dict:
    """Recall schema vectors for an active source in the current workspace."""
    _require_current_source(source_id, db_ref)
    if not query:
        raise ValueError("q is required")
    workspace_id = workspace_context.current_workspace().workspace_id
    return vector_store.recall(workspace_id, source_id, query, limit=limit)


def value_matches(source_id: str, query: str, limit: int = 20, *, db_ref: str = "") -> dict:
    """Match value-dictionary entries for an active source in the current workspace."""
    _require_current_source(source_id, db_ref)
    if not query:
        raise ValueError("q is required")
    from ..glossary.recall import tokenize

    limit = max(1, min(int(limit), 50))
    matches: list[dict[str, str]] = []
    seen: set[str] = set()
    for token in [t for t in tokenize(query) if len(t) >= 2][:12]:
        for row in repository.recall_value_dict(source_id, token, limit=20):
            if row["value_id"] in seen:
                continue
            seen.add(row["value_id"])
            table, column = _table_and_column(row["column_id"])
            matches.append(
                {"value": row["value_text"], "table": table, "column": column, "match_type": row["match_type"]}
            )
    matches.sort(key=lambda m: (m["match_type"] != "exact", m["value"], m["table"], m["column"]))
    by_value: dict[str, list[str]] = {}
    for match in matches:
        if match["match_type"] == "exact":
            by_value.setdefault(match["value"], []).append(f"{match['table']}.{match['column']}")
    ambiguous = [
        {"value": value, "columns": sorted(set(columns))}
        for value, columns in by_value.items()
        if len(set(columns)) > 1
    ]
    return {"source_id": source_id, "values": matches[:limit], "ambiguous": ambiguous, "warnings": []}


def _table_and_column(column_id: str) -> tuple[str, str]:
    """``col:<type>:<source>:<schema>.<table>.<column>`` → (table, column)."""
    qualified = column_id.split(":", 3)[-1]
    table_part, _, column = qualified.rpartition(".")
    return table_part.rpartition(".")[2], column


def _require_current_source(source_id: str, db_ref: str = "") -> dict:
    """Reject missing, foreign, disabled or mismatched sources before reading projections."""
    if not source_id:
        raise ValueError("source_id is required")
    workspace_id = workspace_context.current_workspace().workspace_id
    source = _authorized_source(source_id, workspace_id)
    if not source or not source.get("enabled", True):
        raise PermissionError("source_not_available")
    if db_ref and not workspace_context.same_physical_ref(db_ref, str(source.get("db_ref") or "")):
        raise PermissionError("source_ref_mismatch")
    return source


def list_runs(source_id: str | None = None, limit: int = 50) -> list[dict]:
    """List recent semantic runs."""
    return repository.list_runs(source_id, limit)


def list_changes(source_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict]:
    """List detected physical changes."""
    return repository.list_change_events(source_id, status, limit)


def list_alerts(source_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict]:
    """List metric impact alerts."""
    return impact.list_alerts(source_id, status, limit)


def list_joins(
    source_id: str,
    *,
    status: str | None = None,
    level: str | None = None,
    join_overlay_rows: list[dict] | None = None,
) -> dict:
    """列出最新 published 快照的 join 边（含人工确认覆盖结果）。

    Args:
        source_id: 数据源 ID。
        status: 过滤 ``verified`` | ``candidate``；None 全量。
        level: 过滤证据等级 ``declared`` | ``lineage`` | ``inferred``；None 全量。
        join_overlay_rows: 人工确认覆盖行；``None`` 读活表（默认）。Release 固定版本的
            消费读传入发布时的 ``semantic_join_status`` 行——边来自当前快照（物理现实），
            确认状态固定在发布时。

    Returns:
        ``{"joins": [...], "snapshot_id": ...}``；源未采集时 joins 为空列表。
    """
    if not source_id:
        raise ValueError("source_id is required")
    snapshot = repository.latest_published_snapshot(source_id, join_overlay_rows=join_overlay_rows)
    if snapshot is None:
        return {"joins": [], "snapshot_id": None}
    rows = []
    for join in snapshot.joins:
        if status and join.status != status:
            continue
        if level and join.level != level:
            continue
        rows.append(
            {
                "join_node_id": join.node_id,
                "left_column_id": join.left_column_id,
                "right_column_id": join.right_column_id,
                "left_table_id": join.left_table_id,
                "right_table_id": join.right_table_id,
                "cardinality": join.cardinality,
                "confidence": join.confidence,
                "source": list(join.source),
                "level": join.level,
                "status": join.status,
                "usable_for_generation": join.status == "verified" and join.confidence >= 0.7,
            }
        )
    return {"joins": rows, "snapshot_id": snapshot.snapshot_id}


def confirm_join(
    join_node_id: str,
    source_id: str,
    status: str,
    confirmed_by: str,
    note: str = "",
) -> dict:
    """join 人工确认：verified（升声明级）/ rejected（读取时剔除）。

    快照不可变——确认写 ``dw_semantic_join_status`` 覆盖层，读取侧
    (:func:`repository.latest_published_snapshot`) 合并生效。

    Args:
        join_node_id: ``JoinPathMeta.node_id``。
        source_id: 数据源 ID。
        status: ``verified`` | ``rejected``。
        confirmed_by: 确认人标识。
        note: 备注说明。

    Returns:
        ``{"join": 落库行, "existed_in_snapshot": bool}``。

    Raises:
        ValueError: status 非法或 join 不在最新 published 快照内。
    """
    if not join_node_id or not source_id:
        raise ValueError("join_node_id 与 source_id 均必填")
    snapshot = repository.latest_published_snapshot(source_id)
    if snapshot is None:
        raise ValueError(f"source {source_id} 尚无 published 快照，无法确认 join")
    if not any(join.node_id == join_node_id for join in snapshot.joins):
        raise ValueError(f"join {join_node_id} 不在 {source_id} 最新快照内")
    row = repository.save_join_status(join_node_id, source_id, status, confirmed_by, note)
    return {"join": row, "existed_in_snapshot": True}


def search_graph(
    source_id: str,
    query: str = "",
    kind: str = "",
    schema: str = "",
    role: str = "",
    status: str = "active",
    limit: int = 100,
) -> list[dict]:
    """Search physical objects from the latest published graph snapshot."""
    if not source_id:
        raise ValueError("source_id is required")
    return repository.search_latest_objects(source_id, query, kind, schema, role, status, limit)


def extract_value_dict(
    db_ref: str, snapshot, *, collector=None, diagnostics: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Collect non-sensitive text values with explicit population scope.

    Args:
        db_ref: Runtime business connection reference; never persisted here.
        snapshot: Metadata snapshot whose table/column IDs own the values.
        collector: Current metadata adapter, reusing its connector and bounded sample.
        diagnostics: Optional output for status, population scope and per-column failures.

    Returns:
        Normalized value rows. Sampled sources contain observed values only;
        metadata-only sources return no rows and an explicit skipped reason.
    """
    from .adapters.connector import is_scalar_type

    status = diagnostics if diagnostics is not None else {}
    scope = getattr(snapshot, "scope", {})
    engine = str(getattr(collector, "engine", "") or scope.get("engine") or "")
    sampled = engine == "sampled"
    status.update(
        status="partial" if sampled else "ok",
        rows=0,
        population_scope="bounded_sample" if sampled else ("staged_files" if engine == "staged" else "source"),
        failures=[],
    )
    if engine == "schema_only":
        status.update(status="skipped", reason="metadata_only", population_scope="metadata_only")
        return []
    if not db_ref and collector is None:
        status.update(status="skipped", reason="connection_not_configured")
        return []
    try:
        max_distinct = int(
            os.environ.get("DATASWARM_VALUE_DICT_MAX_DISTINCT", "").strip() or VALUE_DICT_DEFAULT_MAX_DISTINCT
        )
    except ValueError:
        max_distinct = VALUE_DICT_DEFAULT_MAX_DISTINCT
    if max_distinct <= 0:
        status.update(status="skipped", reason="value_dictionary_disabled")
        return []
    # Connector query results are capped at 10,000 rows; reserve one overflow row.
    max_distinct = min(max_distinct, 9999, repository.VALUE_DICT_ROW_HARD_CAP)
    source_type = str(
        getattr(collector, "sql_source_type", "")
        or getattr(getattr(snapshot, "source", None), "source_type", "")
        or db_ref.partition(":")[0].split("+", 1)[0]
    )
    rows: list[dict[str, Any]] = []
    for table in snapshot.tables:
        if table.table_type.upper() == "VIEW":
            continue
        for column in table.columns:
            col_name = column.name.lower()
            if (
                column.is_sensitive
                or not col_name
                or _is_identifier_column(column.name.strip())
                or any(token in col_name for token in VALUE_DICT_EXCLUDE_COLUMN_TOKENS)
            ):
                continue
            if not is_scalar_type(source_type, column.data_type) or logical_type(source_type, column.data_type) != TEXT:
                continue
            try:
                values = _column_dictionary_values(db_ref, table, column, max_distinct, collector)
            except Exception as exc:
                status["failures"].append({"column_id": column.node_id, "error": type(exc).__name__})
                status["status"] = "partial"
                continue
            if any(not isinstance(value, str) for value in values):
                status["failures"].append(
                    {"column_id": column.node_id, "reason": "non_text_value", "error": "UnsupportedValueType"}
                )
                status["status"] = "partial"
                continue
            for raw_value in values:
                if len(rows) >= repository.VALUE_DICT_ROW_HARD_CAP:
                    status.update(status="partial", reason="row_limit", rows=len(rows))
                    return rows
                text = raw_value
                rows.append(
                    {
                        "column_id": column.node_id,
                        "table_id": table.node_id,
                        "value_text": text,
                        "value_norm": unicodedata.normalize("NFKC", text).strip().lower(),
                    }
                )
    status["rows"] = len(rows)
    if sampled:
        status["reason"] = "observed_values_only"
    return rows


def _column_dictionary_values(db_ref: str, table, column, max_distinct: int, collector) -> list[Any]:
    """Use one materialized sample or a bounded distinct result, never a fabricated schema."""
    if getattr(collector, "engine", "") == "sampled":
        sample = collector.sample_table(table)
        columns = sample.get("columns") or []
        if column.name not in columns:
            return []
        position = columns.index(column.name)
        observed = [row[position] for row in sample["rows"] if row[position] is not None]
        if any(not isinstance(value, str) for value in observed):
            return observed  # The shared output boundary records a column failure.
        values = list(dict.fromkeys(observed))
        return values if len(values) <= max_distinct else []
    if collector is not None and hasattr(collector, "qualified_table"):
        quoted = collector.quote_identifier(column.name)
        target = collector.qualified_table(table)
        alias = collector.quote_identifier("v")
        source_type = str(getattr(collector, "sql_source_type", "") or getattr(table, "source_type", ""))
        statement = f"SELECT DISTINCT {quoted} AS {alias} FROM {target} WHERE {quoted} IS NOT NULL"
        if source_type == "doris":
            # Doris aggregation queries must not acquire a LIMIT. Confirm a
            # bounded cardinality before fetching values; the snapshot already
            # records that these separate reads are not transactional.
            cardinality_result = collector.query(
                f"SELECT COUNT(DISTINCT {quoted}) AS {collector.quote_identifier('n')} FROM {target}",
                limit=1,
            )
            if cardinality_result.get("ok") is False:
                raise ValueError("value dictionary cardinality query failed")
            count_rows = cardinality_result.get("rows") or []
            distinct = int(count_rows[0][0] or 0) if count_rows and count_rows[0] else 0
            if not distinct or distinct > max_distinct:
                return []
        else:
            import sqlglot
            from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

            dialect = sqlglot_dialect(source_type)
            query_expression = sqlglot.parse_one(statement, read=dialect)
            if not isinstance(query_expression, sqlglot.exp.Select):
                raise ValueError("value dictionary query must be a SELECT")
            statement = query_expression.limit(max_distinct + 1).sql(dialect=dialect)
        result = collector.query(
            statement,
            limit=max_distinct + 1,
        )
        if result.get("ok") is False:
            raise ValueError("value dictionary query failed")
        values = [row[0] for row in result.get("rows") or [] if row and row[0] is not None]
        return [] if result.get("truncated") or len(values) > max_distinct else values

    source_type = getattr(table, "source_type", "") or db_ref.partition(":")[0].split("+", 1)[0]

    def quote(name: str) -> str:
        return quote_ident(source_type, name)

    target = ".".join(quote(part) for part in (table.database, table.name) if part)
    quoted = quote(column.name)
    # Preserve MySQL's bounded execution hint and legacy aggregation behavior.
    hint = "/*+ MAX_EXECUTION_TIME(30000) */ " if source_type == "mysql" else ""
    counted = db_connector.query_dict(
        db_ref, f"SELECT {hint}COUNT(DISTINCT {quoted}) AS {quote('n')} FROM {target}", limit=None
    )
    distinct = int(counted[0].get("n") or 0) if counted else 0
    if not distinct or distinct > max_distinct:
        return []
    statement = f"SELECT {hint}{quoted} AS {quote('v')} FROM {target} WHERE {quoted} IS NOT NULL GROUP BY {quoted}"
    if source_type == "mysql":
        statement += f" LIMIT {max_distinct}"
    value_rows = db_connector.query_dict(db_ref, statement, limit=None)
    return [item["v"] for item in value_rows if item.get("v") is not None]


def _validate_collection_size(previous, current) -> None:
    """Block incomplete catalogs; record large sampled visibility changes."""
    if not previous:
        return
    previous_count = len(previous.tables) + sum(len(table.columns) for table in previous.tables)
    current_count = len(current.tables) + sum(len(table.columns) for table in current.tables)
    if previous_count >= 20 and current_count < previous_count * 0.5:
        if (
            current.scope.get("engine") == "sampled"
            or current.scope.get("population_scope") == "bounded_sample"
            or current.scope.get("metadata_scope") == "sampled_schema"
        ):
            # Variable document samples cannot prove object deletion. The diff
            # records absence as an observation and suppresses destructive
            # changes, so this guard must not block that observation first.
            current.scope["collection_size_check"] = {
                "status": "observed",
                "reason": "sampled_visibility_drop",
                "previous_objects": previous_count,
                "current_objects": current_count,
            }
            return
        raise RuntimeError(f"collection object count dropped from {previous_count} to {current_count}; publish blocked")
