# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve OSSIE declarations once for both SQL dialects and physical bindings."""
from __future__ import annotations

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.access.dialect_registry import UnknownDialectError, sqlglot_dialect

from ..access.connectors.errors import ConnectorError
from ..datasource import access, store as source_store
from .errors import QueryPlanError
from .ossie import OssieModel


def resolve_import_sources(
    model: OssieModel, workspace_id: str, *, source_id: str = "",
    source_bindings: dict[str, str] | None = None, target_db_type: str = "",
) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """Resolve per-dataset source identity, private connection ref and SQL dialect.

    Explicit mappings override portable declarations. Otherwise dataset source_id
    inherits the model source_id; legacy aliases match an exact ID or unique name.
    Missing or ambiguous declarations fail before metric rows are written.
    """
    if source_bindings is not None and (
        not isinstance(source_bindings, dict)
        or any(not isinstance(k, str) or not isinstance(v, str) or not v.strip()
               for k, v in source_bindings.items())
    ):
        raise QueryPlanError("source_bindings 必须为逻辑源到 source_id 的映射")
    mappings = source_bindings or {}
    root_id = str(model.extension.get("source_id") or "").strip()
    declarations = {
        ds.name: str(ds.extension.get("source_id") or root_id or ds.datasource_alias).strip()
        for ds in model.datasets
    }
    if source_id and len(set(declarations.values())) > 1:
        raise QueryPlanError("多源模型请使用 source_bindings 逐源映射，不能整体覆盖 source_id")
    if set(mappings) - set(declarations.values()):
        raise QueryPlanError("source_bindings 包含模型未声明的逻辑源")
    rows = source_store.list_sources_readonly(workspace_id=workspace_id)
    bindings: dict[str, tuple[str, str]] = {}
    dialects: dict[str, str] = {}
    resolved: dict[str, access.ResolvedSource] = {}
    for dataset in model.datasets:
        declaration = declarations[dataset.name]
        selected = mappings.get(declaration) or source_id
        declared_id = str(dataset.extension.get("source_id") or root_id).strip()
        if not selected:
            if declared_id:
                selected = declared_id
            else:
                exact = [r for r in rows if r["source_id"] == declaration]
                matches = exact or [r for r in rows if r.get("name") == declaration]
                if not declaration or len(matches) != 1:
                    raise QueryPlanError(
                        f"数据集 {dataset.name} 的源 {declaration!r} 缺失或不唯一，请提供源映射")
                selected = matches[0]["source_id"]
        try:
            if selected not in resolved:
                resolved[selected] = access.resolve_source(selected, workspace_id=workspace_id)
            source = resolved[selected]
            environment = source.public_context()
        except (ConnectorError, workspace_context.WorkspaceContextError) as exc:
            raise QueryPlanError(f"数据集 {dataset.name} 的源 {selected!r} 在当前工作空间不可用") from exc
        dialect = environment["sql_dialect"] or environment["target_sql_dialect"]
        if not dialect:
            raise QueryPlanError(f"数据集 {dataset.name} 的源不支持 SQL 方言")
        for requested in (target_db_type, str(model.extension.get("target_db_type") or "")):
            if not requested:
                continue
            try:
                requested_dialect = sqlglot_dialect(requested)
            except UnknownDialectError as exc:
                raise QueryPlanError(f"未知的导入方言 {requested!r}") from exc
            if requested_dialect != dialect:
                raise QueryPlanError(f"数据集 {dataset.name} 的声明方言 {requested!r} 与源方言 {dialect!r} 不一致")
        bindings[dataset.name] = (selected, source.row["db_ref"])
        dialects[dataset.name] = str(dialect)
    return bindings, dialects
