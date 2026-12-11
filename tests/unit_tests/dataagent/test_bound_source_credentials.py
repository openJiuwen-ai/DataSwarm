# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Saved relational credentials resolve only within the selected workspace.

No business server is contacted. Cross-workspace binding and credential
fallback were removed (multi-source: sources belong to their workspace).
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.datasource import registry, service, store
from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.common import workspace_context as wc, workspace_store


@pytest.fixture
def workspaces(tmp_path, monkeypatch):
    config = tmp_path / "datasource.yaml"
    config.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(workspace_store, "_config_dir", lambda: tmp_path)
    monkeypatch.setattr(workspace_store, "_registry_path", lambda: tmp_path / "workspaces.db")
    monkeypatch.setattr(wc, "_config_path", lambda: config)
    monkeypatch.setattr(dbc, "_DATASOURCE_CONFIG", config)
    monkeypatch.setattr(dbc, "_SOURCE_CREDS_CACHE", {})
    monkeypatch.setattr(store, "_initialized_refs", set())
    monkeypatch.setattr(service, "_trigger_binding_collection", lambda *args: None)
    monkeypatch.setattr(service, "_trigger_schema_derivation", lambda *args: None)
    for key in ("JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_ORCH_DB", "JIUWENSWARM_WORKSPACE_ID"):
        monkeypatch.delenv(key, raising=False)
    root = Path(__file__).resolve().parents[3]
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(root / "deploy" / "schema"))
    token = wc.set_current(None)
    owner = workspace_store.create_workspace("Owner", workspace_id="owner")
    consumer = workspace_store.create_workspace("Consumer", workspace_id="consumer")
    try:
        yield owner, consumer
    finally:
        dbc.close_all()
        wc.reset(token)


def save(kind="postgresql", extras=None, workspace_id="owner", source_id="relational"):
    port = {"postgresql": 5432, "sqlserver": 1433, "doris": 9030}[kind]
    config = dict(host="credentials-test.invalid", port=port, database="business",
                  user="saved-user", password="private-saved-password", **(extras or {}))
    ref = registry.get_source_type(kind).build_ref(config)
    store.insert_source(source_id, kind, source_id, config, ref, workspace_id=workspace_id)
    return ref, config


@pytest.mark.parametrize("binding", ["", "postgresql://credentials-test.invalid:5432/other",
                                     "postgresql://credentials-test.invalid:5432/business/"])
def test_unbound_or_similar_reference_does_not_search_other_spaces(workspaces, monkeypatch, binding):
    owner, consumer = workspaces
    ref, config = save()
    workspace_store.update_business_ref("consumer", binding)
    original = store._connect

    def connect(meta_ref):
        assert meta_ref == consumer["metadata_db_ref"]
        return original(meta_ref)
    monkeypatch.setattr(store, "_connect", connect)
    assert store.find_credentials("postgresql", config["host"], 5432, "business", "consumer") == {}


def test_unselected_multiple_workspaces_never_search_secrets(workspaces, monkeypatch):
    ref, config = save()
    monkeypatch.setattr(store, "_connect", lambda *args: pytest.fail("No selected workspace"))
    assert store.find_credentials("postgresql", config["host"], 5432, "business") == {}


def test_metadata_own_credentials_do_not_query_its_registry(monkeypatch):
    ref = "mysql://metadata.invalid:3306/meta"
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", ref)
    monkeypatch.setattr(store, "_ensure_table", lambda *args: pytest.fail("Self lookup must not ensure"))
    monkeypatch.setattr(store, "_connect", lambda *args: pytest.fail("Self lookup must not connect"))
    assert store.find_credentials("mysql", "metadata.invalid", 3306, "meta") == {}


def test_metadata_initialization_reentry_does_not_resolve_or_deadlock(monkeypatch):
    ref = "mysql://metadata.invalid:3306/meta"
    monkeypatch.setattr(store, "_resolve_db_ref", lambda *args: pytest.fail("Reentry must short circuit"))
    completed = []

    def lookup():
        store._ensuring_ref.ref = ref
        try:
            with store._init_lock:
                completed.append(store.find_credentials("mysql", "metadata.invalid", 3306, "meta"))
        finally:
            store._ensuring_ref.ref = None
    thread = threading.Thread(target=lookup, daemon=True)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive(), "Credential lookup reentered the held schema initialization lock"
    assert completed == [{}]
