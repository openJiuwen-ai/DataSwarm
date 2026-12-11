# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""元库访问层 init_db 的单测：清理已退役的表，并在当前工作空间建好元表。"""

from __future__ import annotations

import sqlite3

import pytest

from dataswarm.knowledge.engine.common import meta_db as orch_db
from dataswarm.knowledge.engine.common import workspace_context as wc


def _tables(path) -> set[str]:
    con = sqlite3.connect(path)
    try:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


def _no_workspace_context():
    raise wc.WorkspaceContextRequired("本用例模拟没有工作空间上下文")


@pytest.fixture()
def meta_db(monkeypatch, tmp_path):
    """模块级默认元库指向一个临时 sqlite 文件；当前没有选中的工作空间。"""
    meta = tmp_path / "meta.db"
    monkeypatch.setattr(orch_db, "META_DB_REF", f"sqlite://{meta}")
    monkeypatch.setattr(wc, "current_workspace", _no_workspace_context)
    return meta


def test_init_db_builds_meta_tables_in_default_meta(meta_db):
    result = orch_db.init_db()

    tables = _tables(meta_db)
    assert "dw_datasources" in tables
    assert result["dialect"] == "sqlite"
    assert "dw_datasources" in result["ensured_tables"]


def test_init_db_drops_retired_tables(meta_db):
    """数据开发已删除：存量元库里残留的任务、工作流、血缘表在启动时被清掉。"""
    con = sqlite3.connect(meta_db)
    try:
        for table in orch_db._RETIRED_TABLES:
            con.execute(f"CREATE TABLE {table} (id TEXT)")
        con.execute("CREATE TABLE dw_datasources (source_id TEXT)")  # 仍然在用的表
        con.commit()
    finally:
        con.close()

    orch_db.init_db()

    tables = _tables(meta_db)
    assert not set(orch_db._RETIRED_TABLES) & tables
    assert "dw_datasources" in tables


def test_init_db_is_idempotent(meta_db):
    orch_db.init_db()
    before = _tables(meta_db)

    orch_db.init_db()

    assert _tables(meta_db) == before


def test_drop_retired_tables_survives_failure(tmp_path):
    """清理旧表失败时只记日志，不抛出：不能因为一个库不可用挡住启动。"""
    unavailable = f"sqlite://{tmp_path / 'absent-dir' / 'meta.db'}"

    orch_db._drop_retired_tables(unavailable)  # 不抛异常即可


def test_fetch_helpers_round_trip(meta_db):
    """跨库的取数帮手：按列名取回字典。"""
    conn = orch_db._connect(f"sqlite://{meta_db}")
    try:
        orch_db._exec(conn, "CREATE TABLE t (id TEXT, n INTEGER)")
        orch_db._exec(conn, "INSERT INTO t VALUES (?, ?)", ("a", 1))
        orch_db._exec(conn, "INSERT INTO t VALUES (?, ?)", ("b", 2))
        conn.commit()
        assert orch_db._fetch_dicts(conn, "SELECT id, n FROM t ORDER BY n") == [
            {"id": "a", "n": 1},
            {"id": "b", "n": 2},
        ]
        assert orch_db._fetch_one_dict(conn, "SELECT n FROM t WHERE id = ?", ("b",)) == {"n": 2}
        assert orch_db._fetch_one_dict(conn, "SELECT n FROM t WHERE id = ?", ("zz",)) is None
        assert orch_db._fetch_dicts(conn, "SELECT id FROM t WHERE id = ?", ("zz",)) == []
    finally:
        conn.close()


def test_new_id_and_now():
    assert orch_db.new_id("metric").startswith("metric_")
    assert orch_db.new_id("x") != orch_db.new_id("x")
    assert orch_db._now()
