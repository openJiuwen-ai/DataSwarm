# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""db_connector.query / query_dict 的只读判定：由 sql_guard.validate_read_only_sql 统一完成。

守护三件事：
- 只读语句（元数据内省、EXPLAIN 预检、原生占位符、方言变体）放行；
- UPDATE / INSERT / DROP / DELETE、多语句等写操作在连库前被拒；
- 被拒时异常既是 ValueError，也是 QueryValidationError（连接器契约）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, ReadOnlyQueryError
from dataswarm.knowledge.engine.access.connectors.sql_guard import validate_read_only_sql
from dataswarm.knowledge.engine.access import db_connector

REPO = Path(__file__).resolve().parents[3]

# 调用方实际传给 db_connector.query / query_dict 的只读语句形态（按方言）。
READ_SHAPES = [
    ("sqlite", "PRAGMA table_info('orders')"),
    ("sqlite", 'PRAGMA index_list("orders")'),
    ("sqlite", "PRAGMA index_info('idx_orders')"),
    ("sqlite", "PRAGMA foreign_key_list('orders')"),
    ("sqlite", "EXPLAIN QUERY PLAN SELECT * FROM orders"),
    ("sqlite", "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE ? ORDER BY name LIMIT ?"),
    ("sqlite", "-- leading comment\nSELECT 1;"),
    ("sqlite", "(SELECT 1) UNION (SELECT 2)"),
    ("mysql", "SHOW CREATE TABLE `orders`"),
    ("mysql", "SHOW FULL COLUMNS FROM `orders`"),
    ("mysql", "SHOW INDEX FROM `orders`"),
    ("mysql", "DESCRIBE `orders`"),
    ("mysql", "EXPLAIN SELECT * FROM orders"),
    ("mysql", "EXPLAIN INSERT INTO dwd_orders SELECT * FROM ods_orders"),
    ("mysql", "SELECT @@version_comment AS v"),
    ("mysql", "SELECT /*+ MAX_EXECUTION_TIME(30000) */ TABLE_SCHEMA, TABLE_NAME FROM information_schema.TABLES "
              "WHERE TABLE_SCHEMA IN ('biz') ORDER BY TABLE_SCHEMA"),
    ("mysql", "SELECT table_name FROM information_schema.tables WHERE table_name LIKE %s LIMIT %s"),
    ("mysql", "SELECT * FROM orders WHERE id = %(order_id)s"),
    ("doris", "SHOW PARTITIONS FROM `orders`"),
    ("doris", "SHOW DATA FROM `biz`.`orders`"),
    ("doris", "DESC `orders` ALL"),
    ("doris", "EXPLAIN INSERT INTO dwd_orders SELECT * FROM ods_orders"),
    ("doris", "EXPLAIN VERBOSE SELECT 1"),
    ("postgresql", "EXPLAIN SELECT 1"),
    ("postgresql", "EXPLAIN (FORMAT JSON) SELECT 1"),
    ("postgresql", "EXPLAIN ANALYZE SELECT 1"),
    ("postgresql", "SHOW search_path"),
    ("duckdb", "DESCRIBE orders"),
    ("duckdb", "EXPLAIN SELECT COUNT(*) FROM orders"),
]

# 必须在连库前拒绝的写语句。
WRITES = [
    ("sqlite", "UPDATE orders SET amount = 0"),
    ("sqlite", "INSERT INTO orders VALUES (1)"),
    ("sqlite", "DROP TABLE orders"),
    ("sqlite", "ATTACH DATABASE 'x.db' AS x"),
    ("sqlite", "SELECT 1; DROP TABLE orders"),
    ("mysql", "TRUNCATE TABLE orders"),
    ("mysql", "SELECT * INTO OUTFILE '/tmp/x' FROM orders"),
    ("mysql", "SET GLOBAL read_only = 0"),
    ("doris", "ALTER TABLE orders ADD COLUMN c INT"),
    ("postgresql", "COPY orders TO '/tmp/x'"),
    ("postgresql", "EXPLAIN ANALYZE UPDATE orders SET amount = 0"),
    ("postgresql", "EXPLAIN (ANALYZE, BUFFERS) DELETE FROM orders"),
    ("postgresql", "EXPLAIN SELECT 1; DROP TABLE orders"),
    ("duckdb", "EXPLAIN ANALYZE CREATE TABLE x AS SELECT 1"),
    ("duckdb", "EXPLAIN SELECT * FROM read_csv('/etc/passwd')"),
]


@pytest.mark.parametrize("dialect,sql", READ_SHAPES)
def test_guard_accepts_read_shapes(dialect, sql):
    assert validate_read_only_sql(sql, source_type=dialect)


@pytest.mark.parametrize("dialect,sql", WRITES)
def test_guard_rejects_writes(dialect, sql):
    with pytest.raises(QueryValidationError):
        validate_read_only_sql(sql, source_type=dialect)


def test_guard_accepts_the_word_delete_in_a_literal():
    """按语法树判定：字符串字面量里的 delete 不是删数据。"""
    assert validate_read_only_sql("SELECT 'delete me' AS note", source_type="sqlite")


def test_mysql_explain_table_is_describe_not_an_option():
    """MySQL 的 ``EXPLAIN plan`` 等于 DESCRIBE plan，不能把表名当成 EXPLAIN 选项吃掉。"""
    assert validate_read_only_sql("EXPLAIN plan", source_type="mysql") == "EXPLAIN plan"


def test_placeholders_are_only_rewritten_for_parsing():
    sql = "SELECT * FROM t WHERE a = %s"
    assert validate_read_only_sql(sql, source_type="mysql") == sql


class _Cursor:
    def __init__(self):
        self.executed: list[str] = []
        self.description = [("n",)]

    def execute(self, sql, params=None):
        self.executed.append(sql)

    def fetchmany(self, n):
        return [(1,)]

    def fetchall(self):
        return [(1,)]


@pytest.fixture
def fake_pool(monkeypatch):
    cursor = _Cursor()
    acquired: list[str] = []

    class _Conn:
        def cursor(self):
            return cursor

    def acquire(db_ref, read_only=True):
        acquired.append(db_ref)
        return _Conn(), {"type": db_ref.split("://", 1)[0], "ref": db_ref}

    monkeypatch.setattr(db_connector, "_acquire", acquire)
    monkeypatch.setattr(db_connector, "_release", lambda conn: None)
    monkeypatch.setattr(db_connector, "_invalidate", lambda *a, **kw: None)
    return cursor, acquired


@pytest.mark.parametrize("dialect,sql", [(d, s) for d, s in READ_SHAPES if d in {"sqlite", "mysql", "doris"}])
def test_query_runs_read_shapes_unchanged(fake_pool, dialect, sql):
    cursor, _ = fake_pool
    db_connector.query(f"{dialect}://host/biz", sql, limit=None)
    # 非 SQL Server 原样执行（不剥注释和分号），占位符改写仍由 _format_sql 负责。
    assert cursor.executed[-1] == db_connector._format_sql(sql, None, dialect)[0]


@pytest.mark.parametrize("entry", ["query", "query_dict"])
@pytest.mark.parametrize("sql", ["UPDATE orders SET amount = 0", "DROP TABLE orders", "SELECT 1; DELETE FROM t"])
def test_query_entries_reject_writes_before_connecting(fake_pool, entry, sql):
    _, acquired = fake_pool
    with pytest.raises(ReadOnlyQueryError) as caught:
        getattr(db_connector, entry)("mysql://host/biz", sql)
    assert isinstance(caught.value, ValueError), "调用方可按 ValueError 捕获"
    assert isinstance(caught.value, QueryValidationError), "连接器调用方按 QueryValidationError 捕获"
    assert acquired == [], "拒绝必须发生在取连接之前"


def test_sqlserver_keeps_normalized_sql(fake_pool):
    cursor, _ = fake_pool
    db_connector.query("sqlserver://host/biz", "/* c */ SELECT TOP 5 * FROM t;", limit=None)
    assert cursor.executed[-1] == "SELECT TOP 5 * FROM t"


def test_codec_only_scheme_uses_the_codec_dialect():
    """ddl:// 没有方言档，只读校验按 codec 声明的方言做，再由 codec 给出它自己的报错。"""
    assert db_connector._guard_dialect("ddl") == "duckdb"
    assert db_connector._guard_dialect("mysql") == "mysql"


def test_repository_has_a_single_read_only_check():
    """只读判定只在 sql_guard 一处：仓库里没有 assert_readonly 这类另写的判定。"""
    offenders = []
    for path in (path for root in ("jiuwenswarm", "dataswarm", "packages") for path in (REPO / root).rglob("*.py")):
        if "frontend" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"\bdef assert_readonly\b|\bassert_readonly\(", text):
            offenders.append(str(path.relative_to(REPO)))
    assert offenders == []
    assert not hasattr(db_connector, "assert_readonly")
