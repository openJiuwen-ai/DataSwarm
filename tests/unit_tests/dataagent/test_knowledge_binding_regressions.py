# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Binding, automatic-write and physical-probe regression tests; no network I/O."""

import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.knowledge import store, schema_candidates, schema_enrichment, lifecycle
from dataswarm.knowledge.engine.glossary import db as glossary_db, recall as glossary_recall, sync
from dataswarm.knowledge.engine.common import db as dataagent_db
from dataswarm.knowledge.engine.common import workspace_context

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    database = tmp_path / "review.db"
    monkeypatch.setenv("KNOWLEDGE_RETIRED_RETENTION_DAYS", "0")

    def connect():
        connection = sqlite3.connect(database)
        connection.row_factory = sqlite3.Row
        return connection

    with connect() as connection:
        for table in (
            "dw_business_knowledge",
            "dw_knowledge_events",
            "dw_ontology_terms",
            "dw_physical_associations",
            "dw_datasources",
        ):
            connection.execute((REPO / "deploy/schema/ddl" / f"{table}.ddl.sqlite.sql").read_text(encoding="utf-8"))
    monkeypatch.setattr(store, "_connect", connect)
    monkeypatch.setattr(store, "_ensure", lambda: None)
    monkeypatch.setattr(store, "_workspace", lambda: "review")
    monkeypatch.setattr(glossary_db, "_connect", connect)
    monkeypatch.setattr(glossary_db, "_ensure_table", lambda: None)
    monkeypatch.setattr(
        workspace_context,
        "current_workspace",
        lambda: SimpleNamespace(
            workspace_id="review",
            metadata_db_ref=f"sqlite://{database}",
            business_db_ref="sqlite:///B.db",
        ),
    )
    monkeypatch.setattr(workspace_context, "set_current", lambda *_: None)
    monkeypatch.setattr(workspace_context, "reset", lambda *_: None)
    monkeypatch.setattr(workspace_context, "resolve", lambda ws=None: SimpleNamespace(
        workspace_id="review", metadata_db_ref=f"sqlite://{database}",
        business_db_ref="sqlite:///B.db"))
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: None)
    from dataswarm.knowledge.engine.datasource import store as source_store
    monkeypatch.setattr(source_store, "list_sources_readonly", lambda workspace_id=None: [
        {"source_id": sid, "workspace_id": "review", "source_type": "sqlite", "enabled": True,
         "db_ref": f"sqlite:///{sid}.db", "config": {}}
        for sid in ("A", "B")])
    # 多源：lifecycle.check 需 find_local_source 返回已注册源（generation/physical_key 匹配）
    from dataswarm.knowledge.engine.knowledge import lifecycle as _lifecycle
    monkeypatch.setattr(source_store, "find_local_source", lambda sid, workspace_id=None: {
        "source_id": sid, "workspace_id": workspace_id or "review", "source_type": "sqlite",
        "enabled": True, "binding_generation": 1,
        "physical_key": _lifecycle.source_key(f"sqlite:///{sid}.db"),
        "db_ref": f"sqlite:///{sid}.db", "config": {}})
    connector = SimpleNamespace(
        tables=lambda _ref: {"tables": ["orders"]},
        schema=lambda _ref, _table: {
            "columns": [
                {"name": "status", "type": "TEXT", "pk": False},
                {"name": "stat_date", "type": "TEXT", "pk": False},
            ]
        },
        sample_rows=lambda *_args, **_kwargs: {
            "columns": ["status"],
            "rows": [["paid"]],
        },
    )
    monkeypatch.setattr(dataagent_db, "db_connector", connector)
    monkeypatch.setattr(sync, "publish_term", lambda *_args, **_kwargs: {"status": "stubbed"})
    monkeypatch.setattr(glossary_recall, "_vector_hits", lambda *_: ({}, []))
    from dataswarm.knowledge.engine.knowledge import publication

    monkeypatch.setattr(publication, "normalize_scope_refs", lambda asset: asset)
    monkeypatch.setattr(lifecycle, "_TARGETS", {})
    schema_enrichment._JOBS.clear()
    return connector



def _deactivate_knowledge_for(ref: str) -> None:
    """按源伪删除知识（替代已退役的 store.sync_activation；含 _upgrade_source_keys 迁移）。"""
    key = lifecycle.source_key(ref)
    with store._connect() as conn:
        store._upgrade_source_keys(conn)
        conn.execute("UPDATE dw_business_knowledge SET active=0 WHERE source_ref=?", (key,))
        conn.commit()


def _reactivate_knowledge_for(ref: str) -> None:
    """按源恢复知识激活（旧 sync_activation 的重绑回源再激活语义）。"""
    key = lifecycle.source_key(ref)
    with store._connect() as conn:
        conn.execute("UPDATE dw_business_knowledge SET active=1 WHERE source_ref=?", (key,))
        conn.commit()


def candidate(ref="sqlite:///A.db", title="订单状态", content="源 A 的业务定义"):
    return store.create_candidate(
        {
            "asset_type": "term",
            "title": title,
            "content": content,
            "scope": {
                "source_ids": ["A"],
                "table_ids": ["orders"],
                "column_ids": ["orders.status"],
            },
            "source": {
                "origin": "schema_auto",
                "schema": {
                    "db_ref": workspace_context.sanitize_ref(ref),
                    "source_key": lifecycle.source_key(ref),
                    "table": "orders",
                    "column": "status",
                    "column_type": "TEXT",
                },
                "alignment_decision": "create_new_term",
            },
        }
    )


@pytest.mark.parametrize(
    "ref_a,ref_b",
    [
        (
            "sqlite:///review/tenant_a/business.db",
            "sqlite:///review/tenant_b/business.db",
        ),
        ("mysql://review@host-a:3306/business", "mysql://review@host-b:3306/business"),
    ],
)
def test_distinct_physical_sources_remain_distinct(isolated, ref_a, ref_b):
    assert ref_a != ref_b
    first = schema_candidates.derive_candidates(ref_a, source_id="A")
    assert len(first["created"]) == 1
    _deactivate_knowledge_for(ref_a)
    second = schema_candidates.derive_candidates(ref_b, source_id="B")
    assert len(second["created"]) == 1, {
        "created": len(second["created"]),
        "skipped_existing": second["skipped_existing"],
        "sanitized_A": workspace_context.sanitize_ref(ref_a),
        "sanitized_B": workspace_context.sanitize_ref(ref_b),
        "active_source_ids": [a["scope"]["source_ids"] for a in store.list_assets()],
    }
    assert all(a["scope"]["source_ids"] == ["B"] for a in store.list_assets())


def test_switched_away_published_term_is_not_recalled(isolated):
    asset = candidate()
    store.transition(asset["asset_id"], "publish")
    assert glossary_recall.resolve("订单状态")["matches"]
    _deactivate_knowledge_for("sqlite:///A.db")
    assert store.list_assets() == []
    from dataswarm.knowledge.engine.analysis.recall import _recall_terms

    road = _recall_terms("订单状态")
    assert not road.hits, [(h.label, h.payload["definition"]) for h in road.hits]



def test_human_edit_and_approval_during_llm_are_preserved(isolated):
    asset = candidate()

    def generate(*_args, **_kwargs):
        store.update_candidate(asset["asset_id"], {"content": "人工确认的定义"})
        store.transition(asset["asset_id"], "approve")
        return schema_enrichment.EnrichmentResult(
            columns=[
                schema_enrichment.EnrichedColumn(
                    column="status",
                    definition="模型基于旧版本产生的定义",
                    zh_name="模型标题",
                )
            ]
        )

    schema_enrichment._enrich_table(
        SimpleNamespace(model="fake", generate_typed=generate),
        "sqlite:///A.db",
        "orders",
        [asset],
    )
    final = store.get_asset(asset["asset_id"])
    assert (final["content"], final["status"]) == ("人工确认的定义", "approved"), {
        "content": final["content"],
        "status": final["status"],
        "revision": final["revision"],
    }


def test_control_finished_derivation_switches_between_distinct_names(isolated):
    schema_candidates.derive_candidates("sqlite:///A.db", source_id="A")
    _deactivate_knowledge_for("sqlite:///A.db")
    result = schema_candidates.derive_candidates("sqlite:///B.db", source_id="B")
    assert len(result["created"]) == 1
    assert [a["scope"]["source_ids"] for a in store.list_assets()] == [["B"]]
    _reactivate_knowledge_for("sqlite:///A.db")
    _deactivate_knowledge_for("sqlite:///B.db")
    assert [a["scope"]["source_ids"] for a in store.list_assets()] == [["A"]]


def test_control_edit_before_selection_is_preserved(isolated):
    asset = candidate()
    store.update_candidate(asset["asset_id"], {"content": "Reviewed before task selection"})
    assert schema_enrichment._pending_tables() == {}


def test_authority_activation_preserves_shared_terms_and_manual_retirement(isolated):
    shared = glossary_db.create_term({"name": "共享术语", "definition": "独立权威定义"})
    own = candidate()
    linked = candidate(title="共享术语", content="独立权威定义")
    store.update_candidate(linked["asset_id"], {"source": {"alignment_ref": "term:" + shared["term_id"]}})
    store.transition(own["asset_id"], "publish")
    store.transition(linked["asset_id"], "publish")
    own_term = "term_knowledge_" + own["asset_id"]
    _deactivate_knowledge_for("sqlite:///A.db")
    assert glossary_db.get_term(own_term)["status"] == "inactive"
    assert glossary_db.get_term(shared["term_id"])["status"] == "active"
    assert glossary_db.resolve_term_for_binding(own_term)[1] == "inactive"
    from dataswarm.knowledge.engine.metrics.graph_projection import resolve_term

    assert resolve_term(own_term) is None
    _reactivate_knowledge_for("sqlite:///A.db")
    assert glossary_db.get_term(own_term)["status"] == "active"
    store.transition(own["asset_id"], "retire")
    _deactivate_knowledge_for("sqlite:///A.db")
    assert glossary_db.get_term(own_term)["status"] == "deprecated"
    assert not glossary_recall.resolve("订单状态")["matches"]


def test_source_specific_terms_can_share_alias_without_recalling_inactive_source(
    isolated,
):
    first = candidate()
    store.transition(first["asset_id"], "publish")
    _deactivate_knowledge_for("sqlite:///A.db")
    second = candidate(ref="sqlite:///B.db", content="源 B 的业务定义")
    store.transition(second["asset_id"], "publish")
    matches = glossary_recall.resolve("订单状态")["matches"]
    assert [m["term"]["definition"] for m in matches] == ["源 B 的业务定义"]
    assert glossary_db._find_by_normalized_name("订单状态")["definition"] == "源 B 的业务定义"
    _reactivate_knowledge_for("sqlite:///A.db")
    _deactivate_knowledge_for("sqlite:///B.db")
    assert [m["term"]["definition"] for m in glossary_recall.resolve("订单状态")["matches"]] == ["源 A 的业务定义"]


@pytest.mark.parametrize("provenance", ["unchanged", "edited", "missing", "ambiguous"])
def test_legacy_redacted_identity_is_migrated_only_with_provenance(isolated, monkeypatch, provenance):
    from dataswarm.knowledge.engine.datasource import store as sources

    asset = candidate()
    # Emulate a pre-source_key row, including a manual edit after derivation.
    with store._connect() as connection:
        connection.execute(
            "UPDATE dw_business_knowledge SET source_ref=?,source_json=?,revision=2 WHERE asset_id=?",
            (
                "sqlite:A.db",
                '{"origin":"schema_auto","schema":{"db_ref":"sqlite:A.db"}}',
                asset["asset_id"],
            ),
        )

    def find(sid, workspace_id=None):
        if provenance == "missing":
            return None
        return {
            "db_ref": "sqlite:///A.db",
            "updated_at": "9999" if provenance == "edited" else "0000",
        }

    if provenance == "ambiguous":
        with store._connect() as connection:
            connection.execute(
                "UPDATE dw_business_knowledge SET scope_json=? WHERE asset_id=?",
                ('{"source_ids":["A","other"]}', asset["asset_id"]),
            )

        def find(sid, workspace_id=None):
            return {
                "db_ref": "sqlite:///A.db" if sid == "A" else "sqlite:///other/A.db",
                "updated_at": "0000",
            }

    monkeypatch.setattr(sources, "find_source", find)
    _deactivate_knowledge_for("sqlite:///A.db")
    migrated = store.get_asset(asset["asset_id"])  # _upgrade_source_keys 在 helper 内已跑
    assert migrated["revision"] == 2
    if provenance == "unchanged":
        _reactivate_knowledge_for("sqlite:///A.db")
        migrated = store.get_asset(asset["asset_id"])
        assert migrated["active"] == 1
        assert migrated["source_ref"] == lifecycle.source_key("sqlite:///A.db")
    else:
        assert migrated["active"] == 0
        assert migrated["source_ref"].startswith("unresolved:")
    _deactivate_knowledge_for("sqlite:///A.db")  # 幂等


def test_source_identity_ignores_credentials_but_tracks_host_and_path(isolated):
    assert lifecycle.source_key("mysql://one:secret@host-a:3306/business") == lifecycle.source_key(
        "mysql://two:changed@host-a:3306/business"
    )
    assert lifecycle.source_key("mysql://one@host-a:3306/business") != lifecycle.source_key(
        "mysql://one@host-b:3306/business"
    )



