# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Server-side public source labels and dialects used by the standalone CLI."""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import patch

from dataswarm.knowledge.engine.datasource import context as description
from dataswarm.knowledge.engine.datasource import store
from dataswarm.knowledge.engine.common import workspace_context


@dataclass
class _FakeCtx:
    workspace_id: str = "ws-test"
    business_db_ref: str = ""
    metadata_db_ref: str = "sqlite://meta.db"


def _current(ref: str) -> dict:
    with (
        patch.object(workspace_context, "resolve", return_value=_FakeCtx(business_db_ref=ref)),
        patch.object(
            store,
            "list_sources_readonly",
            return_value=[{"workspace_id": "ws-test", "source_id": "sample", "db_ref": ref, "source_type": ""}],
        ),
    ):
        return description.describe_context("ws-test")["sources"][0]


def test_duckdb_single_file_dialect_and_biz_database():
    ref = "duckdb://D:/bank/bank-full.csv?source_type=csv&table_name=bank_full"
    result = _current(ref)
    assert result["dialect"] == "duckdb"
    assert result["database"] == "bank-full"


def test_duckdb_directory_source():
    ref = "duckdb://D:/data/sales%20dir?source_type=csv&table_name=x"
    result = _current(ref)
    assert result["dialect"] == "duckdb"
    # location 是 URL 解码后的本地路径，stem 取目录名
    assert result["database"] in ("sales dir", "sales%20dir")


def test_duckdb_excel_source_dialect():
    ref = "duckdb://D:/bank_1?source_type=excel&table_name=bank_1"
    result = _current(ref)
    assert result["dialect"] == "duckdb"
    assert result["database"] == "bank_1"


def test_doris_dialect_unchanged():
    result = _current("doris://business")
    assert result["dialect"] == "doris"
    assert result["database"] == "business"


def test_mysql_dialect_unchanged():
    result = _current("mysql://host:3306/olist")
    assert result["dialect"] == "mysql"
    assert result["database"] == "olist"


def test_sqlite_dialect_unchanged():
    result = _current("sqlite://C:/tmp/meta.db")
    assert result["dialect"] == "sqlite"
    assert result["database"] == "meta.db"


def test_unknown_scheme_no_doris_fallback():
    # 多源改造：无业务源或非 SQL 方言不再回退 doris（族 A 退役隐式 doris 默认）
    result = _current("excel://D:/bank_1")
    assert result["dialect"] == ""


def test_public_context_drops_connection_details(monkeypatch):
    context = workspace_context.WorkspaceContext(
        "ws-test", "Test", "", "mysql://private-user:private-password@private-host:3306/governance"
    )
    monkeypatch.setattr(workspace_context, "resolve", lambda _: context)
    monkeypatch.setattr(
        store,
        "list_sources_readonly",
        lambda **_: [
            {
                "workspace_id": "ws-test",
                "source_id": "orders",
                "source_type": "postgresql",
                "db_ref": "postgresql://private-user:private-password@private-host/orders?token=private-token",
            }
        ],
    )
    result = description.describe_context("ws-test")
    assert result["metadata"] == {"database": "governance", "type": "mysql", "dialect": "mysql"}
    assert result["sources"] == [
        {"database": "orders", "source_id": "orders", "type": "postgresql", "dialect": "postgres"}
    ]
    assert "private-" not in str(result)


def test_encoded_credentials_are_not_misread_as_database_names():
    result = description._ref_description("postgresql://private-user:private%2Fpassword@private-host")
    assert result["database"] == ""
    assert "private-" not in str(result)
    result = description._ref_description("duckdb://https://private-user:private-password@private-host/sales.csv")
    assert result["database"] == "sales"
    assert "private-" not in str(result)
