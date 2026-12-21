# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""duckdb warehouse / csv 目录源写路径单测。

覆盖：
- csv 目录源（新口径）：读走 :memory:（无 .duckdb 文件）、execute_write
  CTAS/INSERT/DROP/TRUNCATE 产物 csv 落源目录、manifest 保护源文件、
  表清单实时感知产物文件
- warehouse 源（excel 目录 + 单文件/glob）：物化写入 .duckdb、
  COPY TO 导出、视图名碰撞拒绝、COPY 路径越界拒绝

隔离：JIUWENSWARM_DATA_DIR + JIUWENSWARM_DATA_ROOTS 指向 tmp_path，
并重置 paths._workspace_base_dir 模块缓存（否则首个用例的 home 会固化）；
收尾 close_warehouses()（Windows 下文件锁阻碍 tmp_path 清理）。
"""
from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys

import pytest

from dataswarm.knowledge.engine.access import db_connector

pytest.importorskip("duckdb", reason="DuckDB is not installed")


@pytest.fixture()
def warehouse_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    from jiuwenswarm.common import paths

    monkeypatch.setattr(paths, "_workspace_base_dir", None)
    yield tmp_path
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import close_warehouses

    close_warehouses()


@pytest.fixture()
def csv_dir_ref(warehouse_env) -> str:
    directory = warehouse_env / "sales"
    directory.mkdir()
    (directory / "orders.csv").write_text("id,amount\n1,100\n2,200\n3,300\n", encoding="utf-8")
    return db_connector.build_file_source_ref("csv", str(directory))


# --------------------------------------------------------------------------
# csv 目录源：execute_write 基本路径（产物 csv 落源目录）
# --------------------------------------------------------------------------
def test_warehouse_ctas_and_query(csv_dir_ref, warehouse_env):
    result = db_connector.execute(
        csv_dir_ref, "CREATE OR REPLACE TABLE dwd_orders AS SELECT id, amount * 2 AS amt FROM orders"
    )
    assert result["affected_rows"] == 3
    assert result["db"]["type"] == "duckdb"
    out = warehouse_env / "sales" / "dwd_orders.csv"
    assert out.exists()
    assert out.read_text(encoding="utf-8").startswith("id,amt")
    query = db_connector.query(csv_dir_ref, "SELECT * FROM dwd_orders ORDER BY id", limit=10)
    assert query["rows"] == [[1, 200], [2, 400], [3, 600]]


def test_warehouse_read_path_no_duckdb_file(csv_dir_ref, warehouse_env):
    """锁消除核心断言：查看类入口不建 warehouse .duckdb 文件。"""
    from dataswarm.knowledge.engine.common import paths

    db_connector.tables(csv_dir_ref)
    db_connector.batch_stats(csv_dir_ref)
    warehouse_dir = paths.get_user_workspace_dir() / "warehouse"
    if warehouse_dir.exists():
        assert not list(warehouse_dir.glob("*.duckdb"))
        assert not list(warehouse_dir.glob("*.wal"))


def test_warehouse_insert_into_materialized(csv_dir_ref):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    result = db_connector.execute(
        csv_dir_ref, "INSERT INTO dwd_orders SELECT id + 10, amount FROM orders"
    )
    assert result["affected_rows"] == 3
    count = db_connector.query(csv_dir_ref, "SELECT COUNT(*) FROM dwd_orders", limit=1)
    assert count["rows"] == [[6]]


def test_warehouse_insert_with_column_list(csv_dir_ref):
    """带列清单 INSERT（ETL 生成器实际形态）：目标表名须从 Schema 包裹中取出。

    sqlglot 把 INSERT INTO "t" (cols) 的目标解析成 Schema(this=Table)，
    直接取 stmt.this.name 会得空串 → "requires a target table name"。
    """
    db_connector.execute(csv_dir_ref, 'CREATE TABLE dwd_orders ("id" INT, "amount" INT)')
    result = db_connector.execute(
        csv_dir_ref,
        'INSERT INTO "dwd_orders" ("id", "amount") '
        'SELECT o."id" AS "id", o."amount" AS "amount" FROM "orders" AS "o"',
    )
    assert result["affected_rows"] == 3
    count = db_connector.query(csv_dir_ref, "SELECT COUNT(*) FROM dwd_orders", limit=1)
    assert count["rows"] == [[3]]


def test_warehouse_view_name_collision_rejected(csv_dir_ref, warehouse_env):
    with pytest.raises(Exception, match="conflicts with a source file view"):
        db_connector.execute(csv_dir_ref, "CREATE OR REPLACE TABLE orders AS SELECT 1 AS x")
    # 源文件原样
    assert (warehouse_env / "sales" / "orders.csv").read_text(encoding="utf-8").startswith("id,amount")


def test_warehouse_drop_source_file_rejected(csv_dir_ref, warehouse_env):
    with pytest.raises(Exception, match="not an ETL output"):
        db_connector.execute(csv_dir_ref, "DROP TABLE orders")
    assert (warehouse_env / "sales" / "orders.csv").exists()


def test_warehouse_insert_source_file_rejected(csv_dir_ref):
    with pytest.raises(Exception, match="not an ETL output"):
        db_connector.execute(csv_dir_ref, "INSERT INTO orders SELECT 1, 2")


def test_warehouse_non_ascii_table_name_rejected(csv_dir_ref):
    with pytest.raises(Exception, match="cannot map to a csv file name"):
        db_connector.execute(csv_dir_ref, "CREATE TABLE 订单明细 AS SELECT 1 AS x")


def test_warehouse_multi_statement_rejected(csv_dir_ref):
    with pytest.raises(Exception, match="multiple SQL statements"):
        db_connector.execute(csv_dir_ref, "CREATE TABLE a AS SELECT 1; DROP TABLE a")


def test_warehouse_semicolon_in_string_literal_accepted(csv_dir_ref, warehouse_env):
    # read_csv(delim=';') 字符串字面量里的分号不是语句分隔符（朴素检查曾误判）
    (warehouse_env / "semi").mkdir(exist_ok=True)
    (warehouse_env / "semi" / "s.csv").write_text("a;b\n1;x\n", encoding="utf-8")
    from dataswarm.knowledge.engine.access import db_connector as dbc

    ref = dbc.build_file_source_ref("csv", str(warehouse_env / "semi"))
    csv_abs = (warehouse_env / "semi" / "s.csv").as_posix()
    result = dbc.execute(
        ref,
        f"CREATE OR REPLACE TABLE semi_out AS SELECT * FROM "
        f"read_csv('{csv_abs}', delim=';', header=true)",
    )
    assert result["affected_rows"] == 1
    assert dbc.query(ref, "SELECT a FROM semi_out", limit=1)["rows"] == [[1]]


def test_warehouse_delete_rejected(csv_dir_ref):
    with pytest.raises(Exception, match="unsupported write statement"):
        db_connector.execute(csv_dir_ref, "DELETE FROM orders")


def test_warehouse_drop_and_truncate(csv_dir_ref, warehouse_env):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_t AS SELECT 1 AS x")
    csv_file = warehouse_env / "sales" / "dwd_t.csv"
    db_connector.execute(csv_dir_ref, "TRUNCATE dwd_t")
    assert csv_file.read_text(encoding="utf-8").strip() == "x"
    count = db_connector.query(csv_dir_ref, "SELECT COUNT(*) FROM dwd_t", limit=1)
    assert count["rows"] == [[0]]
    db_connector.execute(csv_dir_ref, "DROP TABLE dwd_t")
    assert not csv_file.exists()
    tables = db_connector.tables(csv_dir_ref)["tables"]
    assert "dwd_t" not in tables


def test_warehouse_alter_rename(csv_dir_ref, warehouse_env):
    """ALTER RENAME：产物 csv 改名 + manifest 换键 + 旧文件删除。"""
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_old AS SELECT 1 AS x")
    db_connector.execute(csv_dir_ref, "ALTER TABLE dwd_old RENAME TO dwd_new")
    sales = warehouse_env / "sales"
    assert not (sales / "dwd_old.csv").exists()
    assert (sales / "dwd_new.csv").exists()
    tables = db_connector.tables(csv_dir_ref)["tables"]
    assert "dwd_new" in tables and "dwd_old" not in tables
    # 重命名后可继续 INSERT（manifest 已换键）
    db_connector.execute(csv_dir_ref, "INSERT INTO dwd_new SELECT 2")
    assert db_connector.query(csv_dir_ref, "SELECT COUNT(*) FROM dwd_new", limit=1)["rows"] == [[2]]


# --------------------------------------------------------------------------
# COPY TO 导出
# --------------------------------------------------------------------------
def test_warehouse_copy_export(csv_dir_ref, warehouse_env):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    out = warehouse_env / "sales" / "dwd_export.csv"
    db_connector.execute(csv_dir_ref, f"COPY dwd_orders TO '{out.as_posix()}' (HEADER)")
    assert out.exists()
    assert out.read_text(encoding="utf-8").startswith("id,amount")


def test_warehouse_copy_relative_path_resolved(csv_dir_ref, warehouse_env):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    db_connector.execute(csv_dir_ref, "COPY dwd_orders TO 'dwd_rel.csv' (HEADER)")
    # 相对路径不落 CWD：解析到沙箱内（tmp_path 根或源目录）
    candidates = [warehouse_env / "dwd_rel.csv", warehouse_env / "sales" / "dwd_rel.csv"]
    assert any(p.exists() for p in candidates)
    assert not (Path.cwd() / "dwd_rel.csv").exists()


def test_warehouse_copy_outside_roots_rejected(csv_dir_ref):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    evil = "C:/Windows/temp/evil.csv"
    with pytest.raises(Exception, match="outside allowed directories"):
        db_connector.execute(csv_dir_ref, f"COPY dwd_orders TO '{evil}' (HEADER)")


# --------------------------------------------------------------------------
# 清单合并与持久化（csv 目录源：产物文件即持久化）
# --------------------------------------------------------------------------
def test_warehouse_batch_stats_merges_materialized(csv_dir_ref):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    stats = db_connector.batch_stats(csv_dir_ref)
    assert set(stats) == {"orders", "dwd_orders"}
    assert stats["dwd_orders"]["row_count"] == 3


def test_warehouse_persistence_across_reopen(csv_dir_ref, warehouse_env):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dws_daily AS SELECT 1 AS metric")
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import close_warehouses

    close_warehouses()
    # 产物 csv 落盘即持久化，重开连接后仍可见
    assert (warehouse_env / "sales" / "dws_daily.csv").exists()
    tables = db_connector.tables(csv_dir_ref)["tables"]
    assert "dws_daily" in tables


def test_warehouse_releases_database_between_operations_across_processes(warehouse_env):
    path = warehouse_env / "orders.csv"
    path.write_text("id,amount\n1,100\n2,200\n", encoding="utf-8")
    ref = db_connector.build_file_source_ref("csv", str(path))
    # Parent performs an operation and remains alive while a second process
    # writes the same persistent warehouse. A cached parent connection used
    # to keep DuckDB's file lock for the entire service lifetime.
    assert db_connector.query(ref, "SELECT SUM(amount) FROM orders")["rows"] == [[300]]
    program = (
        "import json,sys; from dataswarm.knowledge.engine.access import db_connector as db; "
        "db.execute(sys.argv[1], 'CREATE OR REPLACE TABLE derived AS SELECT SUM(amount) AS total FROM orders'); "
        "print(json.dumps(db.query(sys.argv[1], 'SELECT total FROM derived')['rows']))"
    )
    result = subprocess.run([sys.executable, "-c", program, ref], capture_output=True,
                            text=True, encoding="utf-8", timeout=30, env=dict(os.environ, PYTHONUTF8="1"))
    assert result.returncode == 0, result.stderr
    assert "[[300]]" in result.stdout
    assert db_connector.query(ref, "SELECT total FROM derived")["rows"] == [[300]]


def test_warehouse_realtime_view_refresh(csv_dir_ref, warehouse_env):
    directory = warehouse_env / "sales"
    (directory / "extra.csv").write_text("a,b\n1,x\n", encoding="utf-8")
    tables = db_connector.tables(csv_dir_ref)["tables"]
    assert sorted(tables) == ["extra", "orders"]
    (directory / "extra.csv").unlink()
    tables = db_connector.tables(csv_dir_ref)["tables"]
    assert tables == ["orders"]


def test_warehouse_quoted_field_with_comma(csv_dir_ref, warehouse_env):
    """引号内逗号字段可解析（quote 固定为 "，不依赖 sniffer 采样检测）。

    sniffer 只采样前 20480 行：引号字段若只出现在采样区外，quote 会被
    检测为空，引号内逗号被当分隔符 → strict_mode 报 Expected Number of
    Columns。显式 quote='"' 消除对采样命中率的依赖。
    """
    directory = warehouse_env / "sales"
    lines = ["id,city"] + [f"{i},plain" for i in range(21000)]
    lines.append('21001,"rio de janeiro, rio de janeiro, brasil"')
    (directory / "geolocation.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    query = db_connector.query(
        csv_dir_ref, "SELECT city FROM geolocation WHERE id = 21001", limit=1
    )
    assert query["rows"] == [["rio de janeiro, rio de janeiro, brasil"]]
    stats = db_connector.batch_stats(csv_dir_ref)
    assert stats["geolocation"]["row_count"] == 21001


def test_warehouse_manifest_not_listed_as_table(csv_dir_ref, warehouse_env):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    tables = db_connector.tables(csv_dir_ref)["tables"]
    assert ".dw_etl_manifest.json" not in tables
    assert ".dw_etl_manifest.json.tmp" not in tables


def test_warehouse_manifest_corrupted_fails_loud(csv_dir_ref, warehouse_env):
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    manifest = warehouse_env / "sales" / ".dw_etl_manifest.json"
    manifest.write_text("{broken json", encoding="utf-8")
    with pytest.raises(Exception, match="corrupted"):
        db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_x AS SELECT 1 AS x")


def test_warehouse_concurrent_writes_manifest_consistent(csv_dir_ref, warehouse_env):
    """并行节点并发写：manifest 无锁竞争、条目不丢（回归 WinError 32/5）。"""
    import concurrent.futures

    sqls = [
        f"CREATE TABLE dwd_t{i} AS SELECT {i} AS x" for i in range(12)
    ] + ["CREATE TABLE dws_agg AS SELECT 1 AS y"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(db_connector.execute, [csv_dir_ref] * len(sqls), sqls))
    stats = db_connector.batch_stats(csv_dir_ref)
    expected = {"orders"} | {f"dwd_t{i}" for i in range(12)} | {"dws_agg"}
    assert set(stats) == expected
    # 无 .tmp 残留
    assert not list((warehouse_env / "sales").glob("*.tmp"))


def test_warehouse_rerun_create_after_csv_exists(csv_dir_ref, warehouse_env):
    """重跑场景：DDL 建空表导出 csv 后 imp 节点再 CTAS 同名表不报 View→Table。"""
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders (id INT)")  # DDL 节点：空表
    assert (warehouse_env / "sales" / "dwd_orders.csv").exists()
    # imp 节点：新连接里 csv 已挂成 TEMP VIEW，重建须成功
    db_connector.execute(
        csv_dir_ref, "CREATE OR REPLACE TABLE dwd_orders AS SELECT id, amount FROM orders"
    )
    query = db_connector.query(csv_dir_ref, "SELECT COUNT(*) FROM dwd_orders", limit=1)
    assert query["rows"] == [[3]]


def test_warehouse_orphan_layer_csv_adopted(csv_dir_ref, warehouse_env):
    """孤儿产物收编：上次 manifest 写失败的 layer 前缀 csv 允许重建。"""
    # 模拟上次运行的孤儿：csv 在、manifest 无记录
    (warehouse_env / "sales" / "ods_olist_orders.csv").write_text(
        "id\n999\n", encoding="utf-8"
    )
    db_connector.execute(
        csv_dir_ref, "CREATE OR REPLACE TABLE ods_olist_orders AS SELECT id FROM orders"
    )
    query = db_connector.query(csv_dir_ref, "SELECT COUNT(*) FROM ods_olist_orders", limit=1)
    assert query["rows"] == [[3]]  # 重建覆盖了孤儿内容


def test_warehouse_unprefixed_csv_still_protected(csv_dir_ref, warehouse_env):
    """无 layer 前缀的未知 csv 不收编，仍按源文件保护。"""
    (warehouse_env / "sales" / "manual_export.csv").write_text("a\n1\n", encoding="utf-8")
    with pytest.raises(Exception, match="conflicts with a source file view"):
        db_connector.execute(
            csv_dir_ref, "CREATE OR REPLACE TABLE manual_export AS SELECT 1 AS x"
        )


# --------------------------------------------------------------------------
# DAO 层
# --------------------------------------------------------------------------
def test_warehouse_dao_list_tables_layers(csv_dir_ref, warehouse_env):
    from dataswarm.knowledge.engine.access.business_data.duckdb_impl import DuckdbBusinessDao

    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    db_connector.execute(csv_dir_ref, "CREATE TABLE ads_kpi AS SELECT 1 AS kpi")
    dao = DuckdbBusinessDao(db_ref=csv_dir_ref)
    tables = {t["name"]: t for t in dao.list_tables("sales")}
    assert set(tables) == {"orders", "dwd_orders", "ads_kpi"}
    assert tables["dwd_orders"]["layer"] == "DWD"
    assert tables["ads_kpi"]["layer"] == "ADS"
    assert tables["orders"]["layer"] == "OTHER"
    # csv 目录源：产物表带 csv mtime，源文件表也有自己的 mtime（文件即真相）
    assert tables["dwd_orders"]["last_modified"] != ""
    # 表详情与预览
    assert dao.get_table_detail("sales", "dwd_orders")["row_count"] == 3
    assert dao.preview_table("sales", "ads_kpi")["rows"] == [[1]]


def test_warehouse_dao_database_size(csv_dir_ref):
    from dataswarm.knowledge.engine.access.business_data.duckdb_impl import DuckdbBusinessDao

    dao = DuckdbBusinessDao(db_ref=csv_dir_ref)
    before = dao.list_databases()[0]["size_bytes"]
    assert before > 0  # 源文件 orders.csv 本身占空间
    db_connector.execute(csv_dir_ref, "CREATE TABLE dwd_orders AS SELECT * FROM orders")
    after = dao.list_databases()[0]["size_bytes"]
    assert after > before  # 产物 csv 计入目录总大小


# --------------------------------------------------------------------------
# 单文件/glob csv 源仍走 warehouse（新口径仅限目录源）
# --------------------------------------------------------------------------
def test_single_file_source_still_warehouse(warehouse_env):
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
    from dataswarm.knowledge.engine.common import paths
    from dataswarm.knowledge.engine.access import db_connector as dbc

    single = warehouse_env / "single.csv"
    single.write_text("a\n1\n", encoding="utf-8")
    ref = dbc.build_file_source_ref("csv", str(single), table_name="s")
    connector = DuckDBConnector(
        type("Source", (), {"source_id": "t", "source_type": "csv", "config": {"location": str(single)}})()
    )
    assert connector._is_warehouse_source()
    assert not connector._is_csv_dir_source()
    dbc.execute(ref, "CREATE TABLE dwd_s AS SELECT * FROM s")
    warehouse_dir = paths.get_user_workspace_dir() / "warehouse"
    assert warehouse_dir.exists()
    assert list(warehouse_dir.glob("*.duckdb"))


def test_glob_source_still_warehouse(warehouse_env):
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector

    glob_dir = warehouse_env / "globsrc"
    glob_dir.mkdir()
    (glob_dir / "a.csv").write_text("a\n1\n", encoding="utf-8")
    connector = DuckDBConnector(
        type("Source", (), {"source_id": "t", "source_type": "csv", "config": {"location": str(glob_dir / "*.csv")}})()
    )
    assert connector._is_warehouse_source()
    assert not connector._is_csv_dir_source()


# --------------------------------------------------------------------------
# excel 源 warehouse（与 csv 同链路：物化 + 清单合并 + 实时刷新）
# --------------------------------------------------------------------------
def _make_xlsx(directory, name: str, rows: dict) -> str:
    import pandas as pd

    path = directory / name
    pd.DataFrame(rows).to_excel(path, index=False)
    return str(path)


def _excel_ext_available() -> bool:
    try:
        import duckdb

        conn = duckdb.connect(":memory:")
        try:
            conn.execute("LOAD excel")
            return True
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 —— 扩展缺失时跳过 excel 用例
        return False


@pytest.fixture()
def excel_env(warehouse_env):
    if not _excel_ext_available():
        pytest.skip("duckdb excel extension unavailable")
    directory = warehouse_env / "xl"
    directory.mkdir()
    _make_xlsx(directory, "orders.xlsx", {"id": [1, 2, 3], "amount": [10, 20, 30]})
    from dataswarm.knowledge.engine.access import db_connector as dbc

    return dbc.build_file_source_ref("excel", str(directory))


def test_warehouse_excel_view_and_ctas(excel_env):
    q = db_connector.query(excel_env, 'SELECT COUNT(*) FROM "orders"', limit=1)
    assert q["rows"] == [[3]]
    result = db_connector.execute(
        excel_env, 'CREATE OR REPLACE TABLE "dwd_orders" AS SELECT id, amount * 2 AS amt FROM "orders"'
    )
    assert result["affected_rows"] == 3
    q2 = db_connector.query(excel_env, 'SELECT * FROM "dwd_orders" ORDER BY id', limit=10)
    assert q2["rows"] == [[1, 20], [2, 40], [3, 60]]
    stats = db_connector.batch_stats(excel_env)
    assert set(stats) == {"orders", "dwd_orders"}
    db_connector.execute(excel_env, 'DROP TABLE "dwd_orders"')


def test_warehouse_excel_view_name_collision_rejected(excel_env):
    with pytest.raises(Exception, match="conflicts with a source file view"):
        db_connector.execute(excel_env, 'CREATE OR REPLACE TABLE "orders" AS SELECT 1 AS x')


def test_warehouse_excel_realtime_view_refresh(excel_env, warehouse_env):
    _make_xlsx(warehouse_env / "xl", "extra.xlsx", {"a": [1]})
    tables = db_connector.tables(excel_env)["tables"]
    assert sorted(tables) == ["extra", "orders"]
    (warehouse_env / "xl" / "extra.xlsx").unlink()
    tables = db_connector.tables(excel_env)["tables"]
    assert tables == ["orders"]


def test_warehouse_excel_dao_layers(excel_env):
    from dataswarm.knowledge.engine.access.business_data.duckdb_impl import DuckdbBusinessDao

    db_connector.execute(excel_env, 'CREATE TABLE "dwd_orders" AS SELECT * FROM "orders"')
    dao = DuckdbBusinessDao(db_ref=excel_env)
    tables = {t["name"]: t for t in dao.list_tables("xl")}
    assert set(tables) == {"orders", "dwd_orders"}
    assert tables["dwd_orders"]["layer"] == "DWD"
    assert tables["dwd_orders"]["last_modified"] != ""
    assert tables["orders"]["last_modified"] == ""
    db_connector.execute(excel_env, 'DROP TABLE "dwd_orders"')

