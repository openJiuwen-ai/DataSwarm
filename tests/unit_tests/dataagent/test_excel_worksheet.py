# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Excel sources can name the worksheet to read (per-source run 2026-11-10, case XL-02).

A workbook whose first sheet is a cover page used to expose only that page; the
order rows on the second sheet could not be reached at all.
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
from dataswarm.knowledge.engine.datasource import registry


@pytest.fixture
def workbook(tmp_path, monkeypatch):
    openpyxl = pytest.importorskip("openpyxl")
    from jiuwenswarm.common import utils
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import close_warehouses

    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path / "home"))
    monkeypatch.setattr(utils, "_workspace_base_dir", None)
    yield _save_workbook(openpyxl, tmp_path)
    close_warehouses()


def _save_workbook(openpyxl, tmp_path):
    book = openpyxl.Workbook()
    cover = book.active
    cover.title = "说明"
    cover.append(["说明"])
    cover.append(["本工作簿的数据在“订单”表"])
    orders = book.create_sheet("订单")
    orders.append(["Order ID", "Postal Code", "Sales"])
    orders.append(["CA-1", "05408", 10.5])
    orders.append(["CA-2", "10024", 4.5])
    path = tmp_path / "cover.xlsx"
    book.save(path)
    return path


def _connector(path, **config):
    return DuckDBConnector(SourceDefinition("x", "excel", "x", "duckdb", {"path": str(path), **config}))


@pytest.mark.parametrize("native", [False, True])
def test_chosen_worksheet_is_read(workbook, native):
    connector = _connector(workbook, sheet="订单")
    if not native:
        connector._excel_fallback_used = True
    result = connector.query('SELECT "Order ID", "Postal Code", "Sales" FROM "data" ORDER BY 1')
    if native and connector._excel_fallback_used:
        pytest.skip("duckdb excel extension unavailable offline; pandas path covered separately")
    assert result["rows"] == [["CA-1", "05408", 10.5], ["CA-2", "10024", 4.5]]


def test_without_a_worksheet_the_first_sheet_is_read(workbook):
    result = _connector(workbook).query('SELECT * FROM "data"')
    assert result["columns"] == ["说明"]


def test_connection_test_names_the_sheets_and_rejects_a_missing_one(workbook):
    adapter = registry.get_source_type("excel")
    first = adapter.test_connection({"path": str(workbook)})
    assert first["ok"] is True and first["sheets"] == ["说明", "订单"]
    assert "订单" in first["message"]
    assert adapter.test_connection({"path": str(workbook), "sheet": "订单"})["ok"] is True
    missing = adapter.test_connection({"path": str(workbook), "sheet": "Orders"})
    assert missing["ok"] is False and "available: 说明, 订单" in missing["error"]


def test_worksheet_is_rejected_for_a_directory_source(workbook):
    adapter = registry.get_source_type("excel")
    adapter.validate({"path": str(workbook), "sheet": "订单"})
    with pytest.raises(ValueError, match="single workbook"):
        adapter.validate({"path": str(workbook.parent), "sheet": "订单"})
    assert "sheet" in {field.key for field in adapter.fields}


@pytest.mark.parametrize("first", ["cover", "orders"])
def test_two_sources_on_one_workbook_each_read_their_own_sheet(workbook, monkeypatch, first):
    """Same file, one source pinned to a worksheet: refs and views must not be shared."""
    from dataswarm.knowledge.engine.access import db_connector as dbc

    monkeypatch.setattr(dbc, "_read_config_section", lambda _: {})
    adapter = registry.get_source_type("excel")
    refs = {"cover": adapter.build_ref({"path": str(workbook)}),
            "orders": adapter.build_ref({"path": str(workbook), "sheet": "订单"})}
    assert refs["cover"] != refs["orders"]
    assert refs["cover"] == dbc.build_file_source_ref("excel", str(workbook))  # unchanged without a sheet
    assert dbc.parse_db_ref(refs["orders"])["sheet"] == "订单"
    order = [first, "orders" if first == "cover" else "cover"]
    columns = {}
    for name in order + order:  # second pass hits any cached connection
        table = dbc.tables(refs[name])["tables"][0]
        columns[name] = dbc.query(refs[name], f'SELECT * FROM "{table}" LIMIT 1', limit=1)["columns"]
    assert [c if isinstance(c, str) else c["name"] for c in columns["cover"]] == ["说明"]
    assert "Sales" in [c if isinstance(c, str) else c["name"] for c in columns["orders"]]
