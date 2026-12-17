# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Independent physical SQL quotas with one global model-token ledger."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from dataswarm.knowledge.engine.analysis import budget_service as budget, effort, fetch_service as fetch, lifecycle, task_store
from tests.unit_tests.dataagent import scripted_worker as worker
from dataswarm.knowledge.engine.analysis.contracts import FetchAction
from tests.unit_tests.dataagent.test_analysis_task_execution import (  # noqa: F401
    runtime, _start, _plan, _query_runtime, _worker_wire_provider,
)


def _two_tasks(limit=2):
    aid = _start({"max_sql": limit})
    first = _plan(aid)
    fetch.prepare({**first, "attempt_id": "prepare"})
    with task_store.mutate(aid) as state:
        sibling = deepcopy(state["tasks"]["t1"])
        sibling.update(results=[], result={}, rounds=0, repairs=0)
        sibling["spec"]["task_id"] = "t2"
        state["tasks"]["t2"] = sibling
    return aid, first, {**first, "task_id": "t2"}


@pytest.mark.parametrize("name,sql,tokens,rounds", [("quick", 8, 1200000, 16), ("standard", 20, 3000000, 32),
                                                   ("deep", 32, 6000000, 48)])
def test_profiles_set_task_sql_and_global_tokens(name, sql, tokens, rounds):
    profile = effort.resolve(name)
    assert profile.max_sql == sql and profile.max_model_tokens == tokens
    assert profile.max_query_attempts is None
    assert profile.max_task_rounds == rounds


def test_existing_v4_analysis_keeps_task_limits_when_new_analysis_uses_v5(runtime):  # noqa: F811
    old_id = _start({"max_tasks": 8, "max_sql": 20, "max_task_rounds": 24,
                     "max_model_calls": 90, "max_model_tokens": 6000000, "wall_seconds": 1200})
    with task_store.mutate(old_id) as state:
        state["policy_version"] = "effort-v4"
        old_limits = dict(state["limits"])
    fetch.context({"analysis_id": old_id, "attempt_id": "resume-v4"})
    old = task_store.get(old_id)
    assert old["limits"] == old_limits and old["policy_version"] == "effort-v4"
    new = task_store.get(_start())
    assert new["policy_version"] == "effort-v5"
    assert new["limits"]["max_sql"] == 20 and new["limits"]["max_task_rounds"] == 32
    assert new["limits"]["max_model_calls"] == 64 and new["limits"]["wall_seconds"] == 1200
    assert new["limits"]["max_model_tokens"] == 3000000


def test_profile_depth_increases_without_sacrificing_non_sql_action_room():
    profiles = [effort.resolve(name) for name in ("quick", "standard", "deep")]
    for field in ("max_tasks", "max_sql", "max_task_rounds", "max_model_calls", "max_model_tokens", "wall_seconds"):
        values = [getattr(profile, field) for profile in profiles]
        assert values[0] < values[1] < values[2], field
    for profile in profiles:
        assert profile.max_task_rounds >= profile.max_sql + 8
        assert profile.max_model_calls >= profile.max_task_rounds + 16


def test_parallel_sql_is_atomic_per_task_and_does_not_close_siblings(runtime):  # noqa: F811
    aid, first, second = _two_tasks()

    def execute(index):
        body = first if index < 4 else second
        attempt = f"sql-{index}"
        budget.reserve(aid, attempt, task_id=body["task_id"], lease=body["lease"], model_tokens=1)
        try:
            with budget.action_scope(aid, attempt), budget.shared_query_scope(aid, f"query-{index}"):
                budget.consume_sql()
            return body["task_id"]
        except budget.BudgetExceeded as exc:
            assert str(exc) == "task_sql_exhausted"
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        executed = list(pool.map(execute, range(8)))
    state = lifecycle.refresh(aid)
    assert executed.count("t1") == executed.count("t2") == 2
    assert state["usage"]["sql"] == 4 and state["phase"] == "exploring"
    assert budget.task_sql_used(state, "t1") == budget.task_sql_used(state, "t2") == 2
    resources = effort.resources(state)
    assert resources["remaining_sql"] is None and resources["sql_budget_scope"] == "task"
    assert effort.resources(state, task_id="t1")["remaining_sql"] == 0


def test_one_task_reaches_quota_can_complete_while_sibling_queries(runtime, monkeypatch):  # noqa: F811
    aid, first, second = _two_tasks(limit=1)
    _query_runtime(monkeypatch)
    fake = fetch._execute_with_retry

    def charged(request):
        budget.consume_sql()
        return fake(request)

    monkeypatch.setattr(fetch, "_execute_with_retry", charged)
    result = fetch.step({**first, "attempt_id": "first-sql", "proposal": {
        "action": "propose_query", "sql": "SELECT 1"}})
    assert result["status"] == "query_succeeded"
    denied = fetch.step({**first, "attempt_id": "extra-sql", "proposal": {
        "action": "propose_query", "sql": "SELECT 2"}})
    assert denied["reason"] == "task_sql_exhausted" and denied["status"] == "delivery_checkpoint"
    sibling = fetch.step({**second, "attempt_id": "sibling-sql", "proposal": {
        "action": "propose_query", "sql": "SELECT 2"}})
    assert sibling["status"] == "query_succeeded"
    done = fetch.step({**first, "attempt_id": "done", "proposal": {
        "action": "complete_task", "reason": "已有证据足够", "evidence_refs": [result["result"]["evidence_id"]]}})
    assert done["completion"]["status"] == "completed"
    assert lifecycle.refresh(aid)["phase"] == "exploring"
    assert budget.task_sql_used(task_store.get(aid), "t1") == 1


def test_worker_sql_limit_switches_to_settlement_without_more_sql(runtime, monkeypatch):  # noqa: F811
    aid = _start({"max_sql": 1})
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fake = fetch._execute_with_retry

    def charged(request):
        budget.consume_sql()
        return fake(request)

    monkeypatch.setattr(fetch, "_execute_with_retry", charged)
    wires = _worker_wire_provider(monkeypatch, [
        FetchAction(action="propose_query", sql="SELECT 1"),
        FetchAction(action="propose_query", sql="SELECT 2"),  # stale choice is rejected locally
        lambda: FetchAction(action="complete_task", reason="已有结果可回答", evidence_refs=[
            task_store.get(aid)["tasks"]["t1"]["results"][0]["evidence_id"]]),
    ])
    assert worker.run(body)["status"] == "completed"
    state = task_store.get(aid)
    assert state["usage"]["sql"] == 1 and state["phase"] == "exploring"
    assert len(wires) == 3
    assert wires[1]["messages"][:len(wires[0]["messages"])] == wires[0]["messages"]
    assert '"settlement_only": true' in str(wires[1]["messages"])


def test_global_model_tokens_still_include_both_workers_and_parent(runtime):  # noqa: F811
    aid, first, second = _two_tasks()
    for index, body in enumerate([first, second, None]):
        ticket = f"model-{index}"
        args = {"task_id": body["task_id"], "lease": body["lease"]} if body else {}
        budget.reserve(aid, ticket, model_tokens=1000, **args)
        budget.settle(aid, ticket, {"status": "model_completed"}, actual_tokens=300 + index)
    state = task_store.get(aid)
    assert state["usage"]["model_tokens"] == 903 and state["usage"]["model_calls"] == 3
    with task_store.mutate(aid) as state:
        state["usage"]["model_tokens"] = state["limits"]["max_model_tokens"]
    assert lifecycle.refresh(aid)["closing_reason"] == "model_tokens_reserved"


def test_sql_cache_reuse_only_charges_executing_owner(runtime, monkeypatch):  # noqa: F811
    aid, first, second = _two_tasks(limit=1)
    from dataswarm.knowledge.engine.analysis import query_coordinator

    calls = []

    def physical():
        budget.consume_sql()
        calls.append(True)
        return {"ok": True, "rows": [[1]], "columns": ["n"]}

    for i, body in enumerate([first, second]):
        key = f"attempt-{i}"
        budget.reserve(aid, key, task_id=body["task_id"], lease=body["lease"])
        with budget.action_scope(aid, key):
            result = query_coordinator.run(aid, "identical-query", physical, lambda: True)
        budget.settle(aid, key, result)
    state = task_store.get(aid)
    assert calls == [True] and budget.task_sql_used(state, "t1") == 1
    assert budget.task_sql_used(state, "t2") == 0 and state["usage"]["sql"] == 1


def test_legacy_state_retains_global_sql_budget(runtime):  # noqa: F811
    aid, first, second = _two_tasks(limit=1)
    with task_store.mutate(aid) as state:
        state.pop("sql_budget_scope")
        state["policy_version"] = "effort-v2"
    budget.reserve(aid, "old-sql", task_id=first["task_id"], lease=first["lease"])
    with budget.action_scope(aid, "old-sql"):
        budget.consume_sql()
    assert lifecycle.refresh(aid)["closing_reason"] == "sql_exhausted"


def test_query_proposals_above_old_global_limit_do_not_close_analysis(runtime):  # noqa: F811
    aid, first, _ = _two_tasks()
    with task_store.mutate(aid) as state:
        state["usage"]["query_attempts"] = 30
        state["usage"]["sql"] = 20  # Aggregate usage does not consume another task's quota.
    budget.reserve(aid, "new-proposal", task_id="t1", lease=first["lease"])
    budget.reserve_query(aid, "new-proposal", "t1", first["lease"])
    budget.reserve_query(aid, "new-proposal", "t1", first["lease"])
    state = lifecycle.refresh(aid)
    assert state["phase"] == "exploring" and state["usage"]["query_attempts"] == 31
    assert budget.task_sql_used(state, "t1") == 0


def test_replacement_inherits_physical_sql_already_spent(runtime):  # noqa: F811
    aid, first, _ = _two_tasks(limit=3)
    # Keep one original task so a replacement fits the task-count policy.
    with task_store.mutate(aid) as state:
        state["tasks"].pop("t2")
    budget.reserve(aid, "before-failure", task_id="t1", lease=first["lease"])
    with budget.action_scope(aid, "before-failure"):
        budget.consume_sql()
        budget.consume_sql()  # A failed execution/retry is still a physical call.
    budget.settle(aid, "before-failure", {"status": "failed"})
    with task_store.mutate(aid) as state:
        original = state["tasks"]["t1"]
        original.update(status="failed", last_error={"reason": "cannot_execute"})
        spec = deepcopy(original["spec"])
    spec.update(task_id="replacement", supersedes="t1")
    assert fetch.submit_plan({"analysis_id": aid, "tasks": [spec]})["ok"]
    assert budget.task_sql_used(task_store.get(aid), "replacement") == 2


def test_exhausted_owner_does_not_cache_local_quota_failure_for_sibling(runtime):  # noqa: F811
    aid, first, second = _two_tasks(limit=1)
    from dataswarm.knowledge.engine.analysis import query_coordinator

    budget.reserve(aid, "spend", task_id="t1", lease=first["lease"])
    with budget.action_scope(aid, "spend"):
        budget.consume_sql()
    budget.settle(aid, "spend", {"ok": True})
    calls = []

    def physical():
        budget.consume_sql()
        calls.append(True)
        return {"ok": True, "rows": [[1]]}

    for index, body in enumerate([first, second]):
        attempt = f"local-quota-{index}"
        budget.reserve(aid, attempt, task_id=body["task_id"], lease=body["lease"], delivery=True)
        with budget.action_scope(aid, attempt):
            if index == 0:
                with pytest.raises(budget.BudgetExceeded, match="task_sql_exhausted"):
                    query_coordinator.run(aid, "new-shared-query", physical, lambda: True)
            else:
                assert query_coordinator.run(aid, "new-shared-query", physical, lambda: True)["ok"]
        budget.settle(aid, attempt, {"ok": True})
    assert calls == [True]
    assert budget.task_sql_used(task_store.get(aid), "t2") == 1
