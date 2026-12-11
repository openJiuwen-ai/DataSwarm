# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一的只读 SQL 校验与写入语句白名单校验。

只读护栏（validate_read_only_sql）按数据源 source_type 查
dialect_registry 选 sqlglot 方言解析——duckdb 文件源 / MySQL 协议族 /
pg / sqlite 各按其语法判定，MySQL 协议族的反引号标识符不再被
duckdb 方言误拒（方言收敛批次 2-G9）。

这是全仓唯一的只读判定：业务连接器、分析取数、指标生成与
``db_connector.query`` / ``query_dict`` 都经由这里。

EXPLAIN 单独判定：普通 EXPLAIN 只生成计划、不执行被解释的语句，所以被解释的
语句可以是 INSERT 等写语句（dry-run 预检依赖这一点）；带 ANALYZE 的 EXPLAIN
会真正执行语句，被解释的语句必须本身只读。
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError
from sqlglot.tokens import TokenType

from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect as _sqlglot_dialect

from .errors import QueryValidationError


_LEADING_COMMENT_RE = re.compile(r"^(?:\s|--[^\n]*(?:\n|$)|/\*.*?\*/)*", re.S)
_READ_ONLY = {"SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "PRAGMA"}
# 元数据内省语句不会写库；sqlglot 不认识的方言变体（如 Doris ``DESC t ALL``）按单语句放行。
_METADATA_STATEMENTS = {"SHOW", "DESCRIBE", "DESC"}
# pymysql / psycopg 的原生绑定占位符；sqlglot 不认识，只在解析副本里换成 ``?``。
_BIND_PARAMETER_RE = re.compile(r"%\(\w+\)s|%s")
_EXPLAIN_RE = re.compile(r"EXPLAIN\b\s*", re.IGNORECASE)
# EXPLAIN 与被解释语句之间的选项（MySQL / Doris / PostgreSQL / SQLite / DuckDB）。
_EXPLAIN_OPTION_RE = re.compile(
    r"(?:QUERY\s+PLAN|ANALYZED|ANALY[SZ]E|VERBOSE|EXTENDED|PARTITIONS|GRAPH|PLAN|COSTS|OPTIMIZED|PHYSICAL"
    r"|LOGICAL|SHAPE|MEMO|DISTRIBUTED|PARSED|REWRITTEN|FORMAT\s*=\s*\w+)\b\s*"
    r"|\((?![^()]*\bSELECT\b)[^()]*\)\s*",
    re.IGNORECASE,
)
# 带 ANALYZE 的 EXPLAIN 会执行被解释的语句（PostgreSQL / MySQL 8 / DuckDB）。
_EXECUTING_EXPLAIN_RE = re.compile(r"\bANALY[SZ]E\b", re.IGNORECASE)

# DuckDB runs inside the service process, so whatever file, URL or database it
# can open is readable through SQL. Source data is already exposed as the views
# and tables the connector prepares; a query must not open anything else, run
# SQL hidden in a string, or read the process environment and stored secrets.
_DUCKDB_EXTERNAL_TABLE_FUNCTION = re.compile(
    r"^(?:read_\w+|\w+_scan|glob|sniff_csv|parquet_\w+|iceberg_\w+|delta_\w+|query|query_table|duckdb_secrets)$",
    re.IGNORECASE,
)
_DUCKDB_EXTERNAL_SCALAR_FUNCTION = {"getenv"}
# A quoted path or URL in FROM makes DuckDB scan that file directly.
_DUCKDB_FILE_REFERENCE = re.compile(
    r"[/\\]|\.(?:csv|tsv|txt|parquet|json|jsonl|ndjson|xlsx|xls|db|duckdb|sqlite|arrow|avro)(?:\.\w+)?$",
    re.IGNORECASE,
)


def _dialect_read(source_type: str) -> str:
    """source_type → sqlglot read 方言。

    duckdb 引擎固定 duckdb；sqlalchemy 引擎按 source_type 查 registry
    （csv/parquet 等文件源不会走到这——manager.py 已按 engine 分流）。
    """
    if source_type == "duckdb":
        return "duckdb"
    return _sqlglot_dialect(source_type)


def _parse_statements(sql: str, dialect: str) -> list[exp.Expression]:
    """按方言解析；原生绑定占位符只在解析副本里换成 ``?``，不改调用方的 SQL。"""
    return [s for s in sqlglot.parse(_BIND_PARAMETER_RE.sub("?", sql), read=dialect) if s is not None]


def _require_single_statement(sql: str, dialect: str) -> None:
    """sqlglot 解析不了的语句，用分词结果确认只有一条语句（字符串和注释里的分号不算）。"""
    try:
        tokens = sqlglot.tokenize(_BIND_PARAMETER_RE.sub("?", sql), read=dialect)
    except Exception as exc:  # noqa: BLE001 — 分词失败无法确认语句边界，按校验失败处理
        raise QueryValidationError(f"SQL parse error: {exc}") from exc
    kinds = [token.token_type for token in tokens]
    while kinds and kinds[-1] == TokenType.SEMICOLON:
        kinds.pop()
    if TokenType.SEMICOLON in kinds:
        raise QueryValidationError("multiple SQL statements are not allowed")


def _split_explain(normalized: str) -> tuple[bool, str] | None:
    """拆出 EXPLAIN 的选项与被解释的语句；不是 EXPLAIN 时返回 None。

    Returns:
        (是否会执行被解释的语句, 被解释的语句)。
    """
    match = _EXPLAIN_RE.match(normalized)
    if not match:
        return None
    remainder = rest = normalized[match.end():]
    executes = False
    while option := _EXPLAIN_OPTION_RE.match(rest):
        executes = executes or bool(_EXECUTING_EXPLAIN_RE.search(option.group(0)))
        rest = rest[option.end():]
    if not rest.strip():
        # MySQL 的 ``EXPLAIN plan`` 等于 DESCRIBE 表 plan：选项词其实是表名。
        return False, remainder.strip()
    return executes, rest.strip()


def _validate_explained(target: str, executes: bool, max_length: int, source_type: str) -> None:
    if not target:
        raise QueryValidationError("EXPLAIN requires a statement")
    if executes:
        # EXPLAIN ANALYZE 真正执行语句：被解释的语句按普通查询校验。
        validate_read_only_sql(target, max_length=max_length, source_type=source_type)
        return
    dialect = _dialect_read(source_type)
    try:
        statements = _parse_statements(target, dialect)
    except ParseError as exc:
        if dialect == "duckdb":
            raise QueryValidationError(f"SQL parse error: {exc}") from exc
        _require_single_statement(target, dialect)
        return
    if len(statements) != 1:
        raise QueryValidationError("multiple SQL statements are not allowed")
    if dialect == "duckdb":
        # DuckDB 生成计划时也会打开被引用的文件，外部访问规则照样适用。
        _reject_duckdb_external_access(statements[0])


def validate_read_only_sql(
    sql: str, max_length: int = 100_000, source_type: str = "duckdb"
) -> str:
    """校验 SQL 是单条只读语句，返回去掉开头注释和结尾分号的 SQL。

    Args:
        sql: 待执行的 SQL。
        max_length: 允许的最大字符数。
        source_type: 数据源类型或 db-ref scheme，决定 sqlglot 方言。

    Returns:
        去掉开头注释与结尾分号的 SQL。

    Raises:
        QueryValidationError: 空语句、超长、多语句、无法解析或含写操作。
    """
    if not isinstance(sql, str) or not sql.strip():
        raise QueryValidationError("sql is required")
    if len(sql) > max_length:
        raise QueryValidationError("sql is too long")
    normalized = _LEADING_COMMENT_RE.sub("", sql).strip()
    stripped = normalized[:-1].rstrip() if normalized.endswith(";") else normalized
    explained = _split_explain(stripped)
    if explained is not None:
        _validate_explained(explained[1], explained[0], max_length, source_type)
        return stripped
    first_word = normalized.split(None, 1)[0].upper() if normalized else ""
    dialect = _dialect_read(source_type)
    try:
        statements = _parse_statements(normalized, dialect)
    except ParseError as exc:
        if first_word in _METADATA_STATEMENTS and dialect != "duckdb":
            _require_single_statement(normalized, dialect)
            return stripped
        raise QueryValidationError(f"SQL parse error: {exc}") from exc
    if len(statements) != 1:
        raise QueryValidationError("multiple SQL statements are not allowed")
    stmt = statements[0]
    # Parenthesized SELECT/UNION roots are queries too. A lexical first word
    # cannot classify these; retain the metadata allowlist for non-query ASTs.
    if not isinstance(stmt, exp.Query) and first_word not in _READ_ONLY:
        raise QueryValidationError("only read-only SQL is allowed")
    write_nodes = (
        exp.Alter, exp.Copy, exp.Create, exp.Delete, exp.Drop, exp.Insert,
        exp.LoadData, exp.Merge, exp.TruncateTable, exp.Update, exp.Into,
    )
    if any(isinstance(node, write_nodes) for node in stmt.walk()):
        raise QueryValidationError("write operations are not allowed")
    if dialect == "duckdb":
        _reject_duckdb_external_access(stmt)
    return stripped


def _function_name(node: exp.Func) -> str:
    return (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()


def _reject_duckdb_external_access(stmt: exp.Expression) -> None:
    for table in stmt.find_all(exp.Table):
        target = table.this
        if isinstance(target, exp.Func) and _DUCKDB_EXTERNAL_TABLE_FUNCTION.match(_function_name(target)):
            raise QueryValidationError(
                f"{_function_name(target)}() reads outside the data source; query the source's tables instead")
        if (isinstance(target, exp.Identifier) and not table.args.get("db")
                and _DUCKDB_FILE_REFERENCE.search(target.name)):
            raise QueryValidationError("file paths cannot be queried directly; query the source's tables instead")
    for func in stmt.find_all(exp.Func):
        if _function_name(func) in _DUCKDB_EXTERNAL_SCALAR_FUNCTION:
            raise QueryValidationError(f"{_function_name(func)}() is not allowed")


def parse_write_sql(sql: str, max_length: int = 100_000) -> "exp.Expression":
    """校验 DuckDB 写入语句并返回解析树（ETL 物化路径专用）。

    白名单：CREATE TABLE（含 OR REPLACE / AS SELECT）/ INSERT / DROP TABLE /
    ALTER TABLE / TRUNCATE / COPY ... TO。其余（DELETE/UPDATE/CREATE VIEW/
    ATTACH 等）一律拒绝。单语句限制与 validate_read_only_sql 同口径。

    Returns:
        sqlglot Expression（duckdb 方言）。

    Raises:
        QueryValidationError: 空语句、超长、多语句、方言解析失败或语句类型不在白名单。
    """
    if not isinstance(sql, str) or not sql.strip():
        raise QueryValidationError("sql is required")
    if len(sql) > max_length:
        raise QueryValidationError("sql is too long")
    normalized = _LEADING_COMMENT_RE.sub("", sql).strip()
    if normalized.endswith(";"):
        normalized = normalized[:-1].rstrip()
    try:
        statements = [s for s in sqlglot.parse(normalized, read="duckdb") if s is not None]
    except ParseError as exc:
        raise QueryValidationError(f"SQL parse error: {exc}") from exc
    if len(statements) != 1:
        raise QueryValidationError("multiple SQL statements are not allowed")
    stmt = statements[0]
    if isinstance(stmt, exp.Create) and stmt.args.get("kind") == "TABLE":
        return stmt
    if isinstance(stmt, (exp.Insert, exp.Alter)):
        return stmt
    if isinstance(stmt, exp.Drop) and stmt.args.get("kind") == "TABLE":
        return stmt
    if isinstance(stmt, exp.TruncateTable):
        return stmt
    if isinstance(stmt, exp.Copy) and stmt.args.get("kind") is False:
        return stmt
    raise QueryValidationError(
        "unsupported write statement: allowed are CREATE TABLE / INSERT / "
        "DROP TABLE / ALTER TABLE / TRUNCATE / COPY ... TO"
    )
