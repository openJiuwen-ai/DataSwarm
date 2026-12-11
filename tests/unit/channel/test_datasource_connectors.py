# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

import json

import pytest

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
from dataswarm.knowledge.engine.access.connectors.errors import FileAccessError, QueryValidationError
from dataswarm.knowledge.engine.access.connectors.paths import resolve_local_path
from dataswarm.knowledge.engine.access.connectors.sql_guard import validate_read_only_sql
from dataswarm.knowledge.engine.access.connectors.sqlalchemy_connector import SQLAlchemyConnector


def test_read_only_sql_guard():
    assert validate_read_only_sql("  SELECT 1; ") == "SELECT 1"
    with pytest.raises(QueryValidationError):
        validate_read_only_sql("DROP TABLE users")
    with pytest.raises(QueryValidationError):
        validate_read_only_sql("SELECT 1; SELECT 2")


# --------------------------------------------------------------------------
# 方言收敛批次 2-G9：只读护栏按 source_type 查 registry 选解析方言
# --------------------------------------------------------------------------
def test_read_only_sql_guard_dialect_aware():
    """MySQL 协议族反引号标识符此前被 duckdb 方言 ParseError 误拒。"""
    sql = "SELECT `cnt` FROM `biz`.`tbl` LIMIT 1"
    assert validate_read_only_sql(sql, source_type="mysql") == sql
    assert validate_read_only_sql(sql, source_type="doris") == sql
    assert validate_read_only_sql('SELECT "x" FROM t', source_type="postgresql") == 'SELECT "x" FROM t'
    # 写语句跨方言仍拒绝
    with pytest.raises(QueryValidationError):
        validate_read_only_sql("DELETE FROM `t`", source_type="mysql")
    # 默认（duckdb）行为不变
    assert validate_read_only_sql("SELECT 1") == "SELECT 1"


def test_read_only_sql_guard_allows_keywords_and_semicolon_literals():
    assert validate_read_only_sql("SELECT 'DROP', 'a;b'") == "SELECT 'DROP', 'a;b'"


def test_local_path_allows_absolute_paths_outside_data_roots(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    allowed = tmp_path / "orders.csv"
    allowed.write_text("id\n1\n", encoding="utf-8")
    assert resolve_local_path("orders.csv") == allowed.resolve()
    outside = tmp_path.parent / "external-orders.csv"
    assert resolve_local_path(str(outside), must_exist=False) == outside.resolve()
    with pytest.raises(FileAccessError):
        resolve_local_path("../external-orders.csv", must_exist=False)


def test_duckdb_missing_dependency_is_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    (tmp_path / "events.json").write_text("[]", encoding="utf-8")
    source = SourceDefinition(
        source_id="events",
        source_type="json",
        name="events",
        engine="duckdb",
        config={"location": str(tmp_path / "events.json"), "table_name": "events"},
    )
    result = DuckDBConnector(source).test_connection()
    if result["ok"]:
        pytest.skip("DuckDB is installed in this environment")
    assert "DuckDB is not installed" in result["error"]


def _csv_dir_source(tmp_path, monkeypatch, files: dict[str, str]):
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    directory = tmp_path / "csvdir"
    directory.mkdir()
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8")
    return SourceDefinition(
        source_id="csvdir",
        source_type="csv",
        name="csvdir",
        engine="duckdb",
        config={"path": str(directory)},
    )


def test_duckdb_csv_directory_one_view_per_file(tmp_path, monkeypatch):
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    source = _csv_dir_source(
        tmp_path,
        monkeypatch,
        {"orders.csv": "id,amount\n1,100\n", "customers.csv": "cid,name\n1,alice\n"},
    )
    connector = DuckDBConnector(source)

    catalog = connector.catalog()
    assert [d["name"] for d in catalog["datasets"]] == ["customers", "orders"]

    schema = connector.schema("orders")
    assert [c["name"] for c in schema["columns"]] == ["id", "amount"]

    preview = connector.preview("customers", limit=10)
    assert preview["rows"] == [[1, "alice"]]

    batch = connector.batch_stats()
    assert set(batch) == {"customers", "orders"}
    assert len(batch["orders"]["columns"]) == 2
    assert batch["orders"]["row_count"] == 1
    assert batch["customers"]["row_count"] == 1


def test_duckdb_csv_directory_realtime_sensing(tmp_path, monkeypatch):
    """目录新增 csv 文件后，下一次 catalog/query 立即可见（无缓存）。"""
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    source = _csv_dir_source(tmp_path, monkeypatch, {"orders.csv": "id\n1\n"})
    connector = DuckDBConnector(source)
    assert [d["name"] for d in connector.catalog()["datasets"]] == ["orders"]

    (tmp_path / "csvdir" / "payments.csv").write_text("pid\n9\n", encoding="utf-8")
    assert [d["name"] for d in connector.catalog()["datasets"]] == ["orders", "payments"]
    assert connector.query('SELECT COUNT(*) FROM "payments"', limit=1)["rows"] == [[1]]


def test_duckdb_csv_directory_empty_catalog_but_query_fails(tmp_path, monkeypatch):
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    source = _csv_dir_source(tmp_path, monkeypatch, {})
    connector = DuckDBConnector(source)

    assert connector.catalog()["datasets"] == []

    from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError

    with pytest.raises(ConnectorError, match="no csv files"):
        connector.query("SELECT 1")


def test_duckdb_csv_directory_view_name_fallback_and_conflict(tmp_path, monkeypatch):
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    source = _csv_dir_source(
        tmp_path,
        monkeypatch,
        {"订单.csv": "id\n1\n", "123bad.csv": "id\n2\n"},
    )
    # 中文 stem 与数字开头 stem 清洗后都回退 data，冲突加 _2（sorted 顺序稳定）
    catalog = DuckDBConnector(source).catalog()
    assert [d["name"] for d in catalog["datasets"]] == ["data", "data_2"]


def test_duckdb_csv_directory_new_file_after_prepare_is_visible(tmp_path, monkeypatch):
    """_prepare 后新增文件，重新查询拿到新视图——视图集每次调用重建。"""
    pytest.importorskip("duckdb", reason="DuckDB is not installed")
    source = _csv_dir_source(tmp_path, monkeypatch, {"orders.csv": "id\n1\n"})
    connector = DuckDBConnector(source)
    assert connector.query('SELECT COUNT(*) FROM "orders"', limit=1)["rows"] == [[1]]

    (tmp_path / "csvdir" / "items.csv").write_text("id\n5\n", encoding="utf-8")
    assert connector.query('SELECT COUNT(*) FROM "items"', limit=1)["rows"] == [[1]]


def test_sqlalchemy_sqlite_query(tmp_path):
    database = tmp_path / "events.db"
    source = SourceDefinition(
        source_id="events",
        source_type="sqlite",
        name="events",
        engine="sqlalchemy",
        config={"path": str(database)},
    )
    import sqlite3

    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE events (id INTEGER, payload TEXT)")
        connection.executemany(
            "INSERT INTO events VALUES (?, ?)",
            [(1, json.dumps({"ok": True})), (2, json.dumps({"ok": False}))],
        )
    result = SQLAlchemyConnector(source).query("SELECT id, payload FROM events", limit=1)
    assert result["columns"] == ["id", "payload"]
    assert result["row_count"] == 1
    assert result["truncated"] is True


# --------------------------------------------------------------------------
# P1-3：preview 标识符引号按方言（MySQL 协议族反引号）
# --------------------------------------------------------------------------
def test_quote_dataset_mysql_family_uses_backtick():
    """MySQL 协议族（双引号=字符串字面量）preview 必须用反引号。"""
    for source_type in ("mysql", "doris", "mariadb", "starrocks"):
        source = SourceDefinition(
            source_id="s",
            source_type=source_type,
            name="s",
            engine="sqlalchemy",
            config={"database": "db"},
        )
        assert SQLAlchemyConnector(source)._quote_dataset("db.tbl") == "`db`.`tbl`"


def test_quote_dataset_other_dialects_keep_double_quote():
    """pg/sqlite 等保持双引号（ANSI 标识符）。"""
    source = SourceDefinition(
        source_id="s",
        source_type="postgresql",
        name="s",
        engine="sqlalchemy",
        config={"database": "db"},
    )
    assert SQLAlchemyConnector(source)._quote_dataset("db.tbl") == '"db"."tbl"'


def test_quote_dataset_invalid_name_rejected():
    source = SourceDefinition(
        source_id="s",
        source_type="mysql",
        name="s",
        engine="sqlalchemy",
        config={"database": "db"},
    )

    from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError

    with pytest.raises(ConnectorError):
        SQLAlchemyConnector(source)._quote_dataset("db; DROP TABLE x")


# --------------------------------------------------------------------------
# P1-4：凭据更新后 Engine 缓存失效
# --------------------------------------------------------------------------
def test_update_source_invalidates_engine_cache(monkeypatch):
    """UI 改数据源后 connector 的 Engine 池必须重建（否则 preview 用旧凭据）。"""
    from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector as sa
    from dataswarm.knowledge.engine.datasource import service as ds_service

    disposed = []
    monkeypatch.setattr(
        sa,
        "_ENGINE_CACHE",
        {("src1", 1): type("_FakeEngine", (), {"dispose": staticmethod(lambda: disposed.append("src1"))})()},
    )
    monkeypatch.setattr(
        "dataswarm.knowledge.engine.datasource.service.db_connector.invalidate_source_credentials_cache",
        lambda: None,
        raising=False,
    )
    ds_service._invalidate_creds_cache()
    assert disposed == ["src1"]
    assert sa._ENGINE_CACHE == {}


def test_sql_service_accepts_source_id(recording_connector):
    from dataswarm.knowledge.engine.sql import service

    recording_connector.query_result = {
        "ok": True,
        "rows": [[1]],
        "columns": ["id"],
        "row_count": 1,
        "truncated": False,
        "elapsed_ms": 1,
    }
    result = service.run_sql(None, "SELECT id FROM t", source_id="orders")
    assert result["ok"] is True
    assert result["source_id"] == "orders"
    assert result["rows"] == [[1]]
    assert recording_connector.query_calls == [("SELECT id FROM t", 100)]


# --------------------------------------------------------------------------
# F-089（2026-11-08）：redis 采样上限截断必须显式可见——静默丢数据是采样截断
# 的最坏形态。上限处从同一游标再探一个键判断截断，恰好扫满不算截断。
# --------------------------------------------------------------------------
class _FakeRedisClient:
    def __init__(self, keys):
        self._keys = list(keys)

    def scan_iter(self, match=None, count=None, _type=None):
        return iter(list(self._keys))


def _redis_store(keys, max_keys):
    from dataswarm.knowledge.engine.access.connectors.sampled_connector import RedisStore

    store = RedisStore.__new__(RedisStore)  # 跳过 __init__ 的真实 redis 连接
    store._max_keys = max_keys
    store.truncation_events = {}
    store._client = _FakeRedisClient(keys)
    return store


def test_redis_scan_keys_truncated_when_more_keys_than_cap():
    store = _redis_store([f"order:{i}" for i in range(5)], max_keys=3)
    keys, truncated = store._scan_keys("order:*", limit=100)
    assert keys == ["order:0", "order:1", "order:2"]
    assert truncated is True


def test_redis_scan_keys_not_truncated_when_fewer_keys():
    store = _redis_store(["order:0", "order:1"], max_keys=3)
    keys, truncated = store._scan_keys("order:*", limit=100)
    assert len(keys) == 2
    assert truncated is False


def test_redis_scan_keys_exactly_cap_is_complete_not_truncated():
    store = _redis_store([f"order:{i}" for i in range(3)], max_keys=3)
    keys, truncated = store._scan_keys("order:*", limit=100)
    assert len(keys) == 3
    assert truncated is False


def test_redis_scan_keys_limit_smaller_than_max_keys():
    # limit（调用方请求）比 max_keys 更小时，以 limit 为准且不涉源侧截断
    store = _redis_store([f"order:{i}" for i in range(5)], max_keys=5000)
    keys, truncated = store._scan_keys("order:*", limit=3)
    assert len(keys) == 3
    assert truncated is True


def _redis_query_connector(max_keys=100, materialize_limit=100):
    from dataswarm.knowledge.engine.access.connectors.sampled_connector import SampledStoreConnector

    class Pipeline:
        def __init__(self):
            self.keys = []

        def hgetall(self, key):
            self.keys.append(key)

        def execute(self):
            return [{"amount": "1"} for _ in self.keys]

    class Client:
        datasets = {"big:*": ["b1", "b2", "b3"], "small:*": ["s1"]}

        def scan_iter(self, match=None, count=None, _type=None):
            return iter(self.datasets[match])

        def pipeline(self, transaction=False):
            return Pipeline()

    store = _redis_store([], max_keys)
    store._client = Client()
    store._datasets = ["hash:big:*", "hash:small:*"]
    connector = SampledStoreConnector(
        SourceDefinition(
            source_id="redis",
            source_type="redis",
            name="Redis",
            engine="sampled",
            config={"sample_size": 1, "materialize_limit": materialize_limit},
        )
    )
    connector._store = store
    return connector


def test_redis_schema_sampling_does_not_report_query_truncation():
    connector = _redis_query_connector()
    result = connector.query('SELECT COUNT(*) FROM "hash:big:*"')
    assert result["rows"] == [[3]]
    assert "sample_truncated" not in result


def test_redis_truncation_does_not_leak_to_unrelated_or_later_complete_query():
    connector = _redis_query_connector(max_keys=2)
    result = connector.query('SELECT COUNT(*) FROM "hash:big:*"')
    assert result["rows"] == [[2]]
    assert result["sample_truncated"] == ["hash:big:*"]
    assert "sample_truncated" not in connector.query('SELECT COUNT(*) FROM "hash:small:*"')
    connector._store._client.datasets = {"big:*": ["b1"], "small:*": ["s1"]}
    result = connector.query('SELECT COUNT(*) FROM "hash:big:*"')
    assert result["rows"] == [[1]]
    assert "sample_truncated" not in result


def test_redis_materialize_limit_is_not_mislabeled_as_max_keys():
    connector = _redis_query_connector(materialize_limit=1)
    result = connector.query('SELECT COUNT(*) FROM "hash:big:*"')
    assert result["materialize_truncated"] == ["hash:big:*"]
    assert "sample_truncated" not in result


@pytest.mark.parametrize(
    "max_keys,materialize_limit,kind", [(2, 100, "sample"), (100, 1, "materialize")]
)
def test_sql_service_preserves_input_truncation_for_aggregate(
    monkeypatch, max_keys, materialize_limit, kind
):
    from dataswarm.knowledge.engine.sql import service
    from tests.unit.channel.conftest import use_connector_for_source

    connector = _redis_query_connector(
        max_keys=max_keys, materialize_limit=materialize_limit
    )
    use_connector_for_source(monkeypatch, connector, "redis", connector.source.config)
    result = service.run_sql(
        None, 'SELECT SUM(CAST(amount AS INTEGER)) FROM "hash:big:*"', source_id="redis"
    )
    assert result["ok"] and result["rows"] == [[min(max_keys, materialize_limit, 3)]]
    assert (
        result["truncated"] is False
    )  # 聚合只有一行，不能把输入截断混入输出行数标记。
    assert result[f"{kind}_truncated"] == ["hash:big:*"]
    if kind == "sample":
        assert result["sample_truncated_keys"] == {"hash:big:*": 2}
        assert result["sample_limit"] == 2
        assert "总数未知" in result["sample_truncated_hint"]
        assert "不代表全量" in result["sample_truncated_hint"]
    else:
        assert result["materialize_limit"] == 1


def test_redis_default_cap_reports_partial_9994_key_population(monkeypatch):
    from dataswarm.knowledge.engine.access.connectors.sampled_connector import RedisStore
    from dataswarm.knowledge.engine.sql import service
    from tests.unit.channel.conftest import use_connector_for_source

    connector = _redis_query_connector(
        max_keys=RedisStore.DEFAULT_MAX_KEYS, materialize_limit=50_000
    )
    connector._store._client.datasets = {"big:*": [f"key:{i}" for i in range(9994)]}
    use_connector_for_source(monkeypatch, connector, "redis", connector.source.config)
    result = service.run_sql(
        None, 'SELECT COUNT(*) FROM "hash:big:*"', source_id="redis"
    )
    assert result["rows"] == [[5000]]
    assert result["sample_truncated_keys"] == {"hash:big:*": 5000}
    assert result["sample_limit"] == 5000
    assert "总数未知" in result["sample_truncated_hint"]


def test_sql_service_complete_input_has_no_sampling_warning(monkeypatch):
    from dataswarm.knowledge.engine.sql import service
    from tests.unit.channel.conftest import use_connector_for_source

    connector = _redis_query_connector(max_keys=3)
    use_connector_for_source(monkeypatch, connector, "redis", connector.source.config)
    result = service.run_sql(
        None, 'SELECT COUNT(*) FROM "hash:big:*"', source_id="redis"
    )
    assert result["rows"] == [[3]]
    assert "sample_truncated" not in result
