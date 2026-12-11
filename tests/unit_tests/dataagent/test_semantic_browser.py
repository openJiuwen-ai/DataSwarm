# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Browser reads must preserve source/version boundaries without graph or business I/O."""

from __future__ import annotations

import json
import pytest

from dataswarm.knowledge.engine.semantic import browser, repository
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, MetadataSnapshot, TableMeta


@pytest.fixture
def catalog(monkeypatch, semantic_db):
    columns = [
        ColumnMeta("src", "sqlite", "shop", "orders", "channel", comment="销售渠道"),
        ColumnMeta("src", "sqlite", "shop", "orders", "phone", is_sensitive=True),
    ]
    snapshot = MetadataSnapshot(
        "snapshot-1",
        "run",
        DataSourceMeta("src", "sqlite", "sqlite://private"),
        [],
        [TableMeta("src", "sqlite", "shop", "orders", columns=columns)],
    )
    monkeypatch.setattr(
        browser.source_store,
        "list_sources_readonly",
        lambda _: [
            {"source_id": "src", "name": "经营数据", "enabled": True, "db_ref": "sqlite://private"},
            {"source_id": "disabled", "enabled": False, "db_ref": "sqlite://hidden"},
        ],
    )
    monkeypatch.setattr(repository, "latest_published_snapshot", lambda sid: snapshot if sid == "src" else None)
    monkeypatch.setattr(browser.metric_store, "get_active_release", lambda _: None)
    monkeypatch.setattr(browser.metric_store, "list_effective_published", lambda _: [])
    monkeypatch.setattr(
        browser.glossary_store,
        "list_terms",
        lambda **_: [
            {"term_id": "sales", "name": "销售", "definition": "业务收入"},
        ],
    )
    monkeypatch.setattr(browser.knowledge_store, "list_assets", lambda **_: [])
    return snapshot, columns


def test_graph_uses_published_metadata_and_neighborhood_is_bounded(catalog):
    snapshot, columns = catalog
    result = browser.browse("graph")
    assert {row["kind"] for row in result["items"]} == {"table", "term"}
    result = browser.browse("graph", focus=snapshot.tables[0].node_id)
    assert {row["id"] for row in result["items"]} == {snapshot.tables[0].node_id, *(col.node_id for col in columns)}
    assert len(result["edges"]) == 2
    assert "sqlite://private" not in json.dumps(result)


def test_browser_rejects_disabled_or_unknown_source(catalog):
    for source_id in ("disabled", "other-workspace"):
        with pytest.raises(PermissionError):
            browser.browse(source_id=source_id)
    with pytest.raises(ValueError):
        browser.browse("values", field_id="stale-field")


def test_value_pagination_and_mapping_use_exact_field_and_snapshot(catalog, monkeypatch):
    snapshot, columns = catalog
    field = columns[0]
    repository.save_value_dict(
        "src",
        "old-snapshot",
        [{"column_id": field.node_id, "table_id": field.table_id, "value_text": "old", "value_norm": "old"}],
    )
    repository.save_value_dict(
        "src",
        snapshot.snapshot_id,
        [
            {"column_id": field.node_id, "table_id": field.table_id, "value_text": text, "value_norm": text.lower()}
            for text in ("web", "store", "partner", "literal%")
        ],
    )
    monkeypatch.setattr(
        browser.knowledge_store,
        "list_assets",
        lambda **_: [
            {
                "asset_id": "mapping",
                "title": "渠道映射",
                "content": "渠道定义",
                "asset_type": "mapping",
                "revision": 2,
                "scope": {"source_ids": ["src"]},
                "payload": {
                    "field_refs": [field.node_id],
                    "entries": [{"code": "web", "label": "线上商城", "evidence_ref": "manual"}],
                },
            }
        ],
    )
    result = browser.browse("values", field_id=field.node_id, page_size=2, page=2)
    assert result["total"] == 4 and len(result["items"]) == 2
    assert "old" not in [row["value_text"] for row in result["items"]]
    result = browser.browse("values", field_id=field.node_id, query="线上")
    assert [row["value_text"] for row in result["items"]] == ["web"]
    assert result["mappings"][0]["revision"] == 2
    result = browser.browse("values", field_id=field.node_id, query="%")
    assert [row["value_text"] for row in result["items"]] == ["literal%"]


def test_sensitive_values_and_profiles_never_leave_browser(catalog, monkeypatch):
    _, columns = catalog
    monkeypatch.setattr(
        repository,
        "read_field_profiles",
        lambda *_: {
            columns[1].node_id: {
                "numeric_profile": {"min": "must-not-leave"},
                "observed_values": [{"value": "private"}],
                "collection_status": "collected",
                "null_ratio": 0,
            }
        },
    )
    for view in ("values", "profile"):
        result = browser.browse(view, field_id=columns[1].node_id)
        assert "must-not-leave" not in json.dumps(result) and "private" not in json.dumps(result)
        assert result.get("status", result.get("context", {}).get("status")) == "protected"


def test_document_filters_run_before_paging_and_ignore_retired_scope(catalog, monkeypatch):
    assets = [
        {
            "asset_id": str(i),
            "asset_type": "rule",
            "title": f"规则{i:02}",
            "content": "定义",
            "scope": {"source_ids": ["src"]},
            "revision": 1,
            "updated_at": str(i),
        }
        for i in range(15)
    ]
    assets.append({**assets[0], "asset_id": "other", "scope": {"source_ids": ["hidden"]}})
    monkeypatch.setattr(browser.knowledge_store, "list_assets", lambda **_: assets)
    result = browser.browse("documents", kind="rule", page=2, page_size=6, sort="name")
    assert result["total"] == 15 and len(result["items"]) == 6 and result["items"][0]["label"] == "规则06"
    assert browser.browse("documents", query="规则14")["total"] == 1
    assert browser.browse("documents", page=999, page_size=6)["page"] == 3


def test_profile_preserves_unknown_instead_of_zero(catalog, monkeypatch):
    _, columns = catalog
    monkeypatch.setattr(repository, "read_field_profiles", lambda *_: {})
    result = browser.browse("profile", field_id=columns[0].node_id)
    assert result["context"]["status"] == "missing"
    assert result["context"]["profile"] == {}


def test_history_sql_view_pages_saved_queries_per_table(catalog, monkeypatch):
    snapshot, _ = catalog
    monkeypatch.setattr(browser, "_SQL_CACHE", {})
    monkeypatch.setattr(
        browser.metric_store,
        "list_verified_sql",
        lambda *_a, **_k: [
            {
                "sql_text": "SELECT SUM(amount) FROM orders WHERE dt >= '2026-01-01'",
                "validated_status": "verified",
                "source_id": "src",
                "confirmed_at": "2026-11-01T10:00:00Z",
                "created_at": "2026-11-01T10:00:00Z",
            },
            {
                "sql_text": "SELECT 1 FROM others",
                "validated_status": "verified",
                "source_id": "src",
                "confirmed_at": "2026-11-02T10:00:00Z",
                "created_at": "2026-11-02T10:00:00Z",
            },
            {
                "sql_text": "SELECT 2 FROM orders",
                "validated_status": "unverified",
                "source_id": "src",
                "confirmed_at": "2026-11-03T10:00:00Z",
                "created_at": "2026-11-03T10:00:00Z",
            },
        ],
    )
    monkeypatch.setattr(
        browser.task_store,
        "list_states",
        lambda **_: [
            {
                "intent": {"question_raw": "查销售"},
                "updated_at": "2026-11-10T10:00:00Z",
                "tasks": {
                    "t": {
                        "spec": {"purpose": "按渠道对比"},
                        "results": [
                            {"sql": "SELECT channel, COUNT(*) FROM orders GROUP BY channel"},
                            {"sql": "SELECT channel, COUNT(*) FROM orders GROUP BY channel"},
                        ],
                    }
                },
            },
        ],
    )
    result = browser.browse("history-sql", table_id=snapshot.tables[0].node_id, page=1, page_size=1)
    assert result["total"] == 2
    assert [item["sql"] for item in result["items"]] == ["SELECT channel, COUNT(*) FROM orders GROUP BY channel"]
    assert result["items"][0]["origin"] == "analysis"
    assert result["items"][0]["question"] == "查销售"
    second = browser.browse("history-sql", table_id=snapshot.tables[0].node_id, page=2, page_size=1)
    assert [item["sql"] for item in second["items"]] == ["SELECT SUM(amount) FROM orders WHERE dt >= '2026-01-01'"]
    assert second["items"][0]["origin"] == "verified"
    with pytest.raises(ValueError):
        browser.browse("history-sql", table_id="missing-table")


def test_table_profile_starts_with_table_overview_and_keeps_columns_protected(catalog, monkeypatch):
    snapshot, columns = catalog
    snapshot.scope = {
        "datasets": {snapshot.tables[0].node_id: {"profile_rows": 500, "profile_scope": "bounded_sample"}}
    }
    monkeypatch.setattr(
        repository,
        "read_field_profiles",
        lambda *_: {
            columns[0].node_id: {
                "collection_status": "collected",
                "null_ratio": 0.1,
                "distinct_count": 3,
                "sample_rows": 500,
                "observed_values": [{"value": "web", "count": 3}],
            },
            columns[1].node_id: {
                "collection_status": "collected",
                "null_ratio": 0,
                "observed_values": [{"value": "private"}],
            },
        },
    )
    tables = browser.browse("tables")
    assert tables["total"] == 1
    result = browser.browse("table-profile", table_id=snapshot.tables[0].node_id, page_size=1)
    assert result["overview"]["field_count"] == 2
    assert result["overview"]["observed_fields"] == 1
    assert result["overview"]["sample_rows"] == 500
    assert result["overview"]["protected_fields"] == 1
    second = browser.browse("table-profile", table_id=snapshot.tables[0].node_id, page_size=1, page=2)
    assert second["items"][0]["context"]["status"] == "protected"
    assert "private" not in json.dumps(second)


def test_analysis_lookup_filters_owner_before_limit(monkeypatch, semantic_db):
    from dataswarm.knowledge.engine.analysis import task_store

    monkeypatch.setattr(task_store, "_ensure", lambda: None)
    owner = browser.workspace_context.current_workspace().workspace_id or "default"
    for i in range(24):
        state = {"analysis_id": str(i), "session_id": "wanted" if i < 2 else "other", "workspace_id": owner}
        task_store.create(state, state["session_id"])
    assert len(task_store.list_states(limit=1, owner_session_id="wanted")) == 1
    assert all(state["session_id"] == "wanted" for state in task_store.list_states(owner_session_id="wanted"))


def test_metric_relations_use_published_bindings_and_confirmed_terms(catalog, monkeypatch):
    from types import SimpleNamespace

    snapshot, columns = catalog
    metric = SimpleNamespace(metric_key="sales", name="销售额", description="销售金额")
    revision = SimpleNamespace(
        revision_id="revision",
        display_name="净销售额",
        unit="元",
        revision_no=3,
        dependencies=(),
        definition_payload=lambda: {"unit": "元"},
    )
    binding = SimpleNamespace(
        datasource_ref="sqlite://private", source_table="orders", column_map={"channel": "channel"}
    )
    monkeypatch.setattr(browser.metric_store, "list_effective_published", lambda _: [(metric, revision)])
    monkeypatch.setattr(browser.metric_store, "list_bindings", lambda _: [binding])
    monkeypatch.setattr(
        browser.metric_store,
        "list_concept_maps",
        lambda *_a, **_k: [
            SimpleNamespace(target_ref="sales"),
        ],
    )
    result = browser.browse("graph", focus="metric:sales")
    assert {row["target"] for row in result["edges"]} == {snapshot.tables[0].node_id, columns[0].node_id, "term:sales"}
    assert "sqlite://private" not in json.dumps(result)
