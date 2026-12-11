"""Readers must preserve late text values instead of trusting an early sample."""
import json

import pytest

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector, close_warehouses
from dataswarm.knowledge.engine.access.connectors.sampled_connector import SampledStore, SampledStoreConnector

duckdb = pytest.importorskip("duckdb")


@pytest.fixture(autouse=True)
def isolate_warehouses(tmp_path, monkeypatch):
    from jiuwenswarm.common import utils

    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path / "runtime"))
    monkeypatch.setattr(utils, "_workspace_base_dir", None)
    yield
    close_warehouses()


def reader(kind, path):
    return DuckDBConnector(SourceDefinition(
        "drift", kind, "drift", "duckdb",
        {"location": str(path), "table_name": "data", "sandbox": False},
    ))


@pytest.mark.parametrize("kind", ["csv", "json"])
@pytest.mark.parametrize("directory", [False, True])
def test_late_text_after_default_sample_remains_readable(tmp_path, kind, directory):
    path = tmp_path / f"data.{kind}"
    if kind == "csv":
        path.write_text("id,region,amount\n" + "".join(f"{i},{i},1.5\n" for i in range(25000))
                        + "25000,AB,2.5\n", encoding="utf-8")
    else:
        path.write_text(json.dumps([
            {"id": i, "region": i if i < 25000 else "AB", "amount": 1.5}
            for i in range(25001)
        ]), encoding="utf-8")
    # CSV directory is a warehouse; JSON wildcard is the remote/staged reader path.
    location = tmp_path if directory and kind == "csv" else tmp_path / f"*.{kind}" if directory else path
    conn = reader(kind, location)
    assert conn.test_connection()["ok"]
    assert conn.batch_stats()["data"]["row_count"] == 25001
    assert conn.preview("data", 5)["row_count"] == 5
    rows = conn.query('SELECT region, amount FROM data WHERE id=25000')["rows"]
    assert rows == [["AB" if kind == "csv" else '"AB"', 2.5 if kind == "csv" else 1.5]]
    types = {c["name"]: c["type"] for c in conn.schema("data")["columns"]}
    assert types["id"] == "BIGINT" and types["amount"] == "DOUBLE"


@pytest.mark.parametrize("kind", ["csv", "json", "parquet"])
def test_file_partitions_union_columns_by_name(tmp_path, kind):
    if kind == "csv":
        (tmp_path / "a.csv").write_text("id,amount\n1,1.5\n")
        (tmp_path / "b.csv").write_text("id,amount,region\n2,2.5,AB\n")
    elif kind == "json":
        (tmp_path / "a.json").write_text('[{"id":1,"amount":1.5}]')
        (tmp_path / "b.json").write_text('[{"id":2,"amount":2.5,"region":"AB"}]')
    else:
        with duckdb.connect() as c:
            for name, sql in [("a", "SELECT 1 id, 1.5 amount"), ("b", "SELECT 2 id, 2.5 amount, 'AB' region")]:
                c.execute(f"COPY ({sql}) TO ? (FORMAT PARQUET)", [str(tmp_path / f"{name}.parquet")])
    conn = reader(kind, tmp_path / f"*.{kind}")
    rows = conn.query('SELECT id, region, amount FROM data ORDER BY id')["rows"]
    assert [r[:2] for r in rows] == [[1, None], [2, "AB"]]
    assert sum(float(r[2]) for r in rows) == 4


@pytest.mark.parametrize("force_offline", [False, True])
def test_excel_mixed_cells_and_text_codes_survive_fallback(tmp_path, monkeypatch, force_offline):
    from openpyxl import Workbook

    path = tmp_path / "data.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["id", "region", "postal", "amount"])
    sheet.append([1, 1, "0171", 1.5])
    sheet.append([2, "AB", "NA", 2.5])
    workbook.save(path)
    workbook.close()
    if force_offline:
        execute = duckdb.DuckDBPyConnection.execute

        def unavailable(connection, sql, *args, **kwargs):
            if sql == "LOAD excel":
                raise RuntimeError("excel extension unavailable")
            return execute(connection, sql, *args, **kwargs)

        monkeypatch.setattr(duckdb.DuckDBPyConnection, "execute", unavailable)
    conn = reader("excel", path)
    assert conn.test_connection()["ok"]
    for _ in range(2):
        assert conn.query('SELECT region, postal FROM data ORDER BY id')["rows"] == [["1", "0171"], ["AB", "NA"]]
        assert conn.query('SELECT SUM(amount) FROM data')["rows"] == [[4.0]]
        assert conn.batch_stats()["data"]["row_count"] == 2


@pytest.mark.parametrize("kind", ["mongodb", "redis", "hbase"])
def test_document_scan_widens_types_and_retains_fields_after_sample(kind):
    class Store(SampledStore):
        def list_datasets(self):
            return ["data"]

        def sample(self, dataset, size):
            return [{"id": 1, "region": 1, "amount": 1.5}]

        def scan(self, dataset, filters=None, projection=None, limit=100):
            return [{"id": 1, "region": 1, "amount": 1.5},
                    {"id": 2, "region": "AB", "amount": 2.5, "postal": "0171"}]

    conn = SampledStoreConnector(SourceDefinition("drift", kind, "drift", "sampled", {"sample_size": 1}))
    conn._store = Store()
    assert conn.query('SELECT region, postal FROM data ORDER BY id')["rows"] == [["1", None], ["AB", "0171"]]
    assert conn.query('SELECT SUM(amount) FROM data')["rows"] == [[4.0]]
    # Public schema remains explicitly sampled; it is not rewritten as full-source truth.
    assert conn.infer_schema("data", 1)["columns"][2]["type"] == "BIGINT"


@pytest.mark.parametrize("kind", ["ftp", "hdfs"])
def test_staged_remote_csv_uses_the_same_complete_type_inference(tmp_path, monkeypatch, kind):
    from dataswarm.knowledge.engine.access.connectors.staged_connector import StagedFileConnector, RemoteFetcher

    monkeypatch.setenv("JIUWENSWARM_STAGED_CACHE", str(tmp_path / "cache"))
    content = ("id,region,amount\n" + "".join(f"{i},{i},1.5\n" for i in range(25000))
               + "25000,AB,2.5\n").encode()

    class Fetcher(RemoteFetcher):
        def list_files(self, pattern):
            return [("/data.csv", len(content), 0)]

        def download(self, remote_path, target):
            target.write_bytes(content)

    conn = StagedFileConnector(SourceDefinition("remote", kind, "remote", "staged", {
        "path": "/data.csv", "format": "csv", "table_name": "data",
    }))
    monkeypatch.setattr(conn, "_fetcher", Fetcher)
    try:
        assert conn.test_connection()["ok"]
        assert conn.query('SELECT region,amount FROM data WHERE id=25000')["rows"] == [["AB", 2.5]]
    finally:
        conn.close()
