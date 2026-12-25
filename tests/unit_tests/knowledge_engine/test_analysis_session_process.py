# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Analysis work and budget mutations belong to the real service process."""
from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
import urllib.error
import urllib.request

import pytest

# 显式导入域模块，登记 /v1 的分析接口（注册表 DOMAINS 由集成者统一加）。
# 派生的知识服务子进程为了取回 _serve 也会导入本模块，所以子进程里同样完成登记。
from dataswarm.knowledge.service.v1.domains import analysis as analysis_routes  # noqa: F401


def _serve(connection):
    from dataswarm.knowledge.engine.analysis import fetch_service
    from dataswarm.knowledge.service import __main__ as engine

    fetch_service.service.build_context = lambda *_a, **_k: {
        "route": "full_context", "packs": {"schema_tables": [
            {"source_id": "orders", "table": "orders", "table_id": "orders", "columns": []}]},
        "semantic_versions": {}}

    server = engine.create_server("127.0.0.1", 0)
    engine.install_handler(server)
    connection.send((server.server_address[1], os.getpid()))
    connection.close()
    server.serve_forever()


@pytest.fixture
def service_process(tmp_path, monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_store
    from dataswarm.knowledge.engine.datasource import store as sources
    from dataswarm.knowledge.service.internal_auth import get_struct_change_token

    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATASWARM_METRICS_EMB_ENABLED", "false")
    for name in ("JIUWENSWARM_ORCH_DB", "JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_WORKSPACE_ID"):
        monkeypatch.delenv(name, raising=False)
    workspace_store.create_workspace("Owner", workspace_id="owner")
    workspace_store.create_workspace("Other", workspace_id="other")
    business = tmp_path / "business.db"
    with sqlite3.connect(business) as db:
        db.execute("CREATE TABLE orders (amount INTEGER)")
    sources.insert_source("orders", "sqlite", "Orders", {"path": str(business)},
                          f"sqlite://{business}", workspace_id="owner")
    token = get_struct_change_token()
    context = multiprocessing.get_context("spawn")
    processes = []

    def start_process():
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(target=_serve, args=(sending,), daemon=True)
        processes.append(process)
        process.start()
        sending.close()
        try:
            assert receiving.poll(30), "knowledge service did not become ready"
            port, pid = receiving.recv()
        finally:
            receiving.close()
        monkeypatch.setenv("DATASWARM_ENGINE_URL", f"http://127.0.0.1:{port}")
        return port, pid

    def restart():
        processes[-1].terminate()
        processes[-1].join(10)
        return start_process()

    try:
        port, pid = start_process()
        yield port, pid, token, restart
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(10)


def test_service_preserves_plan_without_plugin_and_owns_budget_and_recovery(service_process):
    from dataswarm.knowledge.client.analysis_client import AnalysisClient

    _port, pid, _token, _restart = service_process
    assert pid != os.getpid()
    client = AnalysisClient()
    bound = {"session_id": "chat-owner", "workspace_id": "owner"}
    started = client.call("invoke", **bound, action="start", payload={"question_raw": "Compare sales"},
                          skill_loaded=True, skill_available=True, initial_usage={"model_calls": 1, "model_tokens": 10})
    aid = started["analysis_id"]
    assert started["executor_pid"] == pid
    planned = client.call("invoke", **bound, analysis_id=aid, action="submit-plan", payload={
        "intent": {"question_raw": "Compare sales", "question_std": "Compare sales", "intent": "analysis",
                   "goals": ["Compare sales"]},
        "tasks": [{"task_id": "sales", "query_text": "Compare sales", "purpose": "Compare sales",
                   "source_id": "orders", "goal_ids": ["g1"], "expected_output": "sales comparison"}]})
    assert planned["executor_pid"] == pid
    view = client.call("view", **bound, analysis_id=aid)
    assert planned["receipt"]["reason"] == "analysis_worker_unavailable"
    assert planned["receipt"]["plan_saved"]
    assert view["state"]["tasks"]["sales"]["status"] == "planned"
    blocked = client.call("invoke", **bound, analysis_id=aid, action="dispatch", payload={})
    assert blocked["receipt"]["reason"] == "analysis_worker_unavailable"
    assert client.call("view", **bound, analysis_id=aid)["state"] == view["state"]
    # A new host adapter reconnects to the same service-owned analysis.
    recreated = AnalysisClient()
    assert recreated.call("begin", **bound)["analysis_id"] == aid
    reservation = {"input_tokens": 20, "input_digest": "f" * 64, "max_output_tokens": 32, "request_id": "parent-call-1"}
    ticket = recreated.call("reserve-model", **bound, analysis_id=aid, **reservation)["ticket"]
    assert recreated.call("reserve-model", **bound, analysis_id=aid, **reservation)["ticket"] == ticket
    for invalid in ({"input_tokens": -1}, {"input_tokens": True}, {"input_digest": "bad"},
                    {"input_text": "private"}, {"input_tokens": 21}, {"input_digest": "0" * 64}):
        with pytest.raises(ValueError):
            recreated.call("reserve-model", **bound, analysis_id=aid, **{**reservation, **invalid})
    recreated.call("settle-model", **bound, analysis_id=aid, ticket=ticket, actual_tokens=12)
    state = recreated.call("view", **bound, analysis_id=aid)
    assert state["snapshot"]["analysis_id"] == aid
    assert state["state"]["usage"]["model_calls"] == 2
    assert state["state"]["usage"]["model_tokens"] == 22
    recreated.call("settle-model", **bound, analysis_id=aid, ticket=ticket, actual_tokens=12)
    assert recreated.call("view", **bound, analysis_id=aid)["state"]["usage"] == state["state"]["usage"]
    with pytest.raises(ValueError, match="does not belong"):
        client.call("view", workspace_id="owner", session_id="different-chat", analysis_id=aid)
    with pytest.raises(ValueError, match="not found"):
        client.call("view", workspace_id="other", session_id="chat-owner", analysis_id=aid)
    with pytest.raises(ValueError, match="model ticket"):
        client.call("settle-model", **bound, analysis_id=aid, ticket="model-forged", actual_tokens=0)


def test_plugin_dispatch_and_usage_across_process_boundary(service_process):
    from dataswarm.knowledge.client.analysis_client import AnalysisClient

    client = AnalysisClient()
    bound = {"session_id": "chat-plugin", "workspace_id": "owner"}
    started = client.call("invoke", **bound, action="start", payload={"question_raw": "Compare sales"},
                          skill_loaded=True, skill_available=True)
    bound["analysis_id"] = started["analysis_id"]
    planned = client.call("invoke", **bound, plugin=True, action="submit-plan", payload={
        "intent": {"question_raw": "Compare sales", "question_std": "Compare sales", "intent": "analysis",
                   "goals": ["Compare sales"]},
        "tasks": [{"task_id": "sales", "query_text": "Compare sales", "purpose": "Compare sales",
                   "source_id": "orders", "goal_ids": ["g1"], "expected_output": "sales comparison"}]})
    job, = planned["jobs"]
    assert "prompt" not in job and "query" not in job and "messages" not in job
    assert job["materials"]["request"]["question_raw"] == "Compare sales"
    assert job["calls"] > 0 and job["tokens"] > 0
    assert job["id"] not in json.dumps(planned["receipt"])
    with pytest.raises(ValueError, match="does not belong"):
        client.call("worker-step", **{**bound, "session_id": "other"}, grant_id=job["id"], proposal={})
    result = client.call("worker-step", **bound, grant_id=job["id"],
                         proposal={"action": "cannot_execute", "reason": "insufficient data"})
    assert result["done"]
    receipts = [{"id": job["id"], "calls": 1, "tokens": 123}]
    for _ in range(2):
        settled = client.call("worker-results", **bound, receipts=receipts)
        assert settled["receipt"]["pending_task_ids"] == []
    usage = client.call("view", **bound)["state"]["usage"]
    assert usage["model_calls"] == 1 and usage["model_tokens"] == 123


def test_internal_budget_operations_require_instance_token(service_process):
    port, _pid, _token, _restart = service_process
    # 预占额度的操作是宿主专属接口：操作在地址里，请求体只有操作自己的参数
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/workspaces/owner/analysis-sessions/chat-owner:reserve-model",
        data=json.dumps({"analysis_id": "analysis-nope"}).encode(), headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as denied:
        urllib.request.urlopen(request, timeout=5)
    # 旧的内部接口对缺令牌回答 403；/v1 把「没通过认证」统一为 401，没带令牌的请求到不了账本
    assert denied.value.code == 401
    assert json.loads(denied.value.read())["error"]["code"] == "AUTHENTICATION_FAILED"


def test_service_restart_recovers_ownership_and_budget_without_a_new_analysis(service_process):
    from dataswarm.knowledge.client.analysis_client import AnalysisClient

    _port, pid, _token, restart = service_process
    client = AnalysisClient()
    bound = {"session_id": "restart-owner", "workspace_id": "owner"}
    aid = client.call("invoke", **bound, action="start", payload={"question_raw": "Compare"},
                      skill_loaded=True, skill_available=True)["analysis_id"]
    reservation = {"analysis_id": aid, "input_tokens": 10, "input_digest": "b" * 64, "max_output_tokens": 32,
                   "request_id": "stable-parent-request"}
    ticket = client.call("reserve-model", **bound, **reservation)["ticket"]
    before = client.call("view", **bound, analysis_id=aid)["state"]["usage"]
    assert before["model_calls"] == 1
    _port, new_pid = restart()
    assert new_pid != pid
    assert client.call("begin", **bound)["analysis_id"] == aid
    assert client.call("reserve-model", **bound, **reservation)["ticket"] == ticket
    assert client.call("view", **bound, analysis_id=aid)["state"]["usage"] == before
    client.call("settle-model", **bound, analysis_id=aid, ticket=ticket, actual_tokens=9)
    after = client.call("view", **bound, analysis_id=aid)["state"]["usage"]
    assert after["model_calls"] == 1 and after["model_tokens"] == 9
