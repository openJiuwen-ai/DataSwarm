"""Specialists share bounded, authorized, snapshot-specific profile projection."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.semantic import repository, service
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta


@pytest.fixture
def profiles(monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: SimpleNamespace(workspace_id="ws"))
    row = {"source_id": "src", "source_type": "excel", "enabled": True, "db_ref": "file-ref"}
    monkeypatch.setattr(service, "_authorized_source", lambda sid, wid: row if (sid, wid) == ("src", "ws") else None)
    columns = [ColumnMeta("src", "excel", "default", "orders", f"c{i}") for i in range(40)]
    snapshot = SimpleNamespace(snapshot_id="s1", tables=[TableMeta("src", "excel", "default", "orders", columns=columns)])
    monkeypatch.setattr(repository, "latest_published_snapshot", lambda sid: snapshot)
    reads = []

    def read(sid, snap, ids):
        reads.append((sid, snap, ids))
        return {cid: {"null_ratio": 0, "collection_status": "collected", "sample_rows": 8,
                      "population_scope": "full", "numeric_profile": {"mean": "134.93"},
                      "observed_values": [{"value": "x"}] * 20} for cid in ids}

    monkeypatch.setattr(repository, "read_field_profiles", read)
    return snapshot, reads


def test_selected_fields_use_shared_projection_and_limit(profiles):
    snapshot, reads = profiles
    result = service.field_context({"source_id": "src", "tables": [{"table": '"default"."orders"',
        "columns": [c.name for c in snapshot.tables[0].columns]}]})
    assert result["source_type"] == "excel"
    assert len(reads) == 1 and reads[0][:2] == ("src", "s1") and len(reads[0][2]) == 30
    columns = result["packs"]["schema_tables"][0]["columns"]
    assert len(columns) == 30 and len(columns[0]["field_context"]["observed_values"]) == 10
    assert columns[0]["field_context"]["profile"]["numeric_profile"]["mean"] == "134.93"
    assert "file-ref" not in json.dumps(result)


@pytest.mark.parametrize("body,exc", [({"source_id": "other"}, PermissionError),
                                    ({"source_id": ""}, ValueError)])
def test_unauthorized_source_rejected_before_profile_read(profiles, body, exc):
    with pytest.raises(exc):
        service.field_context({**body, "tables": []})
    assert not profiles[1]


def test_missing_snapshot_and_ambiguous_table_are_not_fresh_queries(profiles):
    snapshot, reads = profiles
    snapshot.tables.append(TableMeta("src", "excel", "archive", "orders"))
    with pytest.raises(ValueError, match="ambiguous"):
        service.field_context({"source_id": "src", "tables": [{"table": "orders", "columns": ["c0"]}]})
    assert not reads


def test_profile_http_route_and_forbidden_status(profiles, monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context
    from dataswarm.knowledge.service.v1.domains import semantic  # noqa: F401  登记 /v1 语义接口
    from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

    context = workspace_context.WorkspaceContext("ws", "ws", "", "sqlite:///unused.db")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)

    def read(source_id):
        return call("POST", "/v1/workspaces/ws/semantic/field-context",
                    {"source_id": source_id, "tables": [{"table": "orders", "columns": ["c0"]}]})

    status, payload = read("src")
    assert status == 200 and data_of(payload)["source_id"] == "src"
    # 不属于这个工作空间的数据源：404（不区分「不存在」和「不属于这个空间」），不会读到它的画像
    status, payload = read("other")
    assert (status, payload["error"]["code"]) == (404, "SOURCE_NOT_FOUND")


def test_nl2sql_recall_calls_field_context_after_table_selection(monkeypatch):
    from tests.unit_tests.dataagent.test_value_disambiguation import _recall_tables_module

    module = _recall_tables_module(monkeypatch)
    requests = []

    def read(tables):
        requests.append(tables)
        return {"source_id": "src", "packs": {"schema_tables": []}, "warnings": []}

    monkeypatch.setattr(module, "field_context", read)
    result = module.recall_tables("sales")
    assert requests == [[{"table": "sales_orders", "columns": ["Row ID", "City", "State", "Sales"]}]]
    assert result["field_context"]["source_id"] == "src"


def test_missing_snapshot_has_explicit_warning(profiles, monkeypatch):
    monkeypatch.setattr(repository, "latest_published_snapshot", lambda sid: None)
    result = service.field_context({"source_id": "src", "tables": []})
    assert result["warnings"] == ["field_profiles_missing_snapshot"]
    assert not profiles[1]


def test_ref_selector_must_match_source_and_disabled_source_is_denied(profiles, monkeypatch):
    with pytest.raises(PermissionError, match="mismatch"):
        service.field_context({"source_id": "src", "db_ref": "other-ref", "tables": []})
    monkeypatch.setattr(service, "_authorized_source", lambda *args: {"enabled": False})
    with pytest.raises(PermissionError):
        service.field_context({"source_id": "src", "tables": []})
    assert not profiles[1]
