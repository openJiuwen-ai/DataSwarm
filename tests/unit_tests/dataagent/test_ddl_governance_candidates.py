# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real local registry -> DDL governance -> persisted knowledge candidates.

All metadata writes use temporary SQLite. No business database or cloud I/O.
"""
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.datasource import registry, store as sources
from dataswarm.knowledge.engine.knowledge import schema_candidates, store as knowledge
from dataswarm.knowledge.engine.access import db_connector as dbc, dialect_registry as dr
from dataswarm.knowledge.engine.common import workspace_context


@pytest.fixture
def metadata_db(tmp_path, monkeypatch):
    ref = f"sqlite://{tmp_path / 'knowledge.db'}"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", ref)
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", ref)
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(Path(__file__).resolve().parents[3] / "deploy" / "schema"))
    monkeypatch.delenv("JIUWENSWARM_WORKSPACE_ID", raising=False)
    token = workspace_context.set_current(None)
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("network access forbidden"))
    try:
        yield ref
    finally:
        workspace_context.reset(token)
        dbc._invalidate(ref, read_only=True)
        dbc._invalidate(ref, read_only=False)


@pytest.mark.parametrize("dialect,numeric,text", [
    ("postgres", "FLOAT8", "CITEXT"),
    ("postgresql", "FLOAT8", "CITEXT"),
    ("mysql", "DECIMAL(12,2)", "ENUM('east','west')"),
    ("tsql", "MONEY", "NVARCHAR(40)"),
    ("duckdb", "HUGEINT", "VARCHAR(40)"),
    ("", "DECIMAL(12,2)", "ENUM('east','west')"),
    ("", "MONEY", "VARCHAR(40)"),
])
def test_saved_ddl_derives_and_persists_candidates_with_metadata_dialect(metadata_db, dialect, numeric, text):
    config = {"ddl_text": f"CREATE TABLE orders (id BIGINT PRIMARY KEY, revenue {numeric}, region {text}, event_date {text});",
              "dialect": dialect}
    registry.get_source_type("ddl").validate(config)
    ref = registry.get_source_type("ddl").build_ref(config)
    sources.insert_source("ddl-saved", "ddl", "DDL schema", config, ref)
    assert dbc.tables(ref)["tables"] == ["orders"]
    # 文本类型经元数据方言识别为业务列候选；数值列不进入候选列
    eligible = schema_candidates.candidate_columns(
        ref, [{"name": "region", "type": text, "pk": False}, {"name": "revenue", "type": numeric, "pk": False}]
    )
    assert [item["column"] for item in eligible] == ["region"]
    assert eligible[0]["rule"] == "dimension"
    result = schema_candidates.derive_candidates(ref, source_id="ddl-saved")
    # 普通文本列只作为 L2 候选列清单，L1 不建占位；只派生时间列 event_date
    assert result["created_count"] == 1 and result["failed_tables"] == []
    assets = {item["source"]["schema"]["column"]: item for item in knowledge.list_assets()}
    assert assets.keys() == {"event_date"}
    assert "revenue" not in assets and "region" not in assets
    assert assets["event_date"]["title"] == "ddl-saved.orders.event_date"
    assert assets["event_date"]["asset_type"] == "term"
    assert all(item["status"] == "candidate" for item in assets.values())
    assert all(item["scope"]["source_ids"] == ["ddl-saved"] for item in assets.values())
    assert all(item["source"]["origin"] == "schema_auto" for item in assets.values())
    assert all(knowledge.events(item["asset_id"])[0]["action"] == "create" for item in assets.values())
    repeated = schema_candidates.derive_candidates(ref, tables=["orders"], source_id="ddl-saved")
    assert repeated["created_count"] == 0 and repeated["skipped_existing"] == 1
    assert dr.is_registered("ddl") is False
    with pytest.raises(ValueError, match="metadata-only"):
        dbc.query(ref, "SELECT * FROM orders")


@pytest.mark.parametrize("kind", ["mongodb", "redis"])
def test_sampled_duckdb_types_still_derive_into_sqlite(metadata_db, monkeypatch, kind):
    from dataswarm.knowledge.engine.common import db as dataagent_db

    # Transport stays offline; these are the real materialized DuckDB type names.
    fake = SimpleNamespace(
        tables=lambda ref: {"tables": ["orders"]},
        schema=lambda ref, table: {"columns": [
            {"name": "revenue", "type": "HUGEINT", "pk": False},
            {"name": "region", "type": "VARCHAR", "pk": False},
            {"name": "event_date", "type": "VARCHAR", "pk": False},
        ]},
    )
    monkeypatch.setattr(dataagent_db, "db_connector", fake)
    assert dr.sqlglot_dialect(dr.db_type_of_ref(f"{kind}://localhost:1234/test")) == "duckdb"
    ref = f"{kind}://localhost:1234/test"
    eligible = schema_candidates.candidate_columns(
        ref,
        [
            {"name": "revenue", "type": "HUGEINT", "pk": False},
            {"name": "region", "type": "VARCHAR", "pk": False},
        ],
    )
    assert [(item["column"], item["rule"]) for item in eligible] == [("region", "dimension")]
    result = schema_candidates.derive_candidates(ref)
    # 数值列 revenue 不产出，文本列 region 不建占位，只派生时间列 event_date
    assert result["created_count"] == 1
    assert {item["title"] for item in knowledge.list_assets()} == {"orders.event_date"}


def test_missing_saved_ddl_does_not_create_candidates(metadata_db):
    with pytest.raises(ValueError, match="configuration not found"):
        schema_candidates.derive_candidates("ddl://0123456789abcdef", tables=["orders"])
    assert knowledge.list_assets() == []
