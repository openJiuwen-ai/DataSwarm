# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Declared database boundaries for MySQL-family sources."""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

from .errors import QueryValidationError

MYSQL_FAMILY = frozenset({"mysql", "mariadb", "doris", "starrocks"})


def declared_database(source_type: str, config: dict) -> str | None:
    """Other SQL families have schemas within a database, not sibling databases."""
    if source_type not in MYSQL_FAMILY:
        return None
    database = str(config.get("database") or "").strip()
    if not database:
        raise QueryValidationError("database is required to restrict source scope")
    return database


def validate_database_sql(sql: str, source_type: str, database: str) -> None:
    """Reject cross-database references before any connection or execution.

    This checks the declared database scope only, not read-only-ness. Callers run
    ``sql_guard.validate_read_only_sql`` first; that is the single read-only check.
    """
    # MySQL executes versioned comments; treating them as ordinary comments
    # would allow server-side SQL that the parsed AST never authorized.
    if re.search(r"/\*(?:!|M!)", sql, re.IGNORECASE):
        raise QueryValidationError("executable SQL comments are not allowed")
    statement = sqlglot.parse_one(sql, read=sqlglot_dialect(source_type))
    if any(isinstance(node, exp.Command) for node in statement.walk()):
        raise QueryValidationError(
            "SQL cannot be verified within the declared database scope"
        )
    if isinstance(statement, exp.Show):
        if statement.this not in {
            "TABLES",
            "TABLE STATUS",
            "COLUMNS",
            "INDEX",
            "INDEXES",
            "KEYS",
            "CREATE TABLE",
            "CREATE VIEW",
        }:
            raise QueryValidationError(
                "instance-wide metadata is outside the declared database scope"
            )
        schema = statement.args.get("db")
        if schema is not None and schema.name != database:
            raise QueryValidationError("database is outside the declared source scope")
    elif not isinstance(statement, (exp.Query, exp.Describe)):
        raise QueryValidationError(
            "SQL cannot be verified within the declared database scope"
        )
    for table in statement.find_all(exp.Table):
        if table.catalog or (table.db and table.db != database):
            raise QueryValidationError("database is outside the declared source scope")
        if not isinstance(table.this, exp.Identifier):
            raise QueryValidationError(
                "table functions are outside the declared database scope"
            )
    for column in statement.find_all(exp.Column):
        if column.catalog or (column.db and column.db != database):
            raise QueryValidationError("database is outside the declared source scope")
