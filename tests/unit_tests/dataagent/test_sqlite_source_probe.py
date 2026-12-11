# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""登记 SQLite 数据源时的连通性测试。

打开文件的动作在接入模块里（``access/connectors/sqlite_file.py``），
数据源登记模块只负责组织结果。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from dataswarm.knowledge.engine.access.connectors.sqlite_file import count_user_tables
from dataswarm.knowledge.engine.datasource import registry


def _database(path: Path, tables: int) -> Path:
    with sqlite3.connect(path) as conn:
        for index in range(tables):
            conn.execute(f"CREATE TABLE t{index} (id INTEGER)")
    return path


def test_count_user_tables_excludes_sqlite_internal_tables(tmp_path):
    path = _database(tmp_path / "sales.db", 3)
    assert count_user_tables(path) == 3


def test_count_user_tables_opens_the_file_read_only(tmp_path):
    path = _database(tmp_path / "sales.db", 1)
    before = path.read_bytes()
    assert count_user_tables(path) == 1
    assert path.read_bytes() == before


def test_count_user_tables_rejects_non_database_files(tmp_path):
    broken = tmp_path / "notes.txt"
    broken.write_text("not a database", encoding="utf-8")
    try:
        count_user_tables(broken)
    except sqlite3.Error as exc:
        assert "file is not a database" in str(exc).lower()
    else:
        raise AssertionError("不是数据库的文件应当报错")


def test_sqlite_source_reports_missing_file(tmp_path):
    result = registry.get_source_type("sqlite").test_connection({"path": str(tmp_path / "missing.db")})
    assert result == {"ok": False, "error": f"file not found: {tmp_path / 'missing.db'}"}


def test_sqlite_source_reports_readable_database_with_table_count(tmp_path):
    path = _database(tmp_path / "sales.db", 2)
    result = registry.get_source_type("sqlite").test_connection({"path": str(path)})
    assert result == {"ok": True, "message": "SQLite database readable (2 tables)"}


def test_sqlite_source_reports_unreadable_file(tmp_path):
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"SQLite format 3\x00 but truncated")
    result = registry.get_source_type("sqlite").test_connection({"path": str(broken)})
    assert result["ok"] is False
    assert result["error"]
