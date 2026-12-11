# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis/explore.py —— L3 探索工具：probe_values / check_join。

探索只能补**物理信息**（表、列、join、取值）——缺业务口径（定义）时模型
只能 clarify，不能靠探查数据自行认定口径（这条边界在编排指令层，不在代码）。

- ``probe_values``：受限的只读 DISTINCT / LIKE 小查询，确认过滤取值；
  敏感列禁用（快照 is_sensitive 判定，403）；
- ``check_join``：校验候选 join——两端类型匹配（快照），预算内可选抽样
  包含率；结果按证据等级记录，未经人工确认的一律推断级。
"""

from __future__ import annotations

from typing import Any

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.access.dialect_registry import quote_ident
from dataswarm.knowledge.engine.access.ref_codec import table_identifier_parts

from ..metrics import semantic_link
from ..sql import service as sql_service

PROBE_MAX_LIMIT = 100
JOIN_SAMPLE_LIMIT = 1000

# check_join 结果的证据等级（未经人工确认一律推断级）
JOIN_EVIDENCE_INFERRED = "inferred"


def probe_request(body: dict[str, Any]) -> dict[str, Any]:
    """probe_values（probe 端点入口）。

    Args:
        body: ``{"source_id", "table", "column", "like"?, "limit"?≤100}``。

    Returns:
        ``{"values": [...], "column", "table"}``。

    Raises:
        ValueError: 参数缺失 / 表列不在快照。
        PermissionError: 敏感列禁用（403）。
    """
    source_id = str(body.get("source_id") or "")
    table_name = str(body.get("table") or "")
    column_name = str(body.get("column") or "")
    like = str(body.get("like") or "").strip()
    limit = max(1, min(int(body.get("limit") or 20), PROBE_MAX_LIMIT))
    if not (source_id and table_name and column_name):
        raise ValueError("source_id/table/column 均必填")

    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    warnings: list[str] = []
    _refs, snapshots = semantic_link.current_snapshots(warnings)
    resolved = _resolve_column(snapshots, source_id, table_name, column_name)
    column = resolved[2] if resolved else None
    if column is None:
        raise ValueError(f"表列 {table_name}.{column_name} 不在当前 published 快照内——先经 describe_table 确认对象存在")
    if column.is_sensitive:
        raise PermissionError(f"列 {table_name}.{column_name} 为敏感列，禁止取值探查")

    # 标识符引号按快照列的 source_type 选方言：源侧护栏用同方言解析
    # （sql_guard），文件/采样源已由 registry 归一到 duckdb。硬编码反引号
    # 会让 duckdb/postgres 方言的源在护栏解析阶段直接报 SQL parse error。
    snapshot, table, column = resolved
    column_name = column.name
    dialect = _query_dialect(table, column)
    table_ref = _table_sql(snapshot, table, dialect)
    column_ref = quote_ident(dialect, column_name)
    value_alias = quote_ident(dialect, "value")
    cnt_alias = quote_ident(dialect, "cnt")
    # CAST affects only the predicate; SELECT/GROUP BY preserve source types.
    cast_ref = f"CAST({column_ref} AS {_cast_text_type(dialect)})"
    predicate = f"{cast_ref} LIKE '%{_escape_like(like, dialect)}%' ESCAPE '!'" if like else f"{column_ref} IS NOT NULL"
    sql = (
        f"SELECT {column_ref} AS {value_alias}, COUNT(*) AS {cnt_alias} "
        f"FROM {table_ref} WHERE {predicate} "
        f"GROUP BY {column_ref} ORDER BY {cnt_alias} DESC LIMIT {limit}"
    )
    from dataswarm.knowledge.engine.access.sql_dialect_ops import bounded_sql

    sql = bounded_sql(sql, limit, dialect)
    result = sql_service.run_sql(None, sql, limit=limit, workspace_id=workspace_id, source_id=source_id)
    if not result.get("ok"):
        raise RuntimeError(f"probe 查询失败: {result.get('error') or 'unknown'}")
    columns = [str(c) for c in result.get("columns") or []]
    values: list[str] = []
    for row in result.get("rows") or ():
        value = _row_get(row, columns, "value")
        if value is not None:
            values.append(str(value))
    return {
        "values": values,
        "column": column_name,
        "table": table_name,
        "truncated": bool(result.get("truncated")) or len(values) >= limit,
    }


def check_join_request(body: dict[str, Any]) -> dict[str, Any]:
    """check_join（check-join 端点入口）。

    Args:
        body: ``{"source_id", "left": {"table", "column"},
        "right": {"table", "column"}, "sample"?}``。

    Returns:
        ``{"type_match", "evidence_level", "inclusion_ratio"?, "status",
        "temp_scope_fragment", "left", "right"}``——``temp_scope_fragment``
        供模型并进临时 scope（含两端表列与 join 声明）。
    """
    source_id = str(body.get("source_id") or "")
    left = body.get("left") or {}
    right = body.get("right") or {}
    if not isinstance(left, dict) or not isinstance(right, dict):
        raise ValueError("left/right 必须是对象")
    left_table, left_column = str(left.get("table") or ""), str(left.get("column") or "")
    right_table, right_column = str(right.get("table") or ""), str(right.get("column") or "")
    sample = bool(body.get("sample"))
    if not (source_id and left_table and left_column and right_table and right_column):
        raise ValueError("source_id 与 left/right 的 table/column 均必填")

    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    warnings: list[str] = []
    _refs, snapshots = semantic_link.current_snapshots(warnings)
    left_resolved = _resolve_column(snapshots, source_id, left_table, left_column)
    right_resolved = _resolve_column(snapshots, source_id, right_table, right_column)
    if left_resolved is None or right_resolved is None:
        raise ValueError("join 两端表列必须在当前 published 快照内（先 describe_table 确认）")
    left_snapshot, left_object, left_meta = left_resolved
    right_snapshot, right_object, right_meta = right_resolved
    left_column, right_column = left_meta.name, right_meta.name
    if left_meta.is_sensitive or right_meta.is_sensitive:
        raise PermissionError("敏感列禁止 join 校验")

    type_match = _same_type_family(left_meta.data_type, right_meta.data_type)

    inclusion_ratio: float | None = None
    if sample and type_match:
        inclusion_ratio = _sample_inclusion(
            workspace_id,
            source_id,
            left_table,
            left_column,
            right_table,
            right_column,
            dialect=_query_dialect(left_object, left_meta),
            left_table_sql=_table_sql(left_snapshot, left_object, _query_dialect(left_object, left_meta)),
            right_table_sql=_table_sql(right_snapshot, right_object, _query_dialect(right_object, right_meta)),
        )

    status = "compatible" if type_match else "type_mismatch"
    return {
        "type_match": type_match,
        "left_type": left_meta.data_type,
        "right_type": right_meta.data_type,
        "inclusion_ratio": inclusion_ratio,
        "evidence_level": JOIN_EVIDENCE_INFERRED,  # 未确认一律推断级
        "status": status,
        "left": {"table": left_table, "column": left_column},
        "right": {"table": right_table, "column": right_column},
        "temp_scope_fragment": {
            "tables": {left_table: [left_column], right_table: [right_column]},
            "joins": [
                {
                    "left": f"{left_table}.{left_column}",
                    "right": f"{right_table}.{right_column}",
                    "level": JOIN_EVIDENCE_INFERRED,
                    "status": "candidate",
                }
            ],
        },
    }


# ==========================================================================
# 内部
# ==========================================================================


def _query_dialect(table, column) -> str:
    from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

    if getattr(table, "engine", "") in {"duckdb", "sampled", "staged"}:
        return "duckdb"
    source_type = str(getattr(column, "source_type", "") or "duckdb")
    return sqlglot_dialect(source_type)


def _table_sql(snapshot, table, dialect: str) -> str:
    # Connector snapshots preserve the executable namespace separately from
    # the display database (notably file and sampled sources).
    scope = getattr(snapshot, "scope", {}) or {}
    node_id = getattr(table, "node_id", "")
    datasets, mappings = scope.get("datasets") or {}, scope.get("schema_mapping") or {}
    if not isinstance(datasets, dict) or not isinstance(mappings, dict):
        raise ValueError("采集元数据 datasets/schema_mapping 必须是对象，请重新采集数据源")
    dataset, mapping = datasets.get(node_id), mappings.get(node_id)
    profile_only = (isinstance(dataset, dict) and bool(dataset)
                    and all(key.startswith("profile_") for key in dataset)
                    and getattr(getattr(snapshot, "source", None), "source_type", "") == "mysql")
    if isinstance(dataset, dict) and "dataset" not in dataset and not profile_only:
        raise ValueError("采集元数据缺少有效 dataset 名称，请重新采集数据源")
    if dataset is not None and (not isinstance(dataset, dict) or "dataset" in dataset):
        if (
            not isinstance(dataset, dict)
            or not isinstance(dataset.get("dataset"), str)
            or not dataset["dataset"].strip()
        ):
            raise ValueError("采集元数据缺少有效 dataset 名称，请重新采集数据源")
        name, schema = dataset["dataset"], dataset.get("sql_schema")
    elif mapping is not None:
        if not isinstance(mapping, dict):
            raise ValueError("采集元数据 schema_mapping 无效，请重新采集数据源")
        name, schema = table.name, mapping.get("sql_schema")
    else:
        name = table.name
        schema = getattr(table, "database", "")
        if getattr(table, "engine", "") in {"sampled", "staged"}:
            schema = ""
    if schema is not None and not isinstance(schema, str):
        raise ValueError("采集元数据 sql_schema 必须是字符串，请重新采集数据源")
    return ".".join(quote_ident(dialect, part) for part in ([schema, name] if schema else [name]))


def _resolve_column(snapshots: dict[str, Any], source_id: str, table_name: str, column_name: str):
    """Resolve one physical object; bare names never choose between schemas."""
    matches = []
    for snapshot in snapshots.values():
        if source_id and snapshot.source.source_id != source_id:
            continue
        for table in snapshot.tables:
            if getattr(table, "status", "active") != "active":
                continue
            if table_name != getattr(table, "node_id", None):
                dialect = _query_dialect(table, table.columns[0]) if table.columns else "duckdb"
                # Literal dataset names can contain dots. Prefer that exact
                # name; otherwise parse quoted schema/table components.
                if table.name.casefold() != table_name.casefold():
                    try:
                        parts = table_identifier_parts(table_name, dialect)
                    except ValueError:
                        continue
                    expected = [getattr(table, "database", ""), table.name] if len(parts) == 2 else [table.name]
                    if [part.casefold() for part in parts] != [part.casefold() for part in expected]:
                        continue
            for column in table.columns:
                if column.name.lower() == column_name.lower() and column.status == "active":
                    matches.append((snapshot, table, column))
    if len(matches) > 1:
        raise ValueError(f"表名 {table_name} 在多个 schema 中存在；请使用 schema.table 或 table node_id")
    return matches[0] if matches else None


def _find_column(snapshots: dict[str, Any], source_id: str, table_name: str, column_name: str):
    resolved = _resolve_column(snapshots, source_id, table_name, column_name)
    return resolved[2] if resolved else None


def _same_type_family(left: str, right: str) -> bool:
    """基础类型族匹配（int/string/datetime/其他精确匹配）。"""

    def family(data_type: str) -> str:
        lowered = str(data_type or "").lower()
        if any(t in lowered for t in ("int", "serial")):
            return "int"
        if any(t in lowered for t in ("char", "text", "enum", "set")):
            return "string"
        if any(t in lowered for t in ("date", "time", "year")):
            return "datetime"
        return lowered

    return family(left) == family(right)


def _sample_inclusion(
    workspace_id: str,
    source_id: str,
    left_table: str,
    left_column: str,
    right_table: str,
    right_column: str,
    dialect: str = "duckdb",
    *,
    left_table_sql: str | None = None,
    right_table_sql: str | None = None,
) -> float | None:
    """抽样包含率：左列 DISTINCT 样本中出现在右列的比例（budget 内 best-effort）。

    ``dialect`` 为源侧方言（快照 ColumnMeta.source_type），标识符引号随之
    选择，与 SQL 护栏的解析方言保持一致。
    """
    left, right = quote_ident(dialect, left_column), quote_ident(dialect, right_column)
    total_alias, hit_alias = quote_ident(dialect, "total"), quote_ident(dialect, "hit")
    sql = (
        f"SELECT COUNT(*) AS {total_alias}, "
        f"SUM(CASE WHEN ({left} IN (SELECT {right} FROM {right_table_sql or quote_ident(dialect, right_table)} "
        f"WHERE {right} IS NOT NULL LIMIT {JOIN_SAMPLE_LIMIT})) THEN 1 ELSE 0 END) AS {hit_alias} "
        f"FROM (SELECT DISTINCT {left} FROM {left_table_sql or quote_ident(dialect, left_table)} "
        f"WHERE {left} IS NOT NULL LIMIT {JOIN_SAMPLE_LIMIT}) AS {quote_ident(dialect, 'probe_left')}"
    )
    import sqlglot

    # The helper SQL above uses a common LIMIT AST; render each nested bound as T-SQL TOP when needed.
    sql = sqlglot.parse_one(sql, read=dialect).sql(dialect=dialect)
    result = sql_service.run_sql(None, sql, limit=10, workspace_id=workspace_id, source_id=source_id)
    if not result.get("ok") or not result.get("rows"):
        return None
    columns = [str(c) for c in result.get("columns") or []]
    row = result["rows"][0]
    total = int(_row_get(row, columns, "total") or 0)
    hit = int(_row_get(row, columns, "hit") or 0)
    return round(hit / total, 4) if total else None


def _escape_like(value: str, dialect: str = "duckdb") -> str:
    """以 ! 为显式 ESCAPE 转义 %/_/!，按方言处理字符串中的反斜杠。

    值最终拼进单引号字符串字面量——未转义的 ``'`` 可闭合字面量注入 SQL
    （G.EDV.06），必须一并转成 ``''``。
    """
    if dialect in {"mysql", "doris", "starrocks"}:
        value = value.replace("\\", "\\\\")
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_").replace("'", "''")


# CAST 文本目标类型按方言：MySQL 族 CAST 不认 VARCHAR（用 CHAR）；T-SQL 裸
# VARCHAR 隐含 varchar(30) 会静默截断；其余（duckdb/sqlite/postgres/doris/
# starrocks）CAST AS VARCHAR 合法。
_CAST_TEXT_BY_DIALECT = {
    "mysql": "CHAR",
    "tsql": "NVARCHAR(4000)",
}


def _cast_text_type(dialect: str) -> str:
    """probe LIKE 谓词里把非文本列 CAST 成文本所用的类型名（按方言）。"""
    return _CAST_TEXT_BY_DIALECT.get(dialect, "VARCHAR")


def _row_get(row: Any, columns: list[str], key: str) -> Any:
    """run_sql 行取列：list 行按 ``columns`` 位置序取值（db_connector.query 与
    source connector 两条路径均返回 list 行）；dict 行直取。列缺席返回 None。
    """
    if isinstance(row, dict):
        return row.get(key)
    if key in columns:
        return row[columns.index(key)]
    return None
