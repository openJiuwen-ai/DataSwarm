# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""NL2SQL transport over the shared authorized business-read API."""

import json
import os
import sys
from pathlib import Path

# dw_client 委托层（_dw_common/scripts，方案批次 2：连接层已上收服务端）
_DW_COMMON_DIR = (Path(__file__).resolve().parent.parent.parent
                  / "_dw_common" / "scripts")
if str(_DW_COMMON_DIR) not in sys.path:
    sys.path.insert(0, str(_DW_COMMON_DIR))
import dw_client as db_connector  # type: ignore  # noqa: E402
from dw_error_classify import classify_error, SUGGESTIONS  # type: ignore  # noqa: E402,F401 —— 唯一真相源（方言收敛批次 2-G7）


def emit(result: dict) -> None:
    print(json.dumps(result, ensure_ascii=True, default=str))


def failure(kind: str, why: str, *, stage: str = "", retry: bool = False) -> dict:
    """nl2sql 统一失败信封：``{"ok": false, "error": {kind, stage, why, hint, retry}}``。

    kind 沿用 dw_error_classify 的分类值；hint 取其 SUGGESTIONS（无对应项则为空串）。
    stage 为空时不输出（元数据类脚本失败无阶段归因）。
    """
    error = {"kind": kind, "why": why, "hint": SUGGESTIONS.get(kind, ""), "retry": retry}
    if stage:
        error["stage"] = stage
    return {"ok": False, "error": error}


def emit_error(kind: str, why: str) -> None:
    """失败信封写 stderr 并以退出码 1 结束（元数据类脚本的硬失败出口）。"""
    print(json.dumps(failure(kind, why), ensure_ascii=True), file=sys.stderr)
    sys.exit(1)


def source_id() -> str:
    """Return the source explicitly selected for this NL2SQL invocation."""
    selected = os.environ.get("JIUWENSWARM_SOURCE_ID", "").strip()
    if not selected:
        raise ValueError(
            "source_id is required for business access — pass --source-id "
            "(list sources with: dwcli datasource current)")
    return selected


def add_selection_args(parser) -> None:
    """注册多源选源参数（族 A 修复：显式选源通道，--source-id/--workspace-id）。"""
    parser.add_argument("--source-id", default=None,
                        help="目标数据源 source_id（多源 workspace 必传；"
                             "可用源见 `dwcli datasource current` 的 sources 字段）")
    parser.add_argument("--workspace-id", default=None,
                        help="工作空间 ID（多工作空间下必传）")


def apply_selection_args(args) -> None:
    """把显式参数落进 env 解析链（skill 脚本统一经 env 取选源/工作空间）。"""
    value = getattr(args, "source_id", None)
    if value:
        os.environ["JIUWENSWARM_SOURCE_ID"] = str(value)
    value = getattr(args, "workspace_id", None)
    if value:
        os.environ["JIUWENSWARM_WORKSPACE_ID"] = str(value)


def query(sql: str, limit: int = 10000) -> dict:
    """只读查询，委托 db_connector.query。返回 {row_count, columns, rows, ...}。

    不支持 params——dwcli 无 params 通道，SQL 须字面拼（同 dw_client.query 契约）。
    """
    return db_connector.business_read("query", source_id=source_id(), sql=sql, limit=limit)


def query_dict(sql: str, limit: int = 10000) -> list[dict]:
    """只读查询，返回 list[dict]（列名: 值）。不支持 params（同 query）。"""
    result = query(sql, limit=limit)
    return [dict(zip(result["columns"], row)) for row in result["rows"]]


def tables() -> dict:
    payload = db_connector.business_read("catalog", source_id=source_id())
    names = [item["sql_identifier"] for item in payload["datasets"]]
    return {**payload, "tables": names, "table_count": len(names)}


def schema(table: str) -> dict:
    return db_connector.business_read("schema", source_id=source_id(), dataset=table)


def schema_columns() -> dict:
    """Batch catalog columns through the metadata API."""
    return db_connector.business_read("schema-columns", source_id=source_id())


def execution_context() -> dict:
    """Get the server's source capability and dialect projection."""
    return db_connector.business_read("context", source_id=source_id())


def quote_ident(name: str) -> str:
    context = execution_context()
    opening, closing = context["identifier_quote"], context["identifier_quote_close"]
    if not opening or not closing:
        raise ValueError("source has no SQL generation dialect")
    return opening + name.replace(closing, closing * 2) + closing


def quote_table(name: str) -> str:
    """Resolve catalog identity server-side, preserving literal dots and schemas."""
    return schema(name)["sql_identifier"]


def database_name() -> str:
    return execution_context()["database"]


def source_type() -> str:
    context = execution_context()
    return context["sql_dialect"] or context["target_sql_dialect"] or ""


def duckdb_tables() -> list[str]:
    return list(tables().get("tables", []))


def preflight(sql: str, static_only: bool = False) -> dict:
    return db_connector.business_read("validate" if static_only else "preflight", source_id=source_id(), sql=sql)


def sample_values(table: str, columns: list[str], limit: int = 20) -> dict:
    return db_connector.business_read("values", source_id=source_id(), dataset=table, columns=columns, limit=limit)


def count_rows(table: str) -> dict:
    return db_connector.business_read("count", source_id=source_id(), dataset=table)


# ==========================================================================
# 语义增强通道（一期接线：表召回混合化，schema 向量设计 §6 P1）
# ==========================================================================
def glossary_resolve(query_text: str, limit: int = 3) -> dict:
    """术语库三级召回（精确别名/向量/LIKE）。服务端原样返回
    ``{"matches": [...], "warnings": [...]}``；不可达时抛 RuntimeError，调用方降级。"""
    return db_connector.glossary_resolve(query_text, limit=limit)


def metric_recall(query_text: str, limit: int = 5) -> dict:
    """Return published metric candidates in the current workspace.

    A selected source narrows the candidates to it; without one every registered
    source of the workspace is searched, so no source is required here.
    """
    selected = os.environ.get("JIUWENSWARM_SOURCE_ID", "").strip()
    return db_connector.metric_recall(query_text, limit=limit, source_id=selected)


def field_context(table_specs: list[dict]) -> dict:
    """Read published profiles for recalled fields; no fresh business sampling."""
    return db_connector.semantic_field_context(source_id(), table_specs)


def semantic_vector_recall(query_text: str, limit: int = 20) -> dict:
    """schema 向量表/列语义召回（按当前选定源过滤）。

    服务端降级契约：通道关闭/未绑定返回空 tables + warning，不是错误。
    不可达时抛 RuntimeError，调用方降级纯词法。
    """
    return db_connector.semantic_vector_recall(source_id(), query_text, limit=limit)


def value_matches(query_text: str, limit: int = 20) -> dict:
    """Values from the semantic value dictionary that the question mentions, with their columns.

    ``ambiguous`` is non-empty when one value exists under several columns.
    Raises RuntimeError when the service is unreachable; callers treat that as
    a missing enhancement, not a failure.
    """
    return db_connector.semantic_value_matches(source_id(), query_text, limit=limit)
