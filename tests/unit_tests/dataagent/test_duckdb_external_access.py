# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only SQL on DuckDB-backed sources may only touch the source's own tables.

Found by the per-source end-to-end run (2026-11-10, case XL-02): the agent read a
workbook sheet with ``read_xlsx('<absolute path>')`` through the query channel.
The same channel returned any file the service could open (``read_text``,
``read_csv``, ``glob``), because DuckDB runs inside the service process.
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError
from dataswarm.knowledge.engine.access.connectors.sql_guard import validate_read_only_sql
from dataswarm.knowledge.engine.access import db_connector as dbc

ALLOWED = [
    'SELECT * FROM "data"',
    'SELECT * FROM "hash:orders:item:*"',
    'SELECT * FROM "sales.area"."订单 ""明细"',
    "SELECT * FROM range(3)",
    "SELECT * FROM unnest([1, 2])",
    "SELECT strftime(d, '%Y/%m') FROM data",
    "SELECT CAST(REPLACE(invoice_date, '/', '-') AS DATE) FROM invoice",
    "SELECT * FROM t WHERE name GLOB 'a*'",
    'DESCRIBE "data"',
    "PRAGMA table_info('data')",
]

BLOCKED = [
    "SELECT * FROM read_text('/etc/passwd')",
    "SELECT * FROM READ_CSV('/x.csv', header = false)",
    "SELECT * FROM read_csv_auto('/x.csv')",
    "SELECT * FROM read_parquet(['/a.parquet', '/b.parquet'])",
    "SELECT * FROM read_xlsx('/a.xlsx', sheet = 'b')",
    "SELECT * FROM '/etc/x.csv'",
    "SELECT * FROM 'orders.parquet'",
    "SELECT * FROM 's3://bucket/x.parquet'",
    "SELECT * FROM glob('/*')",
    "SELECT * FROM sqlite_scan('/x.db', 't')",
    "SELECT * FROM query('SELECT 1')",
    "SELECT * FROM duckdb_secrets()",
    "SELECT getenv('MODEL_API_KEY')",
    "WITH x AS (SELECT * FROM read_blob('/k')) SELECT * FROM x",
    "SELECT * FROM data WHERE a IN (SELECT content FROM read_text('/k'))",
    "DESCRIBE SELECT * FROM read_json_auto('/a.json')",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_source_queries_stay_allowed(sql):
    validate_read_only_sql(sql, source_type="duckdb")


@pytest.mark.parametrize("sql", BLOCKED)
def test_file_environment_and_dynamic_sql_access_is_rejected(sql):
    with pytest.raises(QueryValidationError):
        validate_read_only_sql(sql, source_type="duckdb")


def test_other_dialects_keep_their_own_glob():
    validate_read_only_sql("SELECT * FROM t WHERE name GLOB 'a*'", source_type="sqlite")


def test_file_source_query_cannot_read_a_file_outside_its_data_root(tmp_path, monkeypatch):
    pytest.importorskip("duckdb")
    data = tmp_path / "data"
    data.mkdir()
    (data / "t.csv").write_text("id,name\n1,a\n", encoding="utf-8")
    secret = tmp_path / "outside.env"
    secret.write_text("TOKEN=abc\n", encoding="utf-8")
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(data))
    monkeypatch.setattr(dbc, "_read_config_section", lambda _: {})
    ref = dbc.build_file_source_ref("csv", str(data / "t.csv"))
    assert dbc.query(ref, 'SELECT COUNT(*) FROM "t"', limit=5)["rows"] == [[1]]
    target = str(secret).replace("\\", "/")
    for sql in (f"SELECT * FROM read_text('{target}')", f"SELECT * FROM read_csv('{target}', header = false)"):
        with pytest.raises(Exception, match="outside the data source"):
            dbc.query(ref, sql, limit=5)
