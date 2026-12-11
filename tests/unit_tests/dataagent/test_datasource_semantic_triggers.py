# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source registration reports metadata collection outcomes for every supported source family."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.datasource import service
from dataswarm.knowledge.engine.semantic import service as semantic_service
from dataswarm.knowledge.engine.common import workspace_context, workspace_store


@pytest.fixture()
def binding_env(monkeypatch):
    state = {"sources": {}, "bindings": {}, "lookups": []}

    def find_source(source_id, workspace_id=None):
        state["lookups"].append((source_id, workspace_id))
        return state["sources"].get((workspace_id, source_id))

    def update_ref(workspace_id, db_ref):
        state["bindings"][workspace_id] = db_ref
        return {"workspace_id": workspace_id}

    monkeypatch.setattr(service, "_store", SimpleNamespace(find_source=find_source))
    monkeypatch.setattr(
        workspace_context,
        "resolve",
        lambda ws: SimpleNamespace(workspace_id=ws, business_db_ref=state["bindings"].get(ws, "")),
    )
    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda ws: False)
    monkeypatch.setattr(workspace_store, "update_business_ref", update_ref)
    monkeypatch.setattr(service, "_trigger_schema_derivation", lambda *args: {"status": "queued"})
    return state


@pytest.mark.parametrize(
    "source_type",
    [
        "mysql",
        "postgresql",
        "sqlserver",
        "doris",
        "starrocks",
        "hologres",
        "sqlite",
        "duckdb",
        "csv",
        "excel",
        "parquet",
        "json",
        "s3",
        "oss",
        "hdfs",
        "sftp",
    ],
)
def test_trigger_delegates_all_source_types_to_capability_aware_startup(monkeypatch, source_type):
    calls = []
    monkeypatch.setattr(
        semantic_service,
        "start_run_for_binding",
        lambda sid, ws: calls.append((sid, ws)) or {"run_id": "run-1", "status": "running"},
    )

    result = service._trigger_binding_collection("src", "ws-a")

    assert calls == [("src", "ws-a")]
    assert result == {
        "status": "queued",
        "run_id": "run-1",
        "run_status": "running",
    }


@pytest.mark.parametrize(
    "status,reason",
    [
        ("unsupported", "metadata_collection_unsupported"),
        ("disabled", "source_disabled"),
        ("source_not_found", "source_not_found"),
    ],
)
def test_trigger_preserves_declined_startup_status(monkeypatch, status, reason):
    outcome = {"status": status, "reason": reason, "warnings": [reason]}
    monkeypatch.setattr(semantic_service, "start_run_for_binding", lambda *args: outcome)

    result = service._trigger_binding_collection("src", "ws-a")

    assert result == outcome
    assert "run_id" not in result


def test_create_and_auto_bind_file_source_triggers_collection(monkeypatch, binding_env, tmp_path):
    calls = []

    def insert_source(source_id, source_type, name, config, db_ref, workspace_id=None, **kwargs):
        source = {
            "source_id": source_id,
            "source_type": source_type,
            "db_ref": db_ref,
            "config": config,
            "enabled": True,
        }
        binding_env["sources"][(workspace_id, source_id)] = source
        return source

    monkeypatch.setattr(service._store, "insert_source", insert_source, raising=False)
    monkeypatch.setattr(service, "_invalidate_creds_cache", lambda: None)
    monkeypatch.setattr(
        semantic_service,
        "start_run_for_binding",
        lambda sid, ws: calls.append((sid, ws)) or {"run_id": "file-run", "status": "queued"},
    )

    # 目录源注册校验（F-083）：空目录会被拒，塞一个 csv 文件保持原测试意图
    (tmp_path / "orders.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    result = service.create_source(
        {
            "source_id": "csv-src",
            "type": "csv",
            "path": str(tmp_path),
            "workspace_id": "ws-a",
        }
    )

    assert result["ok"] is True  # 注册即绑定（多源：create 无独立 bound 字段）
    assert result["semantic_collection"]["run_id"] == "file-run"
    assert calls == [("csv-src", "ws-a")]


def test_trigger_failure_returns_trigger_failed_without_exposing_credentials(monkeypatch):
    def fail(*args):
        raise RuntimeError("postgresql://user:private-password@db/shop")

    monkeypatch.setattr(semantic_service, "start_run_for_binding", fail)
    result = service._trigger_binding_collection("src", "ws-a")

    assert result == {
        "status": "trigger_failed",
        "error": "RuntimeError",
        "reason": "semantic_collection_trigger_failed",
        "warnings": ["semantic_collection_trigger_failed"],
    }
    assert "private-password" not in repr(result)


def test_failed_run_is_not_reported_as_queued(monkeypatch):
    outcome = {
        "run_id": "failed-run",
        "status": "failed",
        "reason": "thread_start_failed",
        "warnings": ["thread_start_failed"],
    }
    monkeypatch.setattr(semantic_service, "start_run_for_binding", lambda *args: outcome)

    result = service._trigger_binding_collection("src", "ws-a")

    assert result == {**outcome, "run_status": "failed"}


def test_scheduler_flag_does_not_disable_binding_collection(monkeypatch):
    monkeypatch.setenv("DATAAGENT_SEMANTIC_P0_ENABLED", "0")
    monkeypatch.setattr(
        semantic_service,
        "start_run_for_binding",
        lambda *args: {
            "run_id": "binding-run",
            "status": "queued",
        },
    )
    assert service._trigger_binding_collection("src", "ws-a")["run_id"] == "binding-run"
