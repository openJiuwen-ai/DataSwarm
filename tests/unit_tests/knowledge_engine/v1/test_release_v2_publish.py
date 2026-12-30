from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.release.store import _ensured_refs
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

ROOT = f"/v1/workspaces/{WORKSPACE}"


@pytest.fixture()
def v2_env(monkeypatch, tmp_path: Path):
    from dataswarm.knowledge.engine.common import workspace_context

    db_path = prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    _ensured_refs.clear()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,fingerprint,scope_json,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("term_v2", "销售额", "销售金额", "[]", "active", "", "manual", "", "", "{}", "t0", "t0"),
        )
    yield db_path
    _ensured_refs.clear()


def test_public_publish_uses_v2_install_and_binding(v2_env) -> None:
    status, payload = call("POST", f"{ROOT}/releases:publish", {}, {"Idempotency-Key": "v2-publish"})
    assert status == 201, payload
    release = data_of(payload)
    assert release["release_id"].startswith("rel_")
    assert release["status"] == "ready"
    assert release["binding_status"] == "ready"
    assert release["is_active"] is True

    status, payload = call("GET", f"{ROOT}/releases/{release['release_id']}")
    assert status == 200, payload
    assert data_of(payload)["binding_status"] == "ready"

    status, payload = call("POST", f"{ROOT}/releases/{release['release_id']}:bind", {},
                           {"Idempotency-Key": "v2-bind"})
    assert status == 200, payload
    assert data_of(payload)["status"] == "ready"

    status, payload = call("POST", f"{ROOT}/sessions", {"session_id": "session-v2", "release_id": release["release_id"]},
                           {"Idempotency-Key": "v2-session"})
    assert status == 201, payload
    assert data_of(payload)["release_id"] == release["release_id"]
