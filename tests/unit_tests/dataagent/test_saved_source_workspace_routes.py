# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local HTTP-dispatch regressions for saved non-SQL source workspace lookup.

Real temporary SQLite registry/metadata and real DDL connector are used. Only
background enrichment and semantic scheduling are intercepted to avoid LLM calls or tasks
outliving the fixture. Requests go through the ``/v1`` routes, where the workspace is part of the path.
"""
from __future__ import annotations

from functools import partial
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.common import workspace_context as wc
from dataswarm.knowledge.engine.common import workspace_store
from dataswarm.knowledge.engine.datasource import store
from dataswarm.knowledge.engine.knowledge import schema_enrichment
from dataswarm.knowledge.engine.semantic import service as semantic_service
from dataswarm.knowledge.service.v1.domains import data_sources  # noqa: F401 —— 导入即登记接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, memory_store


@pytest.fixture
def isolated_workspaces(tmp_path, monkeypatch):
    config = tmp_path / "datasource.yaml"
    config.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(workspace_store, "_config_dir", lambda: tmp_path)
    monkeypatch.setattr(workspace_store, "_registry_path", lambda: tmp_path / "workspaces.db")
    monkeypatch.setattr(wc, "_config_path", lambda: config)
    monkeypatch.setattr(dbc, "_DATASOURCE_CONFIG", config)
    monkeypatch.setattr(store, "_initialized_refs", set())
    monkeypatch.setattr(dbc, "_SOURCE_CREDS_CACHE", {})
    for key in ("JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_ORCH_DB", "JIUWENSWARM_WORKSPACE_ID"):
        monkeypatch.delenv(key, raising=False)
    root = Path(__file__).resolve().parents[3]
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(root / "deploy" / "schema"))
    submitted = []

    def capture_submit(workspace_id, *, db_ref="", source_id=""):
        submitted.append({"workspace_id": workspace_id, "db_ref": db_ref, "source_id": source_id})
        return {"status": "queued"}
    monkeypatch.setattr(schema_enrichment, "submit", capture_submit)
    semantic_runs = []
    def capture_semantic_run(source_id, workspace_id, *, trigger_type):
        semantic_runs.append({"workspace_id": workspace_id, "source_id": source_id,
                              "trigger_type": trigger_type})
        return {"run_id": f"captured-semantic-{len(semantic_runs)}", "status": "queued"}
    monkeypatch.setattr(semantic_service, "start_run_for_binding",
                        partial(capture_semantic_run, trigger_type="binding"))
    monkeypatch.setattr(semantic_service, "start_run_for_query",
                        partial(capture_semantic_run, trigger_type="query_feedback"))
    token = wc.set_current(None)
    try:
        # 幂等记录放内存：登记接口有副作用，测试不往数据目录写幂等记录
        with memory_store():
            yield {"derivations": submitted, "semantic_runs": semantic_runs}
    finally:
        dbc.close_all()
        wc.reset(token)


def create_and_update(workspace_id):
    body = {"source_id": "local_ddl", "type": "ddl",
            "ddl_text": "CREATE TABLE orders (order_id BIGINT PRIMARY KEY)", "dialect": "postgres"}
    status, payload = call("POST", f"/v1/workspaces/{workspace_id}/data-sources", body,
                           {"Idempotency-Key": "create-local-ddl"})
    assert status == 201, payload  # 注册即绑定（多源：无独立 bound 字段）
    created = data_of(payload)
    assert created["schema_derivation"] == {"status": "queued"}
    assert created["semantic_collection"] == {
        "status": "queued", "run_id": "captured-semantic-1", "run_status": "queued"}
    # 编辑时数据源编号来自路径，不再放进请求体
    status, payload = call(
        "PATCH", f"/v1/workspaces/{workspace_id}/data-sources/local_ddl",
        {"type": body["type"], "dialect": body["dialect"],
         "ddl_text": "CREATE TABLE orders (order_id BIGINT PRIMARY KEY, amount DECIMAL(12,2))"})
    assert status == 200, payload
    updated = data_of(payload)
    assert updated["db_ref"] != created["db_ref"]
    return updated["db_ref"]


def assert_metadata(result):
    assert result["table_count"] == 1 and result["tables"][0]["table"] == "orders"
    assert {col["name"] for col in result["tables"][0]["columns"]} == {"order_id", "amount"}


def snapshot(workspace_id):
    status, payload = call(
        "POST", f"/v1/workspaces/{workspace_id}/data-sources/local_ddl/catalog/tables:schema-snapshot", {})
    assert status == 200, payload
    return data_of(payload)


def test_explicit_workspace_in_path_restores_saved_ddl_after_service_update(isolated_workspaces):
    workspace_store.create_workspace("Owner", workspace_id="owner")
    create_and_update("owner")
    assert_metadata(snapshot("owner"))
    assert wc.selected_workspace_id() is None, "HTTP context must reset after dispatch"
    assert isolated_workspaces["semantic_runs"] == [
        {"workspace_id": "owner", "source_id": "local_ddl", "trigger_type": "binding"}]


def test_implicit_single_workspace_restores_saved_ddl_after_service_update(isolated_workspaces):
    workspace_store.create_workspace("Only workspace", workspace_id="only")
    # 调用方没有指定工作空间时先问引擎当前是哪个；只有一个工作空间时它就是当前工作空间
    status, payload = call("GET", "/v1/workspaces:current")
    assert status == 200 and data_of(payload)["workspace_id"] == "only"
    ref = create_and_update("only")
    assert wc.current_workspace().workspace_id == "only" and wc.selected_workspace_id() is None
    assert store.get_source("local_ddl")["db_ref"] == ref
    assert_metadata(snapshot("only"))
    assert isolated_workspaces["semantic_runs"] == [
        {"workspace_id": "only", "source_id": "local_ddl", "trigger_type": "binding"}]


def saved_redis_pair():
    owner = workspace_store.create_workspace("Owner", workspace_id="owner")
    consumer = workspace_store.create_workspace("Consumer", workspace_id="consumer")
    ref = "redis://test.invalid:6379/2"
    config = {"host": "test.invalid", "port": 6379, "db": 2,
              "password": "private-owner-password", "datasets": "hash:orders:*"}
    store.insert_source("redis-source", "redis", "Saved Redis", config, ref, workspace_id="owner")
    return owner, consumer, ref, config


@pytest.mark.parametrize("binding", ["", "redis://test.invalid:6379/3", "redis://test.invalid:6379/2/"])
def test_other_workspace_is_not_read_without_exact_binding(isolated_workspaces, monkeypatch, binding):
    owner, consumer, ref, config = saved_redis_pair()
    workspace_store.update_business_ref("consumer", binding)
    original = store._connect
    visited = []

    def connect(meta_ref):
        visited.append(meta_ref)
        assert meta_ref == consumer["metadata_db_ref"], "Unbound lookup must not read another workspace"
        return original(meta_ref)
    monkeypatch.setattr(store, "_connect", connect)
    assert store.find_config_by_ref(ref, "redis", workspace_id="consumer") is None
    assert visited == [consumer["metadata_db_ref"]]


@pytest.mark.parametrize("env_key", ["JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_ORCH_DB"])
def test_explicit_metadata_override_does_not_search_workspace_registries(
    isolated_workspaces, tmp_path, monkeypatch, env_key
):
    owner, consumer, ref, config = saved_redis_pair()
    workspace_store.update_business_ref("consumer", ref)
    override = f"sqlite://{tmp_path / 'override.db'}"
    monkeypatch.setenv(env_key, override)
    original = store._connect

    def connect(meta_ref):
        assert meta_ref == override, "Explicit override must not fall back to registered workspaces"
        return original(meta_ref)
    monkeypatch.setattr(store, "_connect", connect)
    assert store.find_config_by_ref(ref, "redis") is None


def test_unselected_multiple_workspaces_do_not_open_metadata(isolated_workspaces, monkeypatch):
    owner, consumer, ref, config = saved_redis_pair()
    monkeypatch.setattr(
        store, "_connect", lambda *args: pytest.fail("Unselected multiple workspaces must not search metadata")
    )
    assert store.find_config_by_ref(ref, "redis") is None


def test_standalone_ref_finds_no_config_in_implicit_workspace(isolated_workspaces, monkeypatch):
    # 多源：源归属由 dw_datasources 决定，未注册 ref 查询元库返回 None（不再靠
    # business_db_ref 提前短路）
    workspace_store.create_workspace("Only", workspace_id="only")
    workspace_store.update_business_ref("only", "ddl://0123456789abcdef")
    assert store.find_config_by_ref("redis://test.invalid:6379/2", "redis") is None


def test_invalid_workspace_registry_is_not_hidden_as_missing_source(isolated_workspaces, monkeypatch):
    def invalid():
        raise wc.WorkspaceContextError("invalid custom workspace registry")
    monkeypatch.setattr(wc, "_workspace_records", invalid)
    with pytest.raises(wc.WorkspaceContextError, match="invalid custom workspace registry"):
        store.find_config_by_ref("redis://test.invalid:6379/2", "redis")
