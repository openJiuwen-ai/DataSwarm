# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real metadata coordination, physical-read sharing and named common inputs."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal
import json
import multiprocessing
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import budget_service as budget, contracts, data_products, execute, fetch_service as fetch, query_coordinator, query_store, task_store, worker_grants
from dataswarm.knowledge.engine.common import workspace_context


@pytest.fixture
def shared_env(monkeypatch, tmp_path):
    context = SimpleNamespace(workspace_id="ws", metadata_db_ref=f"sqlite://{tmp_path / 'meta.db'}",
                              business_db_ref="duckdb://test")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(fetch, "_artifact_dir", lambda aid, tid: _folder(tmp_path / aid / tid))
    monkeypatch.setattr(fetch.service, "build_context", lambda *_a, **_k: {
        "route": "full_context", "packs": {"schema_tables": [{"source_id": "src", "table": "orders",
                                                                 "table_id": "orders", "columns": []}]},
        "semantic_versions": {}})
    from dataswarm.knowledge.engine.semantic import repository
    from dataswarm.knowledge.engine.datasource import store

    monkeypatch.setattr(repository, "latest_published_snapshot", lambda *_: None)
    monkeypatch.setattr(store, "find_source", lambda *_a, **_k: {"db_ref": "duckdb://test"})
    monkeypatch.setattr(store, "find_local_source", lambda *_a, **_k: {
        "source_id": "src", "source_type": "duckdb", "enabled": True, "db_ref": "duckdb://test",
        "binding_generation": 1, "config": {}})
    # 多源：_public_context 构造 source_catalog 需 list_sources_readonly（可用源清单）
    monkeypatch.setattr(store, "list_sources_readonly", lambda workspace_id=None: [
        {"source_id": "src", "workspace_id": "ws", "source_type": "duckdb", "enabled": True,
         "db_ref": "duckdb://test", "config": {}}])
    monkeypatch.setattr(execute, "_authorized_ref", lambda *_: "duckdb://test")
    monkeypatch.setattr(execute, "_source_type_of", lambda *_: "duckdb")
    monkeypatch.setattr(execute, "_structure_compatible", lambda *_a, **_k: None)
    analysis_id = fetch.start({"limits": {"max_concurrent": 3}, "question_raw": "Compare"})["analysis_id"]
    with task_store.mutate(analysis_id) as state:
        state["intent"] = contracts.IntentSpec(question_raw="Compare", question_std="Compare",
                                               intent="analysis", goals=["Compare"]).model_dump()
    fetch.context({"analysis_id": analysis_id, "attempt_id": "context"})
    return analysis_id, tmp_path


def _folder(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


def _task(task_id, **extra):
    return {"task_id": task_id, "query_text": task_id, "purpose": "Compare", "goal_ids": ["g1"],
            "source_id": "src", "expected_output": "total", **extra}


def test_required_user_goal_cannot_be_left_only_in_optional_core_task(shared_env):
    aid, _ = shared_env
    with task_store.mutate(aid) as state:
        state["intent"]["goals"] = ["趋势", "账户"]
        state["intent"]["goal_basis"] = {"g1": {"origin": "user", "reason": "用户要求趋势"},
                                        "g2": {"origin": "user", "reason": "用户要求账户"}}
    result = fetch.submit_plan({"analysis_id": aid, "tasks": [
        _task("trend", required=False), _task("accounts", goal_ids=["g2"])]})
    assert result["promoted_task_ids"] == ["trend"]
    assert {item["task"]["task_id"] for item in fetch.dispatch({"analysis_id": aid})["tasks"]} == {"trend", "accounts"}


def test_dispatch_repairs_legacy_unexecuted_goal_task_without_changing_other_history(shared_env):
    aid, _ = shared_env
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("trend")]})
    with task_store.mutate(aid) as state:
        state["tasks"]["trend"]["spec"]["required"] = False
    assert fetch.dispatch({"analysis_id": aid})["tasks"][0]["task"]["task_id"] == "trend"


def test_plain_dependency_runs_on_partial_upstream_evidence_but_common_output_stays_strict(shared_env):
    aid, _ = shared_env
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("rank"), _task("profile", depends_on=["rank"])]})
    with task_store.mutate(aid) as state:
        state["tasks"]["rank"].update(status="succeeded", completion={"status": "partial",
            "summary": "排名已取得，金额模式待补查", "evidence_refs": ["rank-result"],
            "remaining_questions": ["金额分布"]}, result={"evidence_id": "rank-result", "quality": "usable"})
    result = fetch.dispatch({"analysis_id": aid})
    assert [item["task"]["task_id"] for item in result["tasks"]] == ["profile"]
    assert task_store.get(aid)["tasks"]["rank"]["completion"]["status"] == "partial"


def test_optional_alternative_for_an_already_covered_goal_remains_optional(shared_env):
    aid, _ = shared_env
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("core"), _task("alternative", required=False)]})
    assert [item["task"]["task_id"] for item in fetch.dispatch({"analysis_id": aid})["tasks"]] == ["core"]
    assert not task_store.get(aid)["tasks"]["alternative"]["spec"]["required"]


@pytest.mark.asyncio
async def test_partial_rank_automatically_starts_profile_and_recovers_old_dependency_cancel(shared_env, monkeypatch, native_workers):
    """Exercise submission, thread execution, partial return and dependent execution."""
    aid, _ = shared_env
    from dataswarm.knowledge.client import analysis_rail as module

    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("rank"), _task("profile", depends_on=["rank"])]})
    # Old runs may already contain this erroneous cancellation; do not reset
    # executed history or bypass unrelated cancellation/security failures.
    with task_store.mutate(aid) as state:
        state["tasks"]["profile"].update(status="cancelled", last_error={"reason": "dependency_failed"})
    profile_started, release_profile = threading.Event(), threading.Event()
    calls = []

    def complete(request):
        tid = request["task_id"]
        calls.append(tid)
        if tid == "profile":
            profile_started.set()
            assert release_profile.wait(timeout=10)
        with task_store.mutate(aid) as state:
            state["tasks"][tid].update(status="succeeded", result={"evidence_id": tid + "-result", "quality": "usable"},
                completion={"status": "partial" if tid == "rank" else "completed", "summary": tid + "结论",
                            "evidence_refs": [tid + "-result"], "remaining_questions": ["其他疑点"] if tid == "rank" else []})
        return {"status": "completed"}

    native_workers(rail, complete)
    try:
        result = await rail.invoke("dispatch", {})
        assert profile_started.wait(timeout=5)
        assert [entry["task_id"] for entry in result["fetch_results"]] == ["rank"]
        assert result["pending_task_ids"] == ["profile"]
    finally:
        release_profile.set()
    final = await rail.invoke("fetch-run", {"task_id": "profile"})
    assert [entry["task_id"] for entry in final["fetch_results"]] == ["profile"]
    assert final["pending_task_ids"] == [] and calls == ["rank", "profile"]
    assert task_store.get(aid)["tasks"]["rank"]["completion"]["status"] == "partial"


@pytest.mark.parametrize("issue", ["stale", "unverified", "acceptance_failed", "security"])
def test_partial_upstream_cannot_release_dependency_with_invalid_evidence(shared_env, issue):
    aid, _ = shared_env
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("rank"), _task("profile", depends_on=["rank"])]})
    with task_store.mutate(aid) as state:
        upstream = state["tasks"]["rank"]
        upstream.update(status="succeeded", result={"evidence_id": "rank-result", "quality": "usable"},
                        completion={"status": "partial", "evidence_refs": ["rank-result"]})
        if issue == "stale":
            upstream["result"]["quality"] = "stale"
        elif issue == "unverified":
            upstream["completion"]["unverified_evidence_refs"] = ["missing"]
        elif issue == "acceptance_failed":
            upstream["acceptance_result"] = {"status": "failed"}
        else:
            upstream["last_error"] = {"reason": "authorization"}
    assert fetch.dispatch({"analysis_id": aid})["tasks"] == []
    assert task_store.get(aid)["tasks"]["profile"]["status"] == "cancelled"


def test_concurrent_physical_reads_share_result_but_not_task_metadata(shared_env, monkeypatch):
    aid, _ = shared_env
    calls = []
    barrier = threading.Barrier(3)

    def read(*_a, **_k):
        calls.append(1)
        time.sleep(0.2)
        return {"ok": True, "columns": ["total"], "rows": [[Decimal("12.30")]], "row_count": 1}

    monkeypatch.setattr(execute.sql_service, "run_sql", read)

    def submit(index):
        barrier.wait(timeout=10)
        return execute.execute_request({"analysis_id": aid, "component_id": str(index),
                                        "source_id": "src", "sql": "SELECT SUM(amount) total FROM orders"})

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(submit, range(3)))
    assert len(calls) == 1
    assert len({r["shared_query_id"] for r in results}) == 1
    assert sum(r["query_reused"] for r in results) == 2
    assert {r["component_id"] for r in results} == {"0", "1", "2"}
    assert all(r["rows"] == [[Decimal("12.30")]] for r in results)
    execute.execute_request({"analysis_id": aid, "source_id": "src", "sql": "SELECT 2"})
    assert len(calls) == 2


def test_compiled_reads_reuse_without_skipping_verification(shared_env, monkeypatch):
    aid, _ = shared_env
    calls, verified = [], []
    monkeypatch.setattr(execute, "_verify_compile_record", lambda _w, q, *_a: verified.append(q))
    monkeypatch.setattr(execute, "_revoked_selected", lambda *_: None)
    monkeypatch.setattr(execute.sql_service, "run_sql", lambda *_a, **_k: calls.append(1) or {
        "ok": True, "columns": ["n"], "rows": [[1]], "row_count": 1})
    request = {"analysis_id": aid, "source_id": "src", "sql_template": "SELECT 1", "params": [],
               "selected": [{"metric_key": "count"}]}
    one = execute.execute_request({**request, "compile_query_id": "compile1"})
    two = execute.execute_request({**request, "compile_query_id": "compile2"})
    assert one["authoritative"] and two["authoritative"] and two["query_reused"]
    assert len(calls) == 1 and "compile1" in verified and "compile2" in verified
    monkeypatch.setattr(execute, "_revoked_selected", lambda *_: "count")
    blocked = execute.execute_request({**request, "compile_query_id": "compile2"})
    assert not blocked["ok"] and len(calls) == 1


@pytest.mark.parametrize("sql", ["SELECT random()", "SELECT CURRENT_TIMESTAMP", "SELECT my_udf(1)",
                                  "SELECT @session_variable", "SELECT CURRENT_USER", "SELECT UNIX_TIMESTAMP()"])
def test_volatile_or_unknown_functions_bypass_sharing(sql):
    assert query_coordinator.query_key(sql, "mysql", {}) is None


def test_identity_preserves_values_hints_limits_and_scope():
    key = query_coordinator.query_key
    base = key("SELECT 'a  b'", "mysql", {"limit": 10, "source": "s1"})
    assert base != key("SELECT 'a b'", "mysql", {"limit": 10, "source": "s1"})
    assert base != key("SELECT 'a  b'", "mysql", {"limit": 20, "source": "s1"})
    assert base != key("SELECT 'a  b'", "mysql", {"limit": 10, "source": "s2"})
    assert key("SELECT /*+ MAX_EXECUTION_TIME(100) */ 1", "mysql", {}) != key("SELECT 1", "mysql", {})
    assert key("SELECT 1", "mysql", {"a": 1, "b": 2}) == key("SELECT 1", "mysql", {"b": 2, "a": 1})


def test_result_codec_preserves_database_types_and_json_objects():
    result = {"rows": [[Decimal("1.20"), datetime(2026, 11, 13, 1, 2), date(2026, 11, 13), b"hello",
                         {"scalar": "fake tag", "list": [1, None]}]]}
    assert query_coordinator._unpack(json.loads(json.dumps(query_coordinator._pack(result)))) == result


def test_unknown_execution_never_automatically_restarts(shared_env):
    aid, path = shared_env
    owner = query_store.acquire(aid, "same", time.time() + 1000, 300)
    with sqlite3.connect(path / "meta.db") as conn:
        conn.execute("UPDATE dw_analysis_query_runs SET lease_until=0")
    result = query_coordinator.run(aid, "same", lambda: pytest.fail("must not reissue SQL"), lambda: True)
    assert result["error"] == "query_execution_indeterminate"
    assert not query_store.publish(aid, "same", owner["owner_token"], "{}", "succeeded", 300)


def test_shared_read_rechecks_authorization_before_delivery(shared_env):
    aid, _ = shared_env
    allowed = [True]

    def read():
        allowed[0] = False
        return {"ok": True, "rows": [[1]]}

    with pytest.raises(PermissionError):
        query_coordinator.run(aid, "authorization", read, lambda: allowed[0])


def test_expired_success_is_reexecuted_but_corrupted_result_is_rejected(shared_env):
    aid, path = shared_env
    count = []

    def read():
        count.append(1)
        return {"ok": True, "rows": [[len(count)]]}

    query_coordinator.run(aid, "expiry", read, lambda: True)
    with sqlite3.connect(path / "meta.db") as conn:
        conn.execute("UPDATE dw_analysis_query_runs SET expires_at=0")
    result = query_coordinator.run(aid, "expiry", read, lambda: True)
    assert result["rows"] == [[2]]
    with sqlite3.connect(path / "meta.db") as conn:
        conn.execute("UPDATE dw_analysis_query_runs SET result_json='{}'")
    with pytest.raises(ValueError, match="hash mismatch"):
        query_coordinator.run(aid, "expiry", read, lambda: True)
    assert len(count) == 2


def test_parallel_task_queries_charge_one_sql_and_one_round_per_consumer(shared_env, monkeypatch):
    aid, _ = shared_env
    from dataswarm.knowledge.engine.analysis import checks, source
    from dataswarm.knowledge.engine.access.sql_accounting import consume_sql

    monkeypatch.setattr(source, "source_type_of", lambda *_: "duckdb")
    monkeypatch.setattr(checks, "check_request", lambda *_: {"checks": []})
    calls = []
    barrier = threading.Barrier(3)

    def read(*_a, **_k):
        consume_sql()
        calls.append(1)
        time.sleep(0.3)
        return {"ok": True, "columns": ["total"], "rows": [[30]], "row_count": 1, "truncated": False}

    monkeypatch.setattr(execute.sql_service, "run_sql", read)
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task(f"task{i}") for i in range(3)]})
    items = fetch.dispatch({"analysis_id": aid})["tasks"]

    def submit(item):
        request = {"analysis_id": aid, "task_id": item["task"]["task_id"], "lease": item["lease"]}
        fetch.prepare({**request, "attempt_id": "prepare-" + request["task_id"]})
        barrier.wait(timeout=10)
        return fetch.step({**request, "attempt_id": "query-" + request["task_id"], "proposal": {
            "action": "propose_query", "sql": "SELECT SUM(amount) total FROM orders"}})

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(submit, items))
    assert all(result["status"] == "query_succeeded" for result in results)
    state = task_store.get(aid)
    assert len(calls) == state["usage"]["sql"] == 1
    assert all(task["rounds"] == 1 and len(task["results"]) == 1 for task in state["tasks"].values())
    assert state["usage"]["model_calls"] == 0
    assert len({r["result"]["evidence_id"] for r in results}) == 3


def test_shared_sql_can_finish_after_first_consumer_cancels(shared_env):
    aid, _ = shared_env
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("one"), _task("two")]})
    items = fetch.dispatch({"analysis_id": aid})["tasks"]
    by_id = {item["task"]["task_id"]: item for item in items}
    started, release = threading.Event(), threading.Event()

    def first_read():
        started.set()
        assert release.wait(timeout=10)
        budget.consume_sql()
        return {"ok": True, "rows": [[1]]}

    def first():
        budget.reserve(aid, "first", task_id="one", lease=by_id["one"]["lease"])
        with budget.action_scope(aid, "first"):
            return query_coordinator.run(aid, "cancel", first_read, lambda: True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(first)
        assert started.wait(timeout=10)
        two = pool.submit(query_coordinator.run, aid, "cancel", lambda: pytest.fail("duplicate SQL"), lambda: True)
        with task_store.mutate(aid) as state:
            state["tasks"]["one"]["status"] = "cancelled"
        release.set()
        assert one.result(timeout=10)["rows"] == two.result(timeout=10)["rows"] == [[1]]
    assert task_store.get(aid)["usage"]["sql"] == 1


def test_transport_timeout_is_not_reissued_by_other_consumers(shared_env, monkeypatch):
    aid, _ = shared_env
    count = []
    monkeypatch.setattr(execute.sql_service, "run_sql", lambda *_a, **_k: count.append(1) or {
        "ok": False, "error": "ReadTimeout: timed out"})
    request = {"analysis_id": aid, "source_id": "src", "sql": "SELECT 1"}
    one = execute.execute_request(request)
    two = execute.execute_request(request)
    assert one["error"] == two["error"] == "query_execution_indeterminate"
    assert len(count) == 1


def _process_claim(meta_path, analysis_id, barrier, queue):
    """Spawned interpreter uses real SQLite transactions, no inherited in-memory lock."""
    from unittest.mock import patch

    context = SimpleNamespace(workspace_id="ws", metadata_db_ref=f"sqlite://{meta_path}")
    with patch.object(workspace_context, "current_workspace", return_value=context):
        barrier.wait(timeout=60)
        def read():
            with sqlite3.connect(meta_path) as conn:
                conn.execute("INSERT INTO physical_reads (value) VALUES (1)")
            time.sleep(0.2)
            return {"ok": True, "columns": ["n"], "rows": [[1]], "row_count": 1}

        result = query_coordinator.run(analysis_id, "cross-process", read, lambda: True)
        queue.put((result["query_reused"], result["rows"]))


def test_query_owner_is_unique_across_spawned_processes(shared_env):
    aid, path = shared_env
    with sqlite3.connect(path / "meta.db") as conn:
        conn.execute("CREATE TABLE physical_reads (value INTEGER)")
    ctx = multiprocessing.get_context("spawn")
    barrier, queue = ctx.Barrier(3), ctx.Queue()
    processes = [ctx.Process(target=_process_claim, args=(str(path / "meta.db"), aid, barrier, queue))
                 for _ in range(3)]
    for process in processes:
        process.start()
    try:
        results = [queue.get(timeout=90) for _ in processes]
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
        assert sum(not reused for reused, _ in results) == 1
        assert all(rows == [[1]] for _, rows in results)
        with sqlite3.connect(path / "meta.db") as conn:
            assert conn.execute("SELECT COUNT(*) FROM physical_reads").fetchone()[0] == 1
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
        queue.close()


def _common_plan(aid):
    # Exercise one producer plus three parallel consumers independently of
    # the product's default task-count ceiling.
    with task_store.mutate(aid) as state:
        state["limits"]["max_tasks"] = 4
    fetch.submit_plan({"analysis_id": aid, "data_products": [{
        "product_id": "base", "producer_task_id": "producer", "source_id": "src",
        "requirements": "Complete total", "required_columns": ["total"]}], "tasks": [
            _task("producer"), *[_task(f"consumer{i}", required_inputs=[{"product_id": "base"}]) for i in range(3)]]})
    item = fetch.dispatch({"analysis_id": aid})["tasks"]
    assert len(item) == 1 and item[0]["task"]["task_id"] == "producer"
    return {"analysis_id": aid, "task_id": "producer", "lease": item[0]["lease"]}


def test_common_fetch_finishes_first_then_injects_exact_output_into_parallel_consumers(shared_env, monkeypatch):
    aid, _ = shared_env
    body = _common_plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare-producer"})
    spec = contracts.TaskSpec.model_validate(task_store.get(aid)["tasks"]["producer"]["spec"])
    first = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT 30 total", {
        "columns": ["total"], "rows": [[30]], "row_count": 1}, "usable")["result"]
    fetch._complete({**body, "attempt_id": "last"}, spec, "SELECT 9 diagnostic", {
        "columns": ["diagnostic"], "rows": [[9]], "row_count": 1}, "usable")
    assert fetch.dispatch({"analysis_id": aid})["tasks"] == []
    response = fetch.step({**body, "attempt_id": "done", "proposal": {
        "action": "complete_task", "reason": "Common output complete", "evidence_refs": [first["evidence_id"]],
        "output_bindings": [{"product_id": "base", "evidence_id": first["evidence_id"]}]}})
    assert response["status"] == "completed"
    consumers = fetch.dispatch({"analysis_id": aid})["tasks"]
    assert len(consumers) == 3
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda *_: pytest.fail("consumers must use bound inputs"))

    def consume(item):
        request = {"analysis_id": aid, "task_id": item["task"]["task_id"], "lease": item["lease"]}
        prepared = fetch.prepare({**request, "attempt_id": "prepare-" + request["task_id"]})
        binding = prepared["input_bindings"][0]
        assert binding["source_evidence_id"] == first["evidence_id"]
        task = task_store.get(aid)["tasks"][request["task_id"]]
        assert task["results"][0]["columns"] == ["total"]
        assert data_products.bind_inputs(request) == prepared["input_bindings"]
        assert len(task_store.get(aid)["tasks"][request["task_id"]]["results"]) == 1
        return fetch.step({**request, "attempt_id": "done-" + request["task_id"], "proposal": {
            "action": "complete_task", "reason": "Input answers question", "evidence_refs": [binding["evidence_id"]]}})

    with ThreadPoolExecutor(max_workers=3) as pool:
        completed = list(pool.map(consume, consumers))
    assert all(value["status"] == "completed" for value in completed)
    with task_store.mutate(aid) as state:
        state["tasks"]["producer"]["results"][0]["quality"] = "stale"
    from dataswarm.knowledge.engine.analysis import evidence

    assert not any(eid.startswith("consumer") for eid in evidence.available(task_store.get(aid)))


@pytest.mark.parametrize("problem", ["missing", "truncated", "partial"])
def test_common_output_cannot_release_consumers_when_incomplete(shared_env, problem):
    aid, _ = shared_env
    body = _common_plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = contracts.TaskSpec.model_validate(task_store.get(aid)["tasks"]["producer"]["spec"])
    record = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT 1 total", {
        "columns": ["total"], "rows": [[1]], "row_count": 1, "truncated": problem == "truncated"}, "usable")["result"]
    proposal = {"action": "complete_task", "reason": "Check", "evidence_refs": [record["evidence_id"]]}
    if problem != "missing":
        proposal["output_bindings"] = [{"product_id": "base", "evidence_id": record["evidence_id"]}]
    if problem == "partial":
        proposal.update(completion_status="partial", remaining_questions=["missing data"])
    response = fetch.step({**body, "attempt_id": "done", "proposal": proposal})
    assert response["status"] != "completed"
    assert fetch.dispatch({"analysis_id": aid})["tasks"] == []


def test_product_dependency_cycle_is_rejected_without_partial_plan(shared_env):
    aid, _ = shared_env
    with pytest.raises(ValueError, match="depend on itself|cycle"):
        fetch.submit_plan({"analysis_id": aid, "data_products": [{"product_id": "base",
            "producer_task_id": "p", "source_id": "src", "requirements": "total"}],
            "tasks": [_task("p", required_inputs=[{"product_id": "base"}])]})
    assert not task_store.get(aid)["tasks"] and not task_store.get(aid)["data_products"]


def test_distinct_workers_overlap_but_same_task_cannot_reenter(shared_env, monkeypatch):
    aid, _ = shared_env
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("one"), _task("two")]})
    items = fetch.dispatch({"analysis_id": aid})["tasks"]
    barrier = threading.Barrier(2)

    def run(item):
        jobs = []
        request = {"analysis_id": aid, "task_id": item["task"]["task_id"], "lease": item["lease"]}
        worker_grants.resume(request, jobs)
        assert len(jobs) == 1
        barrier.wait(timeout=10)
        with pytest.raises(budget.BudgetExceeded, match="worker_already_assigned"):
            worker_grants.resume(request, [])
        return jobs[0]["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = set(pool.map(run, items))
    assert len(results) == 2


@pytest.mark.asyncio
async def test_session_rail_runs_ready_workers_concurrently(shared_env, monkeypatch, native_workers):
    aid, _ = shared_env
    from dataswarm.knowledge.client import analysis_rail as module

    assert task_store.get(aid)["limits"]["max_concurrent"] == 3
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("one"), _task("two"), _task("three")]})
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    barrier = threading.Barrier(3)

    def complete(request):
        barrier.wait(timeout=10)
        with task_store.mutate(aid) as state:
            state["tasks"][request["task_id"]]["status"] = "succeeded"
        return {"status": "completed"}

    native_workers(rail, complete)
    result = await rail.invoke("dispatch", {})
    returned = {r["task_id"] for r in result["fetch_results"]}
    while result["pending_task_ids"]:
        result = await rail.invoke("fetch-run", {"task_id": result["pending_task_ids"][0]})
        returned.update(r["task_id"] for r in result["fetch_results"])
    assert returned == {"one", "two", "three"}


@pytest.mark.asyncio
async def test_fast_worker_returns_before_slow_worker_and_is_not_restarted(shared_env, monkeypatch, native_workers):
    aid, _ = shared_env
    from dataswarm.knowledge.client import analysis_rail as module

    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("fast"), _task("slow")]})
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    slow_started, release = threading.Event(), threading.Event()
    calls = []

    def complete(request):
        tid = request["task_id"]
        calls.append(tid)
        if tid == "slow":
            slow_started.set()
            assert release.wait(timeout=10)
        else:
            assert slow_started.wait(timeout=10)
        with task_store.mutate(aid) as state:
            state["tasks"][tid]["status"] = "succeeded"
        return {"status": "completed"}

    native_workers(rail, complete)
    try:
        result = await rail.invoke("dispatch", {})
        assert [r["task_id"] for r in result["fetch_results"]] == ["fast"]
        assert result["pending_task_ids"] == ["slow"]
        assert not release.is_set()
    finally:
        release.set()
    collected = await rail.invoke("fetch-run", {"task_id": "slow"})
    assert [r["task_id"] for r in collected["fetch_results"]] == ["slow"]
    assert collected["pending_task_ids"] == [] and sorted(calls) == ["fast", "slow"]


@pytest.mark.asyncio
async def test_finish_closes_pending_exploration_and_preserves_returned_results(shared_env, monkeypatch, native_workers):
    aid, _ = shared_env
    from dataswarm.knowledge.client import analysis_rail as module

    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("fast"), _task("slow")]})
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    slow_started = threading.Event()
    observed = []

    def complete(request):
        tid = request["task_id"]
        if tid == "slow":
            slow_started.set()
            deadline = time.time() + 10
            while time.time() < deadline and task_store.get(aid).get("phase") != "closing":
                time.sleep(.01)
            observed.append(task_store.get(aid)["phase"])
        else:
            assert slow_started.wait(timeout=10)
        with task_store.mutate(aid) as state:
            state["tasks"][tid].update(status="succeeded", result={"quality": "usable", "evidence_id": tid})
        return {"status": "completed"}

    native_workers(rail, complete)
    result = await rail.invoke("dispatch", {})
    assert result["pending_task_ids"] == ["slow"]
    finished = await rail.invoke("finish", {"summary": "已有结果充分"})
    assert observed == ["closing"]
    assert finished["status"] == "completed"
    assert len(finished["evidence"]) == 2


@pytest.mark.asyncio
async def test_closing_collects_all_worker_answers_before_parent_continues(shared_env, monkeypatch, native_workers):
    """A first completion after closing cannot expose other workers only as CSVs."""
    aid, _ = shared_env
    from dataswarm.knowledge.client import analysis_rail as module
    from dataswarm.knowledge.engine.analysis import lifecycle

    fetch.submit_plan({"analysis_id": aid, "tasks": [_task("fast"), _task("slow")]})
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    fast_returned = threading.Event()
    calls = []

    def complete(request):
        tid = request["task_id"]
        calls.append(tid)
        if tid == "fast":
            with task_store.mutate(aid) as state:
                lifecycle.transition(state, "query_attempts_exhausted")
            fast_returned.set()
        else:
            assert fast_returned.wait(timeout=10)
            time.sleep(.1)
        with task_store.mutate(aid) as state:
            state["tasks"][tid].update(status="succeeded", completion={"status": "completed",
                "summary": tid + "业务结论", "evidence_refs": [], "remaining_questions": []})
        return {"status": "completed", "completion": {"summary": tid + "业务结论"}}

    native_workers(rail, complete)
    result = await rail.invoke("dispatch", {})
    assert result["pending_task_ids"] == []
    assert sorted(entry["task_id"] for entry in result["fetch_results"]) == ["fast", "slow"]
    assert {entry["completion"]["summary"] for entry in result["fetch_results"]} == {"fast业务结论", "slow业务结论"}
    assert sorted(calls) == ["fast", "slow"]


@pytest.mark.asyncio
async def test_parent_read_after_closing_collects_unreceived_answers_first(shared_env, monkeypatch):
    aid, _ = shared_env
    from dataswarm.knowledge.client import analysis_rail as module
    from dataswarm.knowledge.engine.analysis import lifecycle

    with task_store.mutate(aid) as state:
        lifecycle.transition(state, "query_attempts_exhausted")
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    from dataswarm.knowledge.client import subagent_batch
    monkeypatch.setattr(subagent_batch, "current_ops", lambda sid: (object(), None))
    called = []

    async def collect(*args, drain=False):
        called.append(drain)
        return {"fetch_results": [{"task_id": "slow", "completion": {"summary": "已返回业务结论"}}],
                "pending_task_ids": []}

    rail._subagents = SimpleNamespace(pending={"slow": True}, collect=collect)
    monkeypatch.setattr(module.runtime_api, "handle", lambda *_a, **_k: pytest.fail("collect before reading"))
    result = await rail.invoke("read-results", {"read_requests": [{"evidence_id": "intermediate"}]})
    assert called == [True] and result["deferred_action"] == "read-results"
    assert result["fetch_results"][0]["completion"]["summary"] == "已返回业务结论"
