"""Bind positional SQL parameters using the target dialect's tokenization."""
from __future__ import annotations

from typing import Any, Sequence

from sqlglot.tokens import TokenType

from .dialect_registry import sqlglot_dialect


def positional_bindings(sql: str, params: Sequence[Any], source_type: str) -> tuple[str, dict]:
    """Translate bind tokens, preserving strings, comments and identifiers."""
    from sqlglot import Dialect

    tokens = Dialect.get_or_raise(sqlglot_dialect(source_type)).tokenize(sql)
    positions = [token for token in tokens if token.token_type == TokenType.PLACEHOLDER and token.text == "?"]
    if len(positions) != len(params):
        raise ValueError("SQL placeholder count differs from parameter count")
    for index, token in reversed(list(enumerate(positions))):
        sql = sql[:token.start] + f":dw_bind_{index}" + sql[token.end + 1:]
    return sql, {f"dw_bind_{index}": value for index, value in enumerate(params)}
