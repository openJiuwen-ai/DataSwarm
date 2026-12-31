# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""G6 物理源兼容校验：绑定只查 published Snapshot；已确认的源变化只更新本地 Binding。"""
from __future__ import annotations

import itertools
import json
import sqlite3
from contextlib import closing

import pytest

from dataswarm.knowledge.engine.release.store import _ensured_refs
from dataswarm.knowledge.engine.semantic import impact
from dataswarm.knowledge.engine.semantic.fingerprint import ChangeEvent
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, import_release_package, memory_store

ROOT = f"/v1/workspaces/{WORKSPACE}"
PUBLISH = f"{ROOT}/releases:publish"
VALIDATE = f"{ROOT}/working-copy:validate"
_KEYS = itertools.count()


@pytest.fixture()
def physical_env(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.common import workspace_context

    db_path = prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    _ensured_refs.clear()
    business_db = tmp_path / "business.db"
    with closing(sqlite3.connect(business_db)) as conn:
        conn.execute("CREATE TABLE orders(id INTEGER, amount NUMERIC)")
    ref = f"sqlite://{business_db.as_posix()}"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE dw_datasources SET source_type='sqlite', config=?, db_ref=? WHERE source_id='db_a'",
            (json.dumps({"path": str(business_db)}), ref),
        )
    _snapshot(ref)
    yield {"db_path": db_path, "business_db": business_db, "ref": ref}
    _ensured_refs.clear()


def _snapshot(ref, kind="NUMERIC"):
    from dataswarm.knowledge.engine.semantic import repository
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, MetadataSnapshot, TableMeta
    snapshot = MetadataSnapshot(snapshot_id="s1", run_id="run", source=DataSourceMeta("db_a", "sqlite", ref),
                                tables=[TableMeta("db_a", "sqlite", "main", "orders", columns=[
                                    ColumnMeta("db_a", "sqlite", "main", "orders", "id", data_type="INTEGER"),
                                    ColumnMeta("db_a", "sqlite", "main", "orders", "amount", data_type=kind)])])
    repository.save_snapshot(snapshot, "published")


def _term(db_path, *, scope: dict, term_id: str = "term_1") -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,"
            "fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (term_id, "订单金额", "定义", "[]", "active", "", "manual", "", "", json.dumps(scope), "t0", "t0"),
        )


def _workbench_entity(db_path, *, data_type: str = "number") -> None:
    body = {
        "properties": [{
            "id": "amount", "name": "金额", "definition": "", "data_type": data_type, "role": "",
            "column_id": "col:sqlite:db_a:main.orders.amount",
        }],
        "mapping": {
            "source_id": "db_a", "table_id": "tbl:sqlite:db_a:main.orders", "snapshot_id": "s1",
            "binding_generation": 1, "identity_column_id": "col:sqlite:db_a:main.orders.id",
            "grain": "每行一单", "evidence": "测试",
        },
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_workbench (workspace_id,record_kind,record_id,name_key,body_json,"
            "revision,created_at,updated_at) VALUES (?,?,?,?,?,1,'t0','t0')",
            (WORKSPACE, "entity", "term:t1", "orders", json.dumps(body, ensure_ascii=False)),
        )


def _publish() -> tuple[int, dict]:
    with memory_store():
        return call("POST", PUBLISH, {}, {"Idempotency-Key": f"pub-{next(_KEYS)}"})


def _releases(db_path) -> list[dict]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(
            "SELECT release_id,status,reason_detail,checked_at FROM dw_workspace_release_bindings ORDER BY created_at"
        )]


def test_publish_installs_unbound_for_missing_column_and_activates_existing_one(physical_env):
    _term(physical_env["db_path"], scope={
        "source_ids": ["db_a"], "column_ids": ["col:sqlite:db_a:main.orders.missing"],
    })
    status, payload = _publish()
    assert status == 201 and data_of(payload)["status"] == "unbound"
    assert data_of(payload)["binding_reason_code"] == "COLUMN_NOT_FOUND"
    assert not data_of(payload)["is_active"] and len(_releases(physical_env["db_path"])) == 1

    with sqlite3.connect(physical_env["db_path"]) as conn:
        conn.execute("UPDATE dw_ontology_terms SET scope_json=? WHERE term_id='term_1'",
                     (json.dumps({"source_ids": ["db_a"], "column_ids": [
                         "col:sqlite:db_a:main.orders.amount"]}),))
    status, payload = _publish()
    assert status == 201, payload
    assert data_of(payload)["status"] == "ready"


def test_publish_keeps_missing_table_unbound_and_import_checks_target_snapshot(physical_env):
    _term(physical_env["db_path"], scope={"source_ids": ["db_a"], "table_ids": ["main.ghost_table"]})
    status, payload = _publish()
    assert status == 201 and data_of(payload)["binding_reason_code"] == "TABLE_NOT_FOUND"

    with sqlite3.connect(physical_env["db_path"]) as conn:
        conn.execute("UPDATE dw_ontology_terms SET scope_json=? WHERE term_id='term_1'",
                     (json.dumps({"source_ids": ["db_a"], "table_ids": ["main.orders"]}),))
    with sqlite3.connect(physical_env["db_path"]) as conn:
        row = conn.execute("SELECT * FROM dw_ontology_terms WHERE term_id='term_1'").fetchone()
        columns = [item[1] for item in conn.execute("PRAGMA table_info(dw_ontology_terms)")]
    term = dict(zip(columns, row))
    from dataswarm.knowledge.engine.release import protocol
    package = protocol.from_rows({"glossary_terms": [term]})
    with memory_store():
        task, _created = import_release_package(package, key=f"imp-{next(_KEYS)}",
                                                workspace_id=WORKSPACE)
    assert task["status"] == "succeeded", task
    assert data_of(call("GET", f"{ROOT}/releases/{task['result_ref']}")[1])["status"] == "ready"


def test_workbench_declared_type_must_match_live_column(physical_env):
    with sqlite3.connect(physical_env["business_db"]) as conn:
        conn.execute("ALTER TABLE orders RENAME TO orders_old")
        conn.execute("CREATE TABLE orders(id INTEGER, amount TEXT)")
    _workbench_entity(physical_env["db_path"], data_type="number")
    status, payload = _publish()
    assert status == 201 and data_of(payload)["status"] == "ready"  # 未采集变化时仍按快照绑定
    _snapshot(physical_env["ref"], "TEXT")
    rid = data_of(payload)["release_id"]
    status, payload = call("POST", f"{ROOT}/releases/{rid}:bind", {}, {"Idempotency-Key": "bind"})
    assert status == 200 and data_of(payload)["reason_code"] == "TYPE_INCOMPATIBLE"


def test_source_unavailable_is_retryable_and_does_not_invalidate(physical_env):
    _term(physical_env["db_path"], scope={
        "source_ids": ["db_a"], "column_ids": ["col:sqlite:db_a:main.orders.amount"],
    })
    status, payload = _publish()
    assert status == 201, payload
    release_id = data_of(payload)["release_id"]

    physical_env["business_db"].unlink()
    from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector

    sqlalchemy_connector.clear_engine_cache("db_a")
    status, payload = call("POST", VALIDATE, {}, {})
    assert status == 200 and data_of(payload)["ok"]
    assert not physical_env["business_db"].exists()
    rows = _releases(physical_env["db_path"])
    assert [(row["release_id"], row["status"]) for row in rows] == [(release_id, "ready")]


def test_physical_removal_invalidates_referencing_release_only(physical_env):
    _term(physical_env["db_path"], scope={
        "source_ids": ["db_a"], "column_ids": ["col:sqlite:db_a:main.orders.amount"],
    })
    status, payload = _publish()
    assert status == 201, payload
    release_id = data_of(payload)["release_id"]

    impact.propagate("db_a", [ChangeEvent("col:sqlite:db_a:main.orders.amount", "col", "removed", "highest")],
                     physical_env["ref"])
    rows = _releases(physical_env["db_path"])
    assert [(row["release_id"], row["status"]) for row in rows] == [(release_id, "unbound")]
    assert "orders.amount" in rows[0]["reason_detail"] or "col:sqlite:db_a" in rows[0]["reason_detail"]
    assert rows[0]["checked_at"]

    # 单向：再次变化不恢复，也不重复改写
    impact.propagate("db_a", [ChangeEvent("col:sqlite:db_a:main.orders.amount", "col", "removed", "highest")],
                     physical_env["ref"])
    assert _releases(physical_env["db_path"])[0]["status"] == "unbound"


def test_type_change_invalidates_only_when_incompatible_with_declared_type(physical_env):
    _workbench_entity(physical_env["db_path"], data_type="number")
    status, payload = _publish()
    assert status == 201, payload
    release_id = data_of(payload)["release_id"]

    compatible = ChangeEvent("col:sqlite:db_a:main.orders.amount", "col", "type_changed", "high",
                             details={"new_data_type": "INTEGER"})
    impact.propagate("db_a", [compatible], physical_env["ref"])
    assert _releases(physical_env["db_path"])[0]["status"] == "ready"

    incompatible = ChangeEvent("col:sqlite:db_a:main.orders.amount", "col", "type_changed", "high",
                               details={"new_data_type": "TEXT"})
    impact.propagate("db_a", [incompatible], physical_env["ref"])
    rows = _releases(physical_env["db_path"])
    assert rows[0]["release_id"] == release_id and rows[0]["status"] == "unbound"
    assert "orders.amount" in rows[0]["reason_detail"]


def test_source_delete_unbinds_referencing_installation(physical_env):
    _term(physical_env["db_path"], scope={
        "source_ids": ["db_a"], "column_ids": ["col:sqlite:db_a:main.orders.amount"],
    })
    status, payload = _publish()
    assert status == 201, payload
    from dataswarm.knowledge.engine.semantic import source_changes

    source_changes.delete_source("db_a", WORKSPACE, "op-physical-release")
    rows = _releases(physical_env["db_path"])
    assert rows[0]["status"] == "unbound"
    assert "db_a" in rows[0]["reason_detail"]


def test_unbound_release_remains_selected_after_source_deletion(physical_env):
    _term(physical_env["db_path"], scope={
        "source_ids": ["db_a"], "column_ids": ["col:sqlite:db_a:main.orders.amount"],
    })
    status, payload = _publish()
    assert status == 201, payload
    release_id = data_of(payload)["release_id"]
    assert data_of(payload)["is_active"] is True
    from dataswarm.knowledge.engine.semantic import source_changes

    source_changes.delete_source("db_a", WORKSPACE, "op-physical-release")

    status, payload = call("GET", f"{ROOT}/releases")
    rows = [item for item in data_of(payload)["items"] if item["release_id"] == release_id]
    assert status == 200 and len(rows) == 1, payload
    row = rows[0]
    assert row["is_active"] and row["status"] == "unbound" and row["binding_reason_detail"]
    status, payload = call("GET", f"{ROOT}/releases/{release_id}")
    assert (status, data_of(payload)["status"], data_of(payload)["is_active"]) == (200, "unbound", True)
    status, payload = call("GET", f"{ROOT}/working-copy")
    assert (status, data_of(payload)["active_release_id"]) == (200, release_id), payload


def test_retry_preserves_confirmed_negative_event_then_session_recovers(physical_env, monkeypatch):
    from dataswarm.knowledge.engine.release import binding_jobs, binding_store, service
    from dataswarm.knowledge.engine.sessions import service as sessions

    _term(physical_env['db_path'], scope={'column_ids': ['col:sqlite:db_a:main.orders.amount']})
    rid = data_of(_publish()[1])['release_id']
    sessions.bind_session('resume', release_id=rid)
    original = service.load_release_content(rid)
    event = ChangeEvent('tbl:sqlite:db_a:main.orders', 'table', 'removed', 'highest')
    with monkeypatch.context() as m:
        def fail_update(*args, **kwargs):
            raise RuntimeError('metadata temporarily unavailable')
        m.setattr(binding_store, 'upsert', fail_update)
        impact.propagate('db_a', [event], physical_env['ref'])
    jobs = binding_store.due_jobs(WORKSPACE)
    assert [j['release_id'] for j in jobs] == [rid]
    assert binding_jobs.tick(WORKSPACE) == 1 and not binding_store.due_jobs(WORKSPACE)
    assert service.get_release(rid)['status'] == 'unbound' and service.get_release(rid)['is_active']
    with pytest.raises(sessions.ReleaseUnavailableError):
        sessions.bind_session('new', release_id=rid)
    assert service.bind_release(rid)['status'] == 'ready'
    sessions.verify_pin(WORKSPACE, 'resume', rid)
    assert sessions.get_session('resume')['release_id'] == rid
    assert original == service.load_release_content(rid)
