# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Authorized business reads shared by HTTP, NL2SQL and analysis workers.

Metadata database bootstrap and writes deliberately stay outside this service.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from dataswarm.knowledge.engine.access.dialect_registry import profile_for, quote_ident, sqlglot_dialect
from dataswarm.knowledge.engine.access.ref_codec import table_identifier_parts
from dataswarm.knowledge.engine.access.sql_dialect_ops import bounded_sql, dataset_identifier
from dataswarm.knowledge.engine.common import workspace_context

from ..access.connectors.base import SqlQueryable
from ..access.connectors.errors import CapabilityUnsupportedError, QueryValidationError, SourceNotFoundError
from ..access.connectors.manager import ConnectorManager
from . import credentials, registry, store


@dataclass(frozen=True)
class ResolvedSource:
    """Private request-local source; only public_context may cross the API boundary."""

    workspace_id: str
    row: dict[str, Any]

    def manager(self) -> ConnectorManager:
        """Build a manager over this exact authorized row, without a global lookup."""
        return ConnectorManager(lambda sid: self.row if sid == self.row["source_id"] else None)

    def public_context(self) -> dict:
        """Return capability and SQL metadata without connection configuration."""
        definition = self.manager().source(self.row["source_id"])
        declaration = registry.get_source_type(definition.source_type)
        if definition.engine != declaration.engine:
            raise QueryValidationError("source engine differs from its registered type")
        dialect = None if definition.engine == "schema_only" else sqlglot_dialect(definition.source_type)
        target = definition.config.get("dialect") if definition.engine == "schema_only" else dialect
        target = sqlglot_dialect(target) if target else None
        profile = profile_for(target) if target else None
        return {
            "source_id": definition.source_id, "source_type": definition.source_type,
            "engine": definition.engine, "sql_dialect": dialect, "target_sql_dialect": target,
            "config_version": definition.config_version,
            "credential_ref": definition.credential_ref,
            "credential_version": definition.credential_version,
            "database": str(definition.config.get("database") or ""),
            "capabilities": {"catalog": True, "schema": True,
                             "query": "sql_query" in declaration.capabilities, "sql_generation": bool(target)},
            "identifier_quote": profile.ident_quote if profile else None,
            "identifier_quote_close": profile.quote_close if profile else None,
        }


def _same_ref(first: str, second: str) -> bool:
    if not workspace_context.same_physical_ref(first, second):
        return False
    # A worksheet is part of a file source's identity even on older workspace normalizers.
    if first.startswith("duckdb://") and second.startswith("duckdb://"):
        from dataswarm.knowledge.engine.access.db_connector import parse_db_ref

        return parse_db_ref(first).get("sheet", "") == parse_db_ref(second).get("sheet", "")
    return True


def _workspace_source_hint(workspace_id: str | None) -> str:
    """错误消息附带的可用源清单（多源发现的唯一入口，截断防上下文膨胀）。"""
    try:
        rows = store.list_sources_readonly(workspace_id=workspace_id or None)
    except Exception:  # noqa: BLE001 —— 提示信息失败不影响主错误
        return ""
    names = [str(item.get("source_id") or "") for item in rows if item.get("source_id")]
    if not names:
        return ""
    shown = ", ".join(names[:8]) + ("…" if len(names) > 8 else "")
    return f"; available sources: {shown}"


def resolve_source(source_id: str = "", db_ref: str = "", workspace_id: str | None = None) -> ResolvedSource:
    """Resolve only an active source owned by the selected workspace."""
    if not source_id:
        if db_ref:
            # db-ref 不是选源通道：把常见误用（db_ref 填了 source_id / 文件路径）指出来
            raise QueryValidationError(
                "source_id is required for business access; db_ref is not a source selector — "
                "pass the registered source_id instead")
        raise QueryValidationError(
            "source_id is required for business access"
            + _workspace_source_hint(workspace_id or workspace_context.selected_workspace_id()))
    active_id = workspace_context.selected_workspace_id()
    if workspace_id and active_id and workspace_id != active_id:
        raise workspace_context.WorkspaceContextError("WORKSPACE_CONTEXT_CONFLICT")
    context = workspace_context.resolve(workspace_id) if workspace_id else workspace_context.current_workspace()
    local = store.list_sources_readonly(workspace_id=context.workspace_id or None)
    row = next((item for item in local if item["source_id"] == source_id
                and item.get("workspace_id") == context.workspace_id), None)
    if row is None:
        if any(item.get("source_id") == source_id for item in local):
            raise SourceNotFoundError(
                f"source {source_id!r} belongs to another workspace"
                + _workspace_source_hint(context.workspace_id or None))
        raise SourceNotFoundError(
            f"source {source_id!r} is not registered in this workspace"
            + _workspace_source_hint(context.workspace_id or None))
    if db_ref and not _same_ref(db_ref, row.get("db_ref", "")):
        raise QueryValidationError("source_id and db_ref refer to different sources")
    declaration = registry.get_source_type(row["source_type"])
    if not declaration.released:
        raise CapabilityUnsupportedError("source type is not released")
    resolved = ResolvedSource(context.workspace_id, row)
    resolved.manager().source(row["source_id"])  # Validate enabled before any connector I/O.
    return resolved


def _catalog(connector, environment: dict) -> dict:
    raw = connector.catalog()
    datasets = raw.get("datasets")
    if datasets is None:
        datasets = [{**table, "schema": group.get("name")}
                    for group in raw.get("schemas", []) for table in group.get("tables", [])]
    dialect = environment["sql_dialect"] or environment["target_sql_dialect"]
    entries = []
    for item in datasets:
        identifier = dataset_identifier(item["name"], item.get("schema"), dialect) if dialect else item["name"]
        entries.append({**item, "dataset": item["name"], "sql_schema": item.get("schema"),
                        "sql_identifier": identifier})
    return {**raw, "datasets": entries, "complete": True, "has_more": False}


def _schema(connector, environment: dict, table: str, schema_name: str | None = None,
            entries: list[dict] | None = None) -> dict:
    entries = entries if entries is not None else _catalog(connector, environment)["datasets"]
    matches = [item for item in entries if (table == item["sql_identifier"] and (
        schema_name is None or schema_name == item["sql_schema"])) or (
        table == item["dataset"] and (schema_name is None or schema_name == item["sql_schema"]))]
    if not matches and schema_name is None:
        dialect = environment["sql_dialect"] or environment["target_sql_dialect"]
        try:
            parts = table_identifier_parts(table, dialect, max_parts=3)
        except (ValueError, TypeError):
            parts = []
        # A leading catalog or database is not matched: the catalog only lists what the connection reaches.
        matches = [item for item in entries if parts[-2:] == (
            [item["sql_schema"], item["dataset"]] if len(parts) > 1 else [item["dataset"]])]
    if len(matches) != 1:
        raise QueryValidationError("dataset is absent or ambiguous; use a catalog sql_identifier")
    item = matches[0]
    result = connector.schema(item["dataset"], schema_name=item["sql_schema"])
    return {**result, "resolved_table": item["sql_identifier"], "table": item["sql_identifier"],
            "sql_identifier": item["sql_identifier"], "dataset": item["dataset"], "sql_schema": item["sql_schema"]}


def _redacted_detail(exc: Exception, resolved: ResolvedSource) -> str:
    detail = str(exc)
    secrets = [
        str(resolved.row.get("config", {}).get(key) or "")
        for key in registry.get_source_type(resolved.row["source_type"]).secret_keys()
    ]
    try:
        credential = credentials.resolve_source_credential(resolved.row)
        secrets.extend(str(value) for value in credential.values.values())
    except Exception:  # noqa: BLE001, S110 - Provider 不可用时仍按已存配置脱敏，不掩盖原始错误
        pass
    for value in secrets:
        if value:
            detail = detail.replace(value, "[redacted]")
    return re.sub(r"[A-Za-z][\w+.-]*://[^\s)]+", "[connection]", detail)[:1500]


def _data_scope(result: dict, environment: dict) -> dict:
    reasons = [name for name in ("sample_truncated", "materialize_truncated") if result.get(name)]
    engine = environment["engine"]
    existing = result.get("data_scope") or {}
    return {**existing,
            "population": existing.get("population") or {
                "sampled": "bounded_materialization", "staged": "staged_files"}.get(engine, "source"),
            "complete": False if reasons else existing.get(
                "complete", None if engine in {"sampled", "staged"} else True),
            "reasons": list(dict.fromkeys([*existing.get("reasons", []), *reasons])),
            "limits": {**existing.get("limits", {}), **{key: result[key] for key in (
                "sample_limit", "materialize_limit") if key in result}}}


def read(body: dict) -> dict:
    """Execute one business read action; all transports use this exact implementation."""
    resolved = resolve_source(str(body.get("source_id") or ""), str(body.get("db_ref") or ""), body.get("workspace_id"))
    try:
        return _read(resolved, body)
    except (CapabilityUnsupportedError, QueryValidationError):
        raise
    except Exception as exc:
        from ..access.connectors.errors import ConnectorError

        if isinstance(exc, ConnectorError):
            raise type(exc)(_redacted_detail(exc, resolved)) from None
        # Preserve budget and lifecycle control exceptions for the caller.
        if type(exc).__module__.startswith("sqlalchemy"):
            raise ConnectorError(_redacted_detail(exc, resolved)) from None
        raise


def _read(resolved: ResolvedSource, body: dict) -> dict:
    environment = resolved.public_context()
    operation = body.get("operation", "query")
    if operation == "context":
        return {"ok": True, **environment}
    if operation == "validate":
        from ..access.connectors.sql_guard import validate_read_only_sql

        dialect = environment["sql_dialect"] or environment["target_sql_dialect"]
        if not dialect:
            raise CapabilityUnsupportedError("select a target SQL dialect before generating SQL")
        validate_read_only_sql(str(body.get("sql") or ""), source_type=dialect)
        return {"ok": True, **environment, "status": "STATIC_ONLY", "executed": False}
    with resolved.manager().get(environment["source_id"]) as connector:
        if operation == "catalog":
            return {"ok": True, **environment, **_catalog(connector, environment)}
        if operation in {"schema", "schema-columns"}:
            if operation == "schema":
                result = _schema(connector, environment, str(body.get("dataset") or body.get("table") or ""),
                                 body.get("schema"))
            else:
                batch = getattr(connector, "batch_stats", None)
                if batch:
                    stats = batch(include_counts=False)
                    result = {"tables": [{"table": name, "sql_identifier": name, **item}
                                         for name, item in stats.items()], "complete": True, "has_more": False}
                else:
                    entries = _catalog(connector, environment)["datasets"]
                    result = {"tables": [_schema(connector, environment, item["sql_identifier"], entries=entries)
                                          for item in entries],
                              "complete": True, "has_more": False}
            return {"ok": True, **environment, **result}
        if not isinstance(connector, SqlQueryable):
            raise CapabilityUnsupportedError("this source provides structure only; no data query is available")
        limit = int(body.get("limit") or 10_000)
        limit = 10_000 if limit <= 0 else min(limit, 10_000)
        sql = str(body.get("sql") or "")
        if operation in {"values", "count"}:
            metadata = _schema(connector, environment, str(body.get("dataset") or body.get("table") or ""))
            table = metadata["sql_identifier"]
            if operation == "count":
                sql = f"SELECT COUNT(*) AS n FROM {table}"
            else:
                names = list(body.get("columns") or [])
                if not names or not set(names) <= {c["name"] for c in metadata["columns"]}:
                    raise QueryValidationError("values requires existing catalog columns")
                columns = ", ".join(quote_ident(environment["sql_dialect"], name) for name in names)
                sql = bounded_sql(f"SELECT DISTINCT {columns} FROM {table}", min(limit, 1000), environment["sql_dialect"])
        if operation == "preflight":
            from ..access.connectors.sql_guard import validate_read_only_sql

            validate_read_only_sql(sql, source_type=environment["sql_dialect"])
            import sqlglot
            from sqlglot import exp

            if not isinstance(sqlglot.parse_one(sql, read=environment["sql_dialect"]), exp.Query):
                raise QueryValidationError("preflight requires a read-only query")
            method = getattr(connector, "preflight", None)
            result = method(sql) if method else {"ok": True, "status": "SKIPPED", "reason": "execution plan unavailable"}
            return {**environment, **result}
        if operation not in {"query", "values", "count", "preview"}:
            raise QueryValidationError("unknown business read operation")
        if operation == "preview":
            metadata = _schema(connector, environment, str(body.get("dataset") or ""))
            sql = f"SELECT * FROM {metadata['sql_identifier']}"
        from dataswarm.knowledge.engine.access.sql_accounting import consume_sql

        consume_sql()
        result = connector.query(sql, params=body.get("params"), limit=limit)
        return {**result, **environment, "data_scope": _data_scope(result, environment)}
