# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""用真实 DuckDB 文件覆盖保存配置、工作空间浏览和 SQL 分析链路。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys

import pytest

pytest.importorskip("duckdb")

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "duckdb_native_acceptance", ROOT / "tests/acceptance/datasource/duckdb_native/verify_gates.py")
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)


@pytest.fixture
def native_source(tmp_path):
    with acceptance.isolated_runtime(tmp_path) as harness:
        harness.lifecycle()
        yield harness


def test_saved_native_source_browses_all_schemas_views_and_quoted_names(native_source):
    result = native_source.browsing()
    assert result["tables_and_views"] == 4 and result["schemas"] == 3


def test_native_analysis_matches_independent_decimal_baseline(native_source):
    assert native_source.analysis()["questions"] == 5


def test_native_snapshot_and_candidates_preserve_metadata_and_are_idempotent(native_source):
    assert native_source.knowledge()["persisted_candidates"] > 0


def test_public_write_routes_do_not_change_native_file(native_source):
    assert native_source.read_only()["file_sha256_unchanged"] is True


def test_public_connector_cli_queries_native_file(native_source, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["db_connector", "--action", "query", "--db-ref", native_source.ref,
                                     "--sql", f"SELECT COUNT(*) AS n FROM {acceptance.FACT}"])
    with native_source.scope():
        assert native_source.dbc.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["columns"] == ["n"] and result["rows"] == [[240]]


def test_native_identity_normalizes_relative_path_and_rejects_cross_workspace_ref(native_source):
    from dataswarm.knowledge.engine.datasource import registry

    relative = registry.get_source_type("duckdb").build_ref({"location": native_source.path.name})
    assert relative == native_source.ref
    native_source.ws.create_workspace("Unbound", workspace_id="unbound")
    with pytest.raises(native_source.wc.WorkspaceBusinessNotBound):
        native_source.wc.validate_ref_in_workspace("unbound", "business", native_source.ref)
    native_source.ws.update_business_ref("unbound", "sqlite://other.db")
    with pytest.raises(native_source.wc.WorkspaceRefNotAllowed):
        native_source.wc.validate_ref_in_workspace("unbound", "business", native_source.ref)


def test_native_schema_gap_uses_bare_name_and_preserves_schema_identity(native_source):
    import duckdb
    from dataswarm.knowledge.engine.databases import service

    with duckdb.connect(str(native_source.path)) as connection:
        connection.execute("CREATE TABLE main.dwd_orders (order_id INTEGER)")
        connection.execute("CREATE TABLE sales.dwd_orders (order_id INTEGER)")
    with native_source.scope():
        result = service.schema_gap_analysis(native_source.ref, layers="DWD,DWS")
    assert result["ok"] is True
    assert result["gap"]["DWD"] == {
        "count": 2, "tables": ['"main"."dwd_orders"', '"sales"."dwd_orders"'], "missing": False}
    assert result["gap"]["DWS"]["missing"] is True


@pytest.mark.parametrize("kind", ["missing", "directory", "invalid"])
def test_native_connection_rejects_invalid_files_without_creating_them(tmp_path, kind):
    from dataswarm.knowledge.engine.datasource import service

    with acceptance.isolated_runtime(tmp_path):
        path = tmp_path / "invalid.duckdb"
        if kind == "directory":
            path.mkdir()
        elif kind == "invalid":
            path.write_bytes(b"not a DuckDB database")
        result = service.test_connection({"type": "duckdb", "location": str(path)})
        assert result["ok"] is False
        if kind == "missing":
            assert not path.exists()
        elif kind == "invalid":
            assert path.read_bytes() == b"not a DuckDB database"
