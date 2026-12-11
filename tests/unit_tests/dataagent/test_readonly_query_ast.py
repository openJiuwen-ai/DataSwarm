import pytest

from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError
from dataswarm.knowledge.engine.access.connectors.sql_guard import validate_read_only_sql


@pytest.mark.parametrize("sql", ["(SELECT 1) UNION ALL (SELECT 2)", "(SELECT 1)",
    "WITH c AS (SELECT 1 AS n) SELECT n FROM c"])
def test_query_ast_accepts_parenthesized_readonly_queries(sql):
    assert validate_read_only_sql(sql, source_type="mysql")


@pytest.mark.parametrize("sql", ["SELECT 1; DROP TABLE t", "SELECT * INTO copy FROM t",
    "WITH c AS (DELETE FROM t RETURNING *) SELECT * FROM c", "(INSERT INTO t VALUES (1))"])
def test_query_ast_never_admits_writes(sql):
    with pytest.raises(QueryValidationError):
        validate_read_only_sql(sql, source_type="mysql")
