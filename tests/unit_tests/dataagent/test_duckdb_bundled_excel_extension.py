# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""发布包内置 DuckDB excel 扩展：路径匹配、加载优先级与构建版本锁定。"""
from __future__ import annotations

import gzip
import importlib.util
import io
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access.connectors import duckdb_connector
from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.duckdb_connector import (
    DuckDBConnector,
    _bundled_excel_extension_path,
)


class _Result:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConnection:
    def __init__(self, *, fail_bundled: bool = False, fail_all_loads: bool = False):
        self.sql: list[str] = []
        self.fail_bundled = fail_bundled
        self.fail_all_loads = fail_all_loads

    def execute(self, sql, *args, **kwargs):
        self.sql.append(sql)
        if sql == "SELECT version()":
            return _Result(("v1.5.6",))
        if sql == "PRAGMA platform":
            return _Result(("windows_amd64",))
        if sql.startswith("LOAD ") and (
            self.fail_all_loads or (self.fail_bundled and "excel.duckdb_extension" in sql)
        ):
            raise RuntimeError("extension unavailable")
        return _Result((1,))


def _connector() -> DuckDBConnector:
    return DuckDBConnector(
        SourceDefinition("x", "excel", "x", "duckdb", {"location": "orders.xlsx", "table_name": "orders"})
    )


def test_bundled_extension_path_matches_version_and_platform(tmp_path, monkeypatch):
    monkeypatch.setattr(duckdb_connector, "_PACKAGE_DUCKDB_EXTENSIONS", tmp_path / "duckdb-extensions")
    bundled = tmp_path / "duckdb-extensions" / "v1.5.6" / "windows_amd64" / "excel.duckdb_extension"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"fake")

    assert _bundled_excel_extension_path("v1.5.6", "windows_amd64") == bundled
    assert _bundled_excel_extension_path("v1.5.7", "windows_amd64") is None
    assert _bundled_excel_extension_path("v1.5.6", "linux_amd64") is None


def test_excel_view_loads_bundled_extension_first(tmp_path, monkeypatch):
    monkeypatch.setattr(duckdb_connector, "_PACKAGE_DUCKDB_EXTENSIONS", tmp_path / "duckdb-extensions")
    bundled = tmp_path / "duckdb-extensions" / "v1.5.6" / "windows_amd64" / "excel.duckdb_extension"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"fake")
    connection = _FakeConnection()
    connector = _connector()

    connector._excel_view(connection, "orders", "orders.xlsx")

    load_sql = [sql for sql in connection.sql if sql.startswith("LOAD ")]
    assert load_sql == [f"LOAD '{bundled}'"]
    assert connector._excel_fallback_used is False


def test_excel_view_uses_installed_extension_when_bundled_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(duckdb_connector, "_PACKAGE_DUCKDB_EXTENSIONS", tmp_path / "duckdb-extensions")
    bundled = tmp_path / "duckdb-extensions" / "v1.5.6" / "windows_amd64" / "excel.duckdb_extension"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"fake")
    connection = _FakeConnection(fail_bundled=True)
    connector = _connector()

    connector._excel_view(connection, "orders", "orders.xlsx")

    load_sql = [sql for sql in connection.sql if sql.startswith("LOAD ")]
    assert load_sql == [f"LOAD '{bundled}'", "LOAD excel"]
    assert connector._excel_fallback_used is False


def test_excel_view_falls_back_to_pandas_when_all_extensions_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(duckdb_connector, "_PACKAGE_DUCKDB_EXTENSIONS", tmp_path / "duckdb-extensions")
    bundled = tmp_path / "duckdb-extensions" / "v1.5.6" / "windows_amd64" / "excel.duckdb_extension"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"fake")
    connection = _FakeConnection(fail_all_loads=True)
    connector = _connector()
    fallback_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        connector,
        "_register_excel_pandas",
        lambda _connection, table, location: fallback_calls.append((table, location)),
    )

    connector._excel_view(connection, "orders", "orders.xlsx")

    load_sql = [sql for sql in connection.sql if sql.startswith("LOAD ")]
    assert load_sql == [f"LOAD '{bundled}'", "LOAD excel"]
    assert fallback_calls == [("orders", "orders.xlsx")]
    assert connector._excel_fallback_used is True


def _load_build_module():
    script = Path(__file__).resolve().parents[3] / "scripts" / "dataswarm" / "build_dataswarm_dist.py"
    spec = importlib.util.spec_from_file_location("build_dataswarm_dist_under_test", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_build_requires_pinned_duckdb_version(tmp_path):
    module = _load_build_module()
    pinned = tmp_path / "pinned.toml"
    pinned.write_text('[project]\ndependencies = ["duckdb==1.5.6"]\n', encoding="utf-8")
    assert module._pinned_duckdb_version(pinned) == "1.5.6"

    ranged = tmp_path / "ranged.toml"
    ranged.write_text('[project]\ndependencies = ["duckdb>=1.0,<2"]\n', encoding="utf-8")
    with pytest.raises(module.OverlayError, match="精确锁定"):
        module._pinned_duckdb_version(ranged)


def test_build_injects_extension_for_each_platform(tmp_path, monkeypatch):
    module = _load_build_module()
    payload = b"x" * 1_000_001
    compressed = gzip.compress(payload)
    requested: list[str] = []

    class _Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

    def _urlopen(request, timeout=180):
        requested.append(request.full_url)
        return _Response(compressed)

    monkeypatch.setattr(module.urllib.request, "urlopen", _urlopen)
    sizes = module._inject_duckdb_excel_extensions(tmp_path, "1.5.6")

    assert set(sizes) == set(module.DUCKDB_EXTENSION_PLATFORMS)
    expected_urls = {
        module.DUCKDB_EXTENSION_URL.format(version="v1.5.6", platform=platform_name)
        for platform_name in module.DUCKDB_EXTENSION_PLATFORMS
    }
    assert set(requested) == expected_urls
    for platform_name in module.DUCKDB_EXTENSION_PLATFORMS:
        target = (
            tmp_path
            / module.DUCKDB_EXTENSION_VERSION_DIR
            / "v1.5.6"
            / platform_name
            / "excel.duckdb_extension"
        )
        assert target.read_bytes() == payload
