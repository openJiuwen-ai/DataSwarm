# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""datasource/store 迁移单测：存量 dw_datasources 表幂等加 description 列。"""
from __future__ import annotations

import sqlite3

import pytest

from dataswarm.knowledge.engine.datasource import store as ds_store
from dataswarm.knowledge.engine.knowledge.lifecycle import source_key
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema


def test_row_to_source_normalizes_sqlite_boolean():
    assert ds_store._row_to_source({"enabled": 0})["enabled"] is False
    assert ds_store._row_to_source({"enabled": 1})["enabled"] is True


@pytest.fixture()
def legacy_db(monkeypatch, tmp_path):
    """手工建旧 10 列 dw_datasources 表（无 description），env 指过去。"""
    db_path = tmp_path / "meta.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE dw_datasources ("
        "source_id TEXT PRIMARY KEY, source_type TEXT NOT NULL, name TEXT, "
        "config TEXT NOT NULL, db_ref TEXT NOT NULL, "
        "engine TEXT NOT NULL DEFAULT 'sqlalchemy', "
        "enabled INTEGER NOT NULL DEFAULT 1, "
        "config_version INTEGER NOT NULL DEFAULT 1, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO dw_datasources "
        "(source_id, source_type, name, config, db_ref, created_at, updated_at) "
        "VALUES ('legacy_csv', 'csv', 'legacy_csv', '{}', 'duckdb://D:/x', "
        "'2026-01-01', '2026-01-01')"
    )
    connection.commit()
    connection.close()

    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", f"sqlite://{db_path}")
    monkeypatch.setattr(ds_store, "_initialized_refs", set())
    return db_path


def test_list_sources_migrates_legacy_table(legacy_db):
    """list_sources 触发 _ensure_table：旧表加 description 列，旧行读回空串。"""
    sources = ds_store.list_sources()
    assert len(sources) == 1
    assert sources[0]["source_id"] == "legacy_csv"
    assert sources[0]["description"] == ""

    cols = [row[1] for row in sqlite3.connect(legacy_db).execute("PRAGMA table_info(dw_datasources)")]
    assert "description" in cols


def test_list_sources_for_meta_uses_resolved_meta_ref_without_workspace_resolve(monkeypatch, tmp_path):
    """列表汇总传入已解析元库引用时，不再走 workspace_id -> resolve 全量校验。"""
    first_ref = f"sqlite://{tmp_path / 'meta-a.db'}"
    second_ref = f"sqlite://{tmp_path / 'meta-b.db'}"
    monkeypatch.setattr(ds_store, "_initialized_refs", set())
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", first_ref)
    ds_store.insert_source("a-src", "mysql", "A", {}, "mysql://db:3306/a", workspace_id="ws-a")
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", second_ref)
    ds_store.insert_source("b-src", "mysql", "B", {}, "mysql://db:3306/b", workspace_id="ws-b")

    monkeypatch.setattr(
        ds_store,
        "_resolve_db_ref",
        lambda *_args, **_kwargs: pytest.fail("list_sources_for_meta must not resolve workspace"),
    )

    rows_a = ds_store.list_sources_for_meta(first_ref, workspace_id="ws-a")
    rows_b = ds_store.list_sources_for_meta(second_ref, workspace_id="ws-b")
    assert [row["source_id"] for row in rows_a] == ["a-src"]
    assert [row["source_id"] for row in rows_b] == ["b-src"]


def test_insert_with_description_after_migration(legacy_db):
    """迁移后 insert 带 description 可读写。"""
    ds_store.insert_source("new_csv", "csv", "new_csv", {"path": "D:/y"},
                           "duckdb://D:/y", description="带备注的新源")
    found = ds_store.get_source("new_csv")
    assert found["description"] == "带备注的新源"
    assert "description" not in found["config"]


def test_source_identity_schema_and_tombstone(monkeypatch, tmp_path):
    meta_ref = f"sqlite://{tmp_path / 'sources.db'}"
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", meta_ref)
    monkeypatch.setattr(ds_store, "_initialized_refs", set())
    ensure_system_schema(meta_ref)

    first = "mysql://db.example:3306/sales"
    ds_store.insert_source("sales-a", "mysql", "Sales A", {}, first, workspace_id="ws-a")
    source = ds_store.get_source("sales-a", workspace_id="ws-a")
    assert source["workspace_id"] == "ws-a"
    assert source["physical_key"] == source_key(first)
    assert source["binding_generation"] == 1
    assert source["current_snapshot_id"] == ""

    with pytest.raises(ValueError, match="physical database already registered"):
        ds_store.insert_source("sales-duplicate", "mysql", "Duplicate", {}, first, workspace_id="ws-a")
    ds_store.insert_source("sales-b", "mysql", "Sales B", {}, first, workspace_id="ws-b")

    connection = sqlite3.connect(tmp_path / "sources.db")
    try:
        connection.execute(
            "INSERT INTO dw_source_tombstones "
            "(source_id, workspace_id, physical_key, operation_id, deleted_at) VALUES (?, ?, ?, ?, ?)",
            ("deleted-sales", "ws-a", source_key(first), "delete-1", "2026-11-24"),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ValueError, match="cannot be reused"):
        ds_store.insert_source("deleted-sales", "mysql", "Deleted", {},
                               "mysql://other:3306/sales", workspace_id="ws-a")


def test_ensure_table_reentry_does_not_deadlock(monkeypatch):
    """重入环不死锁（2026-10-10 MySQL 元库 e2e 抓到的 blocker）。

    环：``_ensure_table → ensure_system_schema → parse_db_ref →
    _lookup_source_credentials → find_credentials → _ensure_table``（同一
    meta_ref、同线程）。完整形态 mysql/doris ref 作元库时必踩：_init_lock
    被本线程持有，重入死等。修复 = 重入哨兵直接让位。测试用假
    ensure_system_schema 模拟环；死锁复现表现为线程永不结束。
    """
    import threading

    ref = "mysql://127.0.0.1:33099/reentry_probe"
    monkeypatch.setattr(ds_store, "_initialized_refs", set())
    events: list[str] = []

    def fake_ensure(meta_ref):
        events.append(f"ensure:{meta_ref}")
        # 模拟 ensure_system_schema 内部 parse→find_credentials→_ensure_table 的重入
        ds_store._ensure_table(meta_ref)

    def fake_desc(meta_ref):
        events.append(f"desc:{meta_ref}")

    class _FakeConn:
        def close(self):
            pass

    def fake_connect(r):
        events.append(f"connect:{r}")
        return _FakeConn()

    def fake_fetch_dicts(conn, sql, params=()):
        # 探测 SELECT description ... 直接命中（表视为已存在）
        events.append("probe")
        return [{"description": ""}]

    import dataswarm.knowledge.engine.common.schema.ensure as schema_ensure
    monkeypatch.setattr(schema_ensure, "ensure_system_schema", fake_ensure)
    monkeypatch.setattr(ds_store, "_ensure_source_columns", fake_desc)
    monkeypatch.setattr(ds_store, "_connect", fake_connect)
    monkeypatch.setattr(ds_store, "_fetch_dicts", fake_fetch_dicts)

    result: dict[str, object] = {}

    def run():
        try:
            ds_store._ensure_table(ref)
            result["ok"] = True
        except BaseException as exc:  # noqa: BLE001 —— 记录线程内任何异常
            result["err"] = exc

    try:
        t = threading.Thread(target=run)
        t.start()
        t.join(timeout=10)
        assert not t.is_alive(), "死锁复现：重入 _ensure_table 未让位（10s 未返回）"
        assert result.get("ok") is True, f"_ensure_table 异常退出: {result.get('err')}"
        # 外层 ensure 只跑一次；重入那次让位后不再进 ensure/probe
        assert events.count(f"ensure:{ref}") == 1
        assert events.count("probe") == 1
    finally:
        ds_store._initialized_refs.discard(ref)
