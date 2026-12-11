"""Cross-review reproductions: actual write paths, SQL lineage and recovery."""
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlglot


@pytest.mark.parametrize("sql,expected", [
    ("WITH dates AS (SELECT 1 d) SELECT * FROM orders o CROSS JOIN dates WHERE o.status='paid'", True),
    ("WITH x AS (SELECT * FROM orders) SELECT * FROM x a WHERE a.status='paid'", True),
    ("SELECT * FROM (SELECT * FROM orders) a WHERE a.status='paid'", True),
    ("SELECT * FROM orders o JOIN customers c ON o.id=c.id WHERE c.status='paid'", False),
    ("SELECT * FROM orders WHERE status='paid' OR 1=1", False),
    ("SELECT * FROM orders WHERE status='paid' UNION ALL SELECT * FROM orders", False),
    ("WITH unused AS (SELECT * FROM orders) SELECT * FROM customers", True),
    ("SELECT * FROM (SELECT * FROM orders LIMIT 5) a WHERE a.status='paid'", False),
    ("WITH x AS (SELECT * FROM orders) SELECT * FROM x a JOIN x b ON a.id=b.id WHERE a.status='paid'", False),
])
def test_fixed_filter_tracks_actual_table_origins(sql, expected):
    from dataswarm.knowledge.engine.analysis.rule_checks import _filter_present

    assert _filter_present(sqlglot.parse_one(sql), {"field": "orders.status", "operator": "=", "value": "paid"}, "mysql") is expected


def test_verified_example_actual_package_insert_is_consumable(tmp_path):
    from dataswarm.knowledge.engine.metrics import store
    from dataswarm.knowledge.engine.metrics.sql_structure import features
    from dataswarm.knowledge.engine.analysis.sql_examples import match, requirements

    root = Path(__file__).resolve().parents[3]
    conn = sqlite3.connect(tmp_path / "examples.db")
    conn.row_factory = sqlite3.Row
    conn.execute((root / "deploy/schema/ddl/dw_metric_verified_sql.ddl.sqlite.sql").read_text("utf-8"))
    conn.execute((root / "deploy/schema/ddl/dw_datasources.ddl.sqlite.sql").read_text("utf-8"))
    conn.execute((root / "deploy/schema/ddl/dw_semantic_snapshots.ddl.sqlite.sql").read_text("utf-8"))
    conn.execute("INSERT INTO dw_datasources "
                 "(source_id,workspace_id,source_type,config,db_ref,created_at,updated_at) "
                 "VALUES ('src','ws','mysql','{}','mysql://example','now','now')")
    conn.execute("INSERT INTO dw_semantic_snapshots "
                 "(snapshot_id,run_id,source_id,status,scope_json,snapshot_json,object_count,relation_count,created_at) "
                 "VALUES ('s1','run','src','published','{}','{}',0,0,'now')")
    sql = "SELECT region,SUM(amount) FROM orders GROUP BY region"
    store.create_verified_sql({"workspace_id": "ws", "source_id": "src", "query_spec_digest": "digest",
        "revision_ids_json": '["r1"]', "metric_keys_json": '["sales"]', "feature_json": json.dumps(features(sql)),
        "sql_text": sql, "dialect": "mysql", "schema_snapshot_id": "s1", "validated_status": "verified"}, conn=conn)
    rows = store.list_verified_sql("ws", conn=conn)
    task = {"source_id": "src", "reference_metrics": ["sales"], "dimensions": ["orders.region"],
            "query_structure": {"tables": ["orders"], "aggregates": ["SUM"], "ratio": False}}
    assert match(task, rows, dialect="mysql", revision_ids=["r1"], snapshot_id="s1", requirements=requirements(task))
    assert rows[0]["source_id"] == "src" and rows[0]["validated_status"] == "verified"
    conn.close()


def test_schema_sync_defaults_to_repository_and_guards_overlapping_paths(tmp_path):
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[3]
    script = root / "scripts/dw-ops/sync_schema.py"
    result = subprocess.run([sys.executable, str(script), "--dst", str(tmp_path / "schema")], capture_output=True)
    assert result.returncode == 0
    assert (tmp_path / "schema/ddl/dw_analysis_sessions.ddl.mysql.sql").is_file()
    result = subprocess.run([sys.executable, str(script), "--src", str(tmp_path), "--dst", str(tmp_path / "nested")], capture_output=True)
    assert result.returncode == 1


def test_payload_publication_rejects_unknown_fields(monkeypatch):
    from dataswarm.knowledge.engine.knowledge.publication import validate_payload_references
    from dataswarm.knowledge.engine.metrics import semantic_link
    from dataswarm.knowledge.engine.semantic.model import TableMeta, ColumnMeta

    col = ColumnMeta(source_id="src", source_type="mysql", database="db", table="orders", name="status")
    table = TableMeta(source_id="src", source_type="mysql", database="db", name="orders", columns=[col])
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda _: ([], {"src": SimpleNamespace(tables=[table])}))
    asset = {"asset_type": "rule", "source": {"origin": "manual"},
             "scope": {"source_ids": ["src"], "column_ids": [col.node_id]},
             "payload": {"mode": "fixed_filter", "field": "orders.missing", "operator": "=", "value": "paid", "evidence_ref": "manual_review"}}
    with pytest.raises(ValueError, match="unavailable"):
        validate_payload_references(asset)
    asset["payload"]["field"] = "orders.status"
    validate_payload_references(asset)
    asset["payload"]["evidence_ref"] = "invented"
    with pytest.raises(ValueError, match="anchor"):
        validate_payload_references(asset)


def test_mapping_review_aligns_only_unique_explicit_column_targets(monkeypatch):
    from dataswarm.knowledge.engine.knowledge.publication import align_mapping_payload, validate_payload_references
    from dataswarm.knowledge.engine.metrics import semantic_link
    from dataswarm.knowledge.engine.semantic.model import TableMeta, ColumnMeta

    tables = [TableMeta(source_id="src", source_type="mysql", database="db", name=name,
                        columns=[ColumnMeta(source_id="src", source_type="mysql", database="db", table=name, name="state")])
              for name in ("orders", "customers")]
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda _: ([], {"src": SimpleNamespace(tables=tables)}))
    asset = {"asset_type": "mapping", "source": {"origin": "manual"},
             "scope": {"source_ids": ["src"], "column_ids": ["orders.state"]},
             "payload": {"field_refs": ["state"], "entries": [{"code": "SP", "label": "Southeast", "evidence_ref": "manual_review"}]}}
    asset["payload"] = align_mapping_payload(asset)
    assert asset["payload"]["field_refs"] == ["orders.state"]
    validate_payload_references(asset)
    asset["payload"]["field_refs"] = ["state"]
    asset["scope"]["column_ids"].append("customers.state")
    assert align_mapping_payload(asset)["field_refs"] == ["state"]
    with pytest.raises(ValueError, match="unavailable"):
        validate_payload_references(asset)
    asset["scope"]["source_ids"] = ["other"]
    assert align_mapping_payload(asset)["field_refs"] == ["state"]


def test_sql_transport_retry_is_bounded_and_does_not_rewrite_sql(monkeypatch):
    from dataswarm.knowledge.engine.analysis import fetch_service as fetch

    calls = []
    def execute(request):
        calls.append(request["sql"])
        return {"ok": False, "error": "connection reset"} if len(calls) == 1 else {"ok": True}
    monkeypatch.setattr(fetch.execute, "execute_request", execute)
    assert fetch._execute_with_retry({"sql": "SELECT 1"})["ok"]
    assert calls == ["SELECT 1", "SELECT 1"]
    calls.clear()
    monkeypatch.setattr(fetch.execute, "execute_request", lambda r: calls.append(r) or {"ok": False, "error": "syntax error"})
    assert not fetch._execute_with_retry({"sql": "bad"})["ok"] and len(calls) == 1


def test_fetch_step_missing_proposal_is_a_contract_error():
    from dataswarm.knowledge.engine.analysis.runtime_api import handle

    with pytest.raises(ValueError, match="requires proposal"):
        handle("fetch-step", {"analysis_id": "a", "task_id": "t", "attempt_id": "x", "lease": "l"})


@pytest.mark.asyncio
async def test_unrelated_agent_does_not_expose_or_start_analysis():
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    rail = AnalysisRuntimeRail("owner")
    ctx = SimpleNamespace(inputs=SimpleNamespace(tools=[SimpleNamespace(name="analysis_task"), SimpleNamespace(name="read_file")]))
    await rail.before_model_call(ctx)
    assert [t.name for t in ctx.inputs.tools] == ["read_file"]
    # Guard before touching workspace bindings or creating state.
    rail._data_workspace_scope = __import__("contextlib").nullcontext
    assert not (await rail.invoke("start", {"intent": {}}))["ok"]


def test_snapshot_or_metric_change_invalidates_delivery_evidence(monkeypatch):
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate
    from dataswarm.knowledge.engine.semantic import repository
    from dataswarm.knowledge.engine.metrics import store
    from dataswarm.knowledge.engine.datasource import store as source_store

    # 多源：version_issues 判定源存活需 find_local_source 返回已注册 enabled 源
    monkeypatch.setattr(source_store, "find_local_source", lambda sid, workspace_id=None: {
        "source_id": sid, "source_type": "sqlite", "enabled": True, "binding_generation": 1,
        "db_ref": "sqlite://business.db", "config": {}})
    result = {"evidence_id": "e", "quality": "usable", "metric_versions": {"sales": "r1"},
              "semantic_versions": {"snapshots": [{"source_id": "src", "snapshot_id": "s1"}]}}
    state = {"workspace_id": "ws", "analysis_id": "a", "intent": {"goals": ["total"]},
             "tasks": {"t": {"status": "succeeded", "spec": {"task_id": "t", "required": True,
                           "goal_ids": ["g1"]}, "result": result}}}
    spec = {"analysis_id": "a", "sections": [{"evidence_refs": ["e"]}]}
    monkeypatch.setattr(repository, "latest_published_snapshot", lambda _: SimpleNamespace(snapshot_id="s1"))
    monkeypatch.setattr(repository, "published_snapshot", lambda _: None)
    monkeypatch.setattr(store, "published_revision_of", lambda *a: SimpleNamespace(revision_id="r1"))
    assert report_gate(spec, state, verify_versions=True)["ok"]
    monkeypatch.setattr(store, "published_revision_of", lambda *a: None)
    assert not report_gate(spec, state, verify_versions=True)["ok"]
    monkeypatch.setattr(store, "published_revision_of", lambda *a: SimpleNamespace(revision_id="r1"))
    monkeypatch.setattr(repository, "latest_published_snapshot", lambda _: SimpleNamespace(snapshot_id="s2"))
    assert not report_gate(spec, state, verify_versions=True)["ok"]
