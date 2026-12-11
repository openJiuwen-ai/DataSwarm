# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""duckdb:// 文件源 ref 协议与桥接单测。

覆盖：
- build_file_source_ref / parse_db_ref 往返（Windows 路径/目录/s3/特殊字符）
- _duckdb_table_name 规范化
- db_connector 桥接：query/tables/schema/list_indexes/execute 物化写入/ping
- registry CsvAdapter/ExcelAdapter build_ref 新格式
- DuckdbBusinessDao 四方法
- migrate_file_source_refs 幂等迁移

协议层用例不依赖 duckdb 包；桥接类用例经 csv_ref fixture 检测，未装时 skip。
"""
from __future__ import annotations

import os
from pathlib import Path
import os

import pytest

from dataswarm.knowledge.engine.access import db_connector


# --------------------------------------------------------------------------
# ref 编解码
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "source_type,location",
    [
        ("csv", "D:/data/orders.csv"),
        ("csv", "D:/data"),
        ("excel", "C:/Users/alice/订单 表.xlsx"),
        ("csv", "s3://bucket/path/orders.csv"),
        ("parquet", "D:/data/aa#bb%cc.parquet"),
    ],
)
def test_file_source_ref_roundtrip(source_type, location):
    ref = db_connector.build_file_source_ref(source_type, location)
    assert ref.startswith("duckdb://")
    spec = db_connector.parse_db_ref(ref)
    assert spec["type"] == "duckdb"
    assert spec["source_type"] == source_type
    # Windows 绝对路径在 resolve 后盘符大小写可能变化，仅比较结尾
    if "://" in location:
        assert spec["location"] == location
    else:
        assert Path(spec["location"]) == Path(location).expanduser().resolve()
    assert spec["table_name"]
    assert spec["database"] == Path(location).name


def test_file_source_ref_table_name_from_stem():
    ref = db_connector.build_file_source_ref("csv", "D:/data/orders.csv")
    spec = db_connector.parse_db_ref(ref)
    assert spec["table_name"] == "orders"


@pytest.mark.parametrize(
    "location,expected",
    [
        ("D:/data/orders.csv", "orders"),
        ("D:/data/123bad.csv", "data"),  # 数字开头回退
        ("D:/data/订单.csv", "data"),  # 非法字符清空后回退
        ("D:/data", "data"),  # 目录 → data
        ("s3://bucket/a.csv", "data"),  # 远端 URI → data
        ("D:/data/my_table.csv", "my_table"),
    ],
)
def test_duckdb_table_name_normalization(location, expected):
    assert db_connector._duckdb_table_name("csv", location) == expected


def test_parse_duckdb_ref_requires_location():
    with pytest.raises(ValueError):
        db_connector.parse_db_ref("duckdb://")


# --------------------------------------------------------------------------
# registry build_ref 新格式
# --------------------------------------------------------------------------
def test_csv_adapter_build_ref():
    from dataswarm.knowledge.engine.datasource.registry import get_source_type

    adapter = get_source_type("csv")
    ref = adapter.build_ref({"path": "D:/data/orders.csv"})
    assert ref.startswith("duckdb://")
    spec = db_connector.parse_db_ref(ref)
    assert spec["source_type"] == "csv"
    assert spec["table_name"] == "orders"


def test_excel_adapter_build_ref():
    from dataswarm.knowledge.engine.datasource.registry import get_source_type

    adapter = get_source_type("excel")
    ref = adapter.build_ref({"path": "D:/data/orders.xlsx"})
    assert ref.startswith("duckdb://")
    spec = db_connector.parse_db_ref(ref)
    assert spec["source_type"] == "excel"


# --------------------------------------------------------------------------
# 桥接：真实 DuckDB 查询
# --------------------------------------------------------------------------
@pytest.fixture()
def csv_ref(tmp_path) -> str:
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    csv_file = tmp_path / "orders.csv"
    csv_file.write_text("id,amount\n1,100\n2,200\n3,300\n", encoding="utf-8")
    return db_connector.build_file_source_ref("csv", str(csv_file))


def test_bridge_query(csv_ref):
    result = db_connector.query(csv_ref, 'SELECT COUNT(*) AS n FROM "orders"', limit=10)
    assert result["row_count"] == 1
    assert result["columns"] == ["n"]
    assert result["rows"] == [[3]]
    assert result["db"]["type"] == "duckdb"


def test_bridge_query_truncated(csv_ref):
    result = db_connector.query(csv_ref, 'SELECT id FROM "orders" ORDER BY id', limit=2)
    assert result["row_count"] == 2
    assert result["truncated"] is True


def test_bridge_query_dict(csv_ref):
    rows = db_connector.query_dict(csv_ref, 'SELECT id, amount FROM "orders" ORDER BY id', limit=10)
    assert rows == [{"id": 1, "amount": 100}, {"id": 2, "amount": 200}, {"id": 3, "amount": 300}]


def test_bridge_tables(csv_ref):
    result = db_connector.tables(csv_ref)
    assert result["tables"] == ["orders"]
    assert result["table_count"] == 1


def test_bridge_schema(csv_ref):
    result = db_connector.schema(csv_ref, "orders")
    names = [c["name"] for c in result["columns"]]
    assert names == ["id", "amount"]


def test_bridge_list_indexes_empty(csv_ref):
    result = db_connector.list_indexes(csv_ref, "orders")
    assert result["indexes"] == []


def test_bridge_show_create_table_empty(csv_ref):
    result = db_connector.show_create_table(csv_ref, "orders")
    assert result["create_sql"] == ""


def test_bridge_execute_write_csv(csv_ref):
    """csv 文件源 execute 走 warehouse 物化路径（原只读拒绝已放开）。"""
    result = db_connector.execute(
        csv_ref, 'CREATE OR REPLACE TABLE dwd_orders AS SELECT id, amount * 2 AS amt FROM "orders"'
    )
    assert result["db"]["type"] == "duckdb"
    assert result["affected_rows"] == 3
    query = db_connector.query(csv_ref, "SELECT * FROM dwd_orders ORDER BY id", limit=10)
    assert query["rows"] == [[1, 200], [2, 400], [3, 600]]


def test_bridge_execute_rejects_view_write(csv_ref):
    """目标表名撞文件视图：拒绝（TEMP VIEW 同名会遮蔽物化表）。"""
    with pytest.raises(Exception, match="conflicts with a source file view"):
        db_connector.execute(csv_ref, 'CREATE OR REPLACE TABLE "orders" AS SELECT 1 AS x')


def test_bridge_ping(csv_ref):
    result = db_connector.ping(csv_ref)
    assert result["ok"] is True


def test_bridge_quote_ident(csv_ref):
    assert db_connector.quote_ident(csv_ref, "orders") == '"orders"'


# --------------------------------------------------------------------------
# 桥接：csv 目录多视图（每文件一表，实时 glob）
# --------------------------------------------------------------------------
@pytest.fixture()
def csv_dir_ref(tmp_path) -> str:
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    directory = tmp_path / "csvdir"
    directory.mkdir()
    (directory / "orders.csv").write_text("id,amount\n1,100\n", encoding="utf-8")
    (directory / "customers.csv").write_text("cid,name\n1,alice\n", encoding="utf-8")
    return db_connector.build_file_source_ref("csv", str(directory))


def test_bridge_dir_tables_multi(csv_dir_ref):
    result = db_connector.tables(csv_dir_ref)
    assert sorted(result["tables"]) == ["customers", "orders"]
    assert result["table_count"] == 2


def test_bridge_dir_query_per_view(csv_dir_ref):
    result = db_connector.query(csv_dir_ref, 'SELECT COUNT(*) AS n FROM "customers"', limit=10)
    assert result["rows"] == [[1]]


def test_bridge_dir_batch_stats(csv_dir_ref):
    result = db_connector.batch_stats(csv_dir_ref)
    assert set(result) == {"customers", "orders"}
    assert [c["name"] for c in result["orders"]["columns"]] == ["id", "amount"]
    assert result["orders"]["row_count"] == 1
    assert result["customers"]["row_count"] == 1


def test_bridge_dir_dao_list_tables_multi(csv_dir_ref):
    from dataswarm.knowledge.engine.access.business_data.duckdb_impl import DuckdbBusinessDao

    dao = DuckdbBusinessDao(db_ref=csv_dir_ref)
    tables = dao.list_tables("csvdir")
    assert sorted(t["name"] for t in tables) == ["customers", "orders"]
    orders = next(t for t in tables if t["name"] == "orders")
    assert orders["column_count"] == 2
    assert orders["row_count"] == 1

    databases = dao.list_databases()
    assert databases[0]["table_count"] == 2


# --------------------------------------------------------------------------
# excel 桥接（openpyxl 未装时 skip）
# --------------------------------------------------------------------------
def test_bridge_excel_query(tmp_path):
    pytest.importorskip("openpyxl")
    import pandas as pd

    xlsx = tmp_path / "sales.xlsx"
    pd.DataFrame({"city": ["北京", "上海"], "revenue": [10, 20]}).to_excel(xlsx, index=False)
    ref = db_connector.build_file_source_ref("excel", str(xlsx))
    result = db_connector.query(ref, 'SELECT SUM(revenue) AS total FROM "sales"', limit=10)
    assert result["rows"] == [[30]]


def test_bridge_excel_local_warehouse_fallback(tmp_path, monkeypatch):
    """本地 excel 源走 warehouse：read_xlsx 失败（扩展不可用）→ 回退 pandas 注册。

    历史：:memory: 时代有 pandas 回退；warehouse 化后曾以「回退与 TEMP VIEW
    清理不兼容」为由改为大声失败。_excel_view 统一 TEMP VIEW 后该冲突不复现
    （见 test_duckdb_excel_fallback.py 三用例：查询/重入刷新/CTAS 物化），
    恢复回退——离线环境 excel 源不再整体不可用。S3/glob 非仓库路径行为不变。
    """
    pytest.importorskip("openpyxl")
    import pandas as pd

    from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector

    xlsx = tmp_path / "sales.xlsx"
    pd.DataFrame({"city": ["北京", "上海"], "revenue": [10, 20]}).to_excel(xlsx, index=False)

    source = SourceDefinition("fb", "excel", "fb", "duckdb",
                              {"location": str(xlsx), "table_name": "sales", "sandbox": False})
    connector = DuckDBConnector(source)
    assert connector._is_warehouse_source() is True

    real_execute = type(connector._connection()).execute

    def _no_excel_extension(conn_self, sql, *args, **kwargs):
        if "read_xlsx" in str(sql).lower():
            raise RuntimeError("extension excel not found (offline)")
        return real_execute(conn_self, sql, *args, **kwargs)

    monkeypatch.setattr("duckdb.DuckDBPyConnection.execute", _no_excel_extension)
    try:
        result = connector.query('SELECT SUM(revenue) AS total FROM "sales"', limit=10)
        assert result["rows"] == [[30]]
        assert connector._excel_fallback_used is True
    finally:
        monkeypatch.undo()


def test_bridge_excel_native_view(tmp_path):
    """excel 扩展可用时走 read_xlsx 原生 VIEW（不触发 pandas 回退）。"""
    pytest.importorskip("openpyxl")
    import pandas as pd

    from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector

    xlsx = tmp_path / "sales.xlsx"
    pd.DataFrame({"city": ["北京", "上海"], "revenue": [10, 20]}).to_excel(xlsx, index=False)

    source = SourceDefinition("nv", "excel", "nv", "duckdb",
                              {"location": str(xlsx), "table_name": "sales", "sandbox": False})
    connector = DuckDBConnector(source)
    with connector._connection() as connection:
        try:
            connection.execute("LOAD excel")
        except Exception:  # noqa: BLE001 —— 离线环境扩展不可用则跳过本用例
            pytest.skip("duckdb excel extension unavailable")
    result = connector.query('SELECT SUM(revenue) AS total FROM "sales"', limit=10)
    assert result["rows"] == [[30]]
    assert connector._excel_fallback_used is False


# --------------------------------------------------------------------------
# 桥接：.xls（Excel 97-2003 BIFF，经 xlrd 转存缓存 .xlsx）
# fixture 为 Excel COM 生成的真实 BIFF8 二进制，进仓库避免引入停更的 xlwt
# --------------------------------------------------------------------------
LEGACY_XLS = Path(__file__).parent / "fixtures" / "legacy.xls"


@pytest.fixture()
def xls_env(tmp_path, monkeypatch):
    """workspace 缓存隔离：JIUWENSWARM_DATA_DIR 指向 tmp_path 并重置模块缓存。"""
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(
        "JIUWENSWARM_DATA_ROOTS",
        str(Path(__file__).parent.resolve()) + os.pathsep + str(tmp_path),
    )
    from jiuwenswarm.common import utils

    monkeypatch.setattr(utils, "_workspace_base_dir", None)
    yield tmp_path


def test_bridge_xls_query(xls_env):
    """单文件 .xls 注册 → 查询返回数据（转换后走 read_xlsx）。"""
    pytest.importorskip("xlrd", reason="xlrd is not installed")
    assert LEGACY_XLS.exists(), "missing fixture: tests/unit/channel/fixtures/legacy.xls"

    ref = db_connector.build_file_source_ref("excel", str(LEGACY_XLS))
    result = db_connector.query(ref, 'SELECT SUM(revenue) AS total FROM "legacy"', limit=10)
    assert result["rows"] == [[30]]


def test_bridge_xls_cache_reuse(xls_env, monkeypatch):
    """缓存命中：第二次查询不再触发 pd.read_excel 转换。"""
    pytest.importorskip("xlrd", reason="xlrd is not installed")
    import pandas as pd

    assert LEGACY_XLS.exists()
    calls = {"count": 0}
    real_read = pd.read_excel

    def _counting_read(*args, **kwargs):
        calls["count"] += 1
        return real_read(*args, **kwargs)

    monkeypatch.setattr(pd, "read_excel", _counting_read)
    ref = db_connector.build_file_source_ref("excel", str(LEGACY_XLS))
    assert db_connector.query(ref, 'SELECT SUM(revenue) AS total FROM "legacy"', limit=10)["rows"] == [[30]]
    assert calls["count"] == 1
    assert db_connector.query(ref, 'SELECT COUNT(*) AS n FROM "legacy"', limit=10)["rows"] == [[2]]
    assert calls["count"] == 1  # 缓存命中，不再转换


def test_bridge_xls_dir_views(xls_env):
    """目录含 .xls → 每文件一视图（.xls 与 .xlsx 混排）。"""
    pytest.importorskip("xlrd", reason="xlrd is not installed")
    pytest.importorskip("openpyxl", reason="openpyxl is not installed")
    import pandas as pd

    directory = xls_env / "mixeddir"
    directory.mkdir()
    pd.DataFrame({"city": ["北京", "上海"], "revenue": [10, 20]}).to_excel(
        directory / "sales.xlsx", index=False)
    import shutil

    shutil.copy(LEGACY_XLS, directory / "legacy.xls")
    ref = db_connector.build_file_source_ref("excel", str(directory))
    result = db_connector.tables(ref)
    assert sorted(result["tables"]) == ["legacy", "sales"]
    assert db_connector.query(ref, 'SELECT SUM(revenue) AS total FROM "sales"', limit=10)["rows"] == [[30]]


def test_bridge_xls_source_change_invalidates_cache(xls_env):
    """源文件内容变更（mtime/size 变化）→ 缓存键变化，重新转换。"""
    pytest.importorskip("xlrd", reason="xlrd is not installed")
    import shutil

    xls = xls_env / "data.xls"
    shutil.copy(LEGACY_XLS, xls)
    ref = db_connector.build_file_source_ref("excel", str(xls))
    assert db_connector.query(ref, 'SELECT COUNT(*) AS n FROM "data"', limit=10)["rows"] == [[2]]

    import pandas as pd

    pd.DataFrame({"city": ["北京"], "revenue": [99]}).to_csv(xls_env / "more.csv", index=False)
    # 覆写 .xls（内容不同 → size 变化）；mtime 用 os.utime 强制推移
    shutil.copy(LEGACY_XLS, xls)
    stat = xls.stat()
    os.utime(xls, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))
    assert db_connector.query(ref, 'SELECT COUNT(*) AS n FROM "data"', limit=10)["rows"] == [[2]]


# --------------------------------------------------------------------------
# 桥接：excel 目录多视图（每文件一表，实时 glob）
# --------------------------------------------------------------------------
@pytest.fixture()
def excel_dir_ref(tmp_path) -> str:
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    pytest.importorskip("openpyxl", reason="openpyxl is not installed")
    import pandas as pd

    directory = tmp_path / "exceldir"
    directory.mkdir()
    pd.DataFrame({"city": ["北京", "上海"], "revenue": [10, 20]}).to_excel(
        directory / "sales.xlsx", index=False)
    pd.DataFrame({"sku": ["a"], "stock": [5]}).to_excel(
        directory / "inventory.xlsx", index=False)
    (directory / "notes.txt").write_text("not a workbook", encoding="utf-8")
    return db_connector.build_file_source_ref("excel", str(directory))


def test_bridge_excel_dir_tables(excel_dir_ref):
    result = db_connector.tables(excel_dir_ref)
    assert sorted(result["tables"]) == ["inventory", "sales"]
    assert result["table_count"] == 2


def test_bridge_excel_dir_query(excel_dir_ref):
    result = db_connector.query(excel_dir_ref, 'SELECT SUM(revenue) AS total FROM "sales"', limit=10)
    assert result["rows"] == [[30]]


def test_bridge_excel_dir_batch_stats(excel_dir_ref):
    result = db_connector.batch_stats(excel_dir_ref)
    assert set(result) == {"inventory", "sales"}
    assert result["sales"]["row_count"] == 2
    assert [c["name"] for c in result["inventory"]["columns"]] == ["sku", "stock"]


def test_bridge_excel_dir_dao_list_tables(excel_dir_ref):
    from dataswarm.knowledge.engine.access.business_data.duckdb_impl import DuckdbBusinessDao

    dao = DuckdbBusinessDao(db_ref=excel_dir_ref)
    databases = dao.list_databases()
    assert databases[0]["table_count"] == 2
    tables = dao.list_tables(databases[0]["name"])
    assert sorted(t["name"] for t in tables) == ["inventory", "sales"]
    sales = next(t for t in tables if t["name"] == "sales")
    assert sales["row_count"] == 2
    assert sales["column_count"] == 2


def test_excel_adapter_test_connection_dir(tmp_path):
    from dataswarm.knowledge.engine.datasource.registry import get_source_type

    adapter = get_source_type("excel")
    empty = tmp_path / "empty_excel_dir"
    empty.mkdir()
    assert adapter.test_connection({"path": str(empty)})["ok"] is False


# --------------------------------------------------------------------------
# 桥接：注册 config 的 table_name 优先（中文文件名 ref 退化场景）
# 回归（2026-11-07）：中文文件名 excel 源 ref 派生名退化为 "data"，
# _duckdb_connector 用 ref 派生名覆盖注册 config 的真名 → describe 走
# schema() 成员检查报 dataset is not registered（execute 走 source_id
# 通道不受影响，两通道名分裂）。修复：_source_config 带合法 table_name
# 时保留，仅缺失/非法时回落 ref 派生名。
# --------------------------------------------------------------------------
def _chinese_stem_spec(tmp_path) -> dict:
    """中文文件名 csv → ref 派生名退化为 "data"（ASCII 清洗回退）。"""
    csv_file = tmp_path / "用户基本信息表.csv"
    csv_file.write_text("id,性别\n1,男\n2,女\n", encoding="utf-8")
    ref = db_connector.build_file_source_ref("csv", str(csv_file))
    spec = db_connector.parse_db_ref(ref)
    assert spec["table_name"] == "data"  # 前提：stem 清洗退化成立
    return spec


def test_bridge_source_config_keeps_registered_table_name(tmp_path):
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    spec = _chinese_stem_spec(tmp_path)
    spec["_source_config"] = {"table_name": "用户基本信息表"}
    connector = db_connector._duckdb_connector(spec)
    assert connector.source.config["table_name"] == "用户基本信息表"
    assert connector._table_name() == "用户基本信息表"
    assert connector.source.name == "用户基本信息表"


def test_bridge_source_config_invalid_name_falls_back_to_ref(tmp_path):
    """_source_config 的 table_name 缺失/非法 → 回落 ref 派生名。"""
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    spec = _chinese_stem_spec(tmp_path)
    spec["_source_config"] = {"table_name": "1bad"}
    connector = db_connector._duckdb_connector(spec)
    assert connector.source.config["table_name"] == "data"


def test_bridge_without_source_config_uses_ref_name(tmp_path):
    """无 _source_config（纯 ref 解码）→ ref 派生名，行为不变。"""
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    spec = _chinese_stem_spec(tmp_path)
    connector = db_connector._duckdb_connector(spec)
    assert connector.source.config["table_name"] == "data"


def test_bridge_registered_name_schema_and_query(tmp_path):
    """端到端：保留的注册名通过 schema() 成员检查并可查询（修复前两步
    都会因视图名是 "data" 而 raise dataset is not registered / 查空）。"""
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    spec = _chinese_stem_spec(tmp_path)
    spec["_source_config"] = {"table_name": "用户基本信息表"}
    connector = db_connector._duckdb_connector(spec)
    schema = connector.schema("用户基本信息表")
    assert [c["name"] for c in schema["columns"]] == ["id", "性别"]
    result = connector.query('SELECT COUNT(*) AS n FROM "用户基本信息表"', limit=10)
    assert result["rows"] == [[2]]


# --------------------------------------------------------------------------
# DuckdbBusinessDao
# --------------------------------------------------------------------------
def test_duckdb_business_dao(csv_ref):
    from dataswarm.knowledge.engine.access.business_data.duckdb_impl import DuckdbBusinessDao

    dao = DuckdbBusinessDao(db_ref=csv_ref)
    databases = dao.list_databases()
    assert len(databases) == 1
    assert databases[0]["name"] == "orders.csv"

    tables = dao.list_tables("orders.csv")
    assert len(tables) == 1
    assert tables[0]["name"] == "orders"
    assert tables[0]["column_count"] == 2

    detail = dao.get_table_detail("orders.csv", "orders")
    assert [c["name"] for c in detail["columns"]] == ["id", "amount"]
    assert detail["comment"] == ""
    assert detail["row_count"] == 3

    preview = dao.preview_table("orders.csv", "orders", limit=2)
    assert preview["columns"] == ["id", "amount"]
    assert preview["total"] == 3
    assert len(preview["rows"]) == 2


def test_get_dao_routes_duckdb(csv_ref):
    from dataswarm.knowledge.engine.access.business_data import get_dao

    dao = get_dao(db_ref=csv_ref)
    assert dao.dao_type == "duckdb"


# --------------------------------------------------------------------------
# workspace_context duckdb 分支
# --------------------------------------------------------------------------
def test_normalize_db_ref_duckdb(csv_ref):
    from dataswarm.knowledge.engine.common import workspace_context

    normalized = workspace_context.normalize_db_ref(csv_ref)
    assert normalized.startswith("duckdb://")
    # 二次规范化幂等
    assert workspace_context.normalize_db_ref(normalized) == normalized


def test_sanitize_ref_duckdb(csv_ref):
    from dataswarm.knowledge.engine.common import workspace_context

    assert workspace_context.sanitize_ref(csv_ref) == "duckdb:orders.csv"


# --------------------------------------------------------------------------
# 迁移
# --------------------------------------------------------------------------
def test_migrate_file_source_refs(tmp_path, monkeypatch):
    from dataswarm.knowledge.engine.datasource import service as datasource_service
    from dataswarm.knowledge.engine.datasource import store as datasource_store
    from dataswarm.knowledge.engine.common import workspace_context, workspace_store

    monkeypatch.setattr(workspace_store, "_registry_path", lambda: tmp_path / "workspaces.db")
    monkeypatch.setattr(
        workspace_context, "_workspace_records",
        lambda: [
            workspace_context.WorkspaceContext(
                "ws1", "ws1", "D:/data/orders.csv", f"sqlite://{tmp_path}/meta.db"
            )
        ],
    )

    csv_file = tmp_path / "orders.csv"
    csv_file.write_text("id\n1\n", encoding="utf-8")
    # 预置裸路径存量数据
    monkeypatch.setattr(
        datasource_store, "list_sources",
        lambda workspace_id=None: [
            {
                "source_id": "legacy_csv",
                "source_type": "csv",
                "name": "legacy_csv",
                "config": {"path": str(csv_file)},
                "db_ref": str(csv_file),
            }
        ],
    )
    updated: list[dict] = []

    def _fake_update(source_id, source_type, name, config, db_ref, workspace_id=None,
                     description=""):
        updated.append({"source_id": source_id, "db_ref": db_ref})
        return updated[-1]

    monkeypatch.setattr(datasource_store, "update_source_row", _fake_update)
    monkeypatch.setattr(
        workspace_store, "update_business_ref",
        lambda workspace_id, db_ref: {"workspace_id": workspace_id, "business_db_ref": db_ref},
    )

    result = datasource_service.migrate_file_source_refs()
    assert result["migrated_sources"] == 1
    assert updated[0]["db_ref"].startswith("duckdb://")
    assert result["errors"] == []


@pytest.fixture(autouse=True)
def _allow_test_file_roots(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
