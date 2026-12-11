# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real metadata transactions and cross-table LLM SQL, independently authored."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from pydantic import ValidationError

from dataswarm.knowledge.engine.analysis import budget_service as budget
from dataswarm.knowledge.engine.analysis import compile_provider, execute, fetch_service as fetch, task_store
from dataswarm.knowledge.engine.analysis.contracts import FetchAction
from dataswarm.knowledge.engine.common import workspace_context



class _WorkerProviderStub:
    """Adapt existing scripted test replies to the worker's messages interface."""

    def generate_typed_messages(self, messages, schema, *, on_messages, **kwargs):
        from copy import deepcopy
        history = deepcopy(messages)
        # Scripted legacy assertions inspect readable first-task materials.
        prompt = "\n".join(item["content"] for item in history) + "\n?????\n[]"
        value = self.generate_typed(prompt, schema, **kwargs)
        history.append({"role": "assistant", "content": value.model_dump_json()})
        on_messages(history)
        return value


def _worker_wire_provider(monkeypatch, actions, protocol="openai", *, completion_tokens=20):
    """Capture real SDK parameters while using the real provider and worker loop."""
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis import worker
    from dataswarm.knowledge.engine.knowledge.extraction_llm import ExtractionLLMProvider

    wires = []
    replies = iter(actions)

    def create(**kwargs):
        wires.append(deepcopy(kwargs))
        value = next(replies)
        raw = (value() if callable(value) else value).model_dump_json()
        if protocol == "openai":
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=raw), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=completion_tokens),
            )
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=raw)],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=100, output_tokens=completion_tokens),
        )

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)), messages=SimpleNamespace(create=create)
    )
    monkeypatch.setattr(
        worker,
        "build_default_provider",
        lambda: ExtractionLLMProvider(
            model="test", api_key="test", api_base="http://unused", protocol=protocol, client=client
        ),
    )
    return wires


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_worker_append_history_keeps_sql_preview_and_frontend_evidence(runtime, monkeypatch, protocol):
    import json
    from dataswarm.knowledge.engine.analysis import worker, trace_view

    aid = _start()
    body = _plan(aid, required_outputs=[{"output_id": "amount", "description": "地区金额"}])
    _query_runtime(monkeypatch)
    sql = "SELECT region,SUM(amount) total FROM orders GROUP BY region"

    def refs():
        return [r["evidence_id"] for r in task_store.get(aid)["tasks"]["t1"]["results"]]

    wires = _worker_wire_provider(monkeypatch, [
        FetchAction(action="propose_query", sql=sql),
        lambda: FetchAction(action="inspect_result", evidence_refs=refs()),
        lambda: FetchAction(action="complete_task", reason="地区金额已经核验", evidence_refs=refs(),
            deliverable_bindings=[{"output_id": "amount", "evidence_id": refs()[0], "fields": {}}]),
    ], protocol)
    assert worker.run(body)["status"] == "completed"
    for previous, current in zip(wires, wires[1:]):
        assert current["messages"][:len(previous["messages"])] == previous["messages"]
        assert current.get("system") == previous.get("system")
    history = task_store.get(aid)["tasks"]["t1"]["worker_dialogue"]["messages"]
    first = json.loads(history[1]["content"].split("任务与材料：\n", 1)[1])
    assert "required_outputs" not in first["task"] and first["required_outputs"]
    assert "required" not in first["completion_contract"]
    assert first["business_basis"]["user_ref"] == "request"
    assert "user" not in first["business_basis"]
    assert "acceptance" not in first["business_basis"]["coordinator"]
    assert sum(m["content"].startswith("任务与材料：\n") for m in history) == 1
    feedback = json.loads(history[3]["content"])["action_feedback"]
    assert feedback["result"]["preview_rows"] and "sql" not in feedback["result"]
    assert sum('"analysis_resources"' in m["content"] for m in history) == 1
    # The full SQL and previews still reach the browser's existing evidence projection.
    view = trace_view.detail(task_store.get(aid))["tasks"]["t1"]
    assert view["results"][0]["sql"] == sql and view["results"][0]["preview_rows"]
    assert view["spec"]["required_outputs"][0]["output_id"] == "amount"
    assert "worker_dialogue" not in view


def test_worker_recovers_committed_query_after_feedback_write_interruption(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker
    from dataswarm.knowledge.engine.analysis.worker_dialogue import WorkerDialogue

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    wires = _worker_wire_provider(monkeypatch, [FetchAction(action="propose_query", sql="SELECT 1"),
        lambda: FetchAction(action="complete_task", reason="已取得结果", evidence_refs=[
            task_store.get(aid)["tasks"]["t1"]["results"][0]["evidence_id"]])])
    original = WorkerDialogue.feedback
    fail = [True]

    def feedback(self, response):
        if fail.pop() if fail else False:
            raise RuntimeError("simulated process interruption after committed query")
        return original(self, response)

    monkeypatch.setattr(WorkerDialogue, "feedback", feedback)
    with pytest.raises(RuntimeError, match="simulated process"):
        worker.run(body)
    before = task_store.get(aid)
    pending = before["tasks"]["t1"]["worker_dialogue"]["pending"]
    assert before["attempts"][pending["attempt_id"]]["response"]["status"] == "query_succeeded"
    assert worker.run(body)["status"] == "completed"
    after = task_store.get(aid)
    assert after["usage"]["query_attempts"] == before["usage"]["query_attempts"] == 1
    assert len(after["tasks"]["t1"]["results"]) == 1
    assert not after["tasks"]["t1"]["worker_dialogue"].get("pending")
    assert wires[1]["messages"][:len(wires[0]["messages"])] == wires[0]["messages"]


def test_worker_dialogue_deltas_budget_catalog_and_stale_owner(runtime):
    from copy import deepcopy
    import json
    from dataswarm.knowledge.engine.analysis.worker_dialogue import WorkerDialogue

    aid = _start()
    body = _plan(aid)
    dialogue = WorkerDialogue(body)
    materials = {"request": {"question_raw": "question"}, "task": {"required_outputs": []},
        "query_results": [], "computation_docs": [], "result_catalog": [{"evidence_id": "old", "quality": "usable"}],
        "analysis_resources": {"phase": "exploring", "remaining_model_calls": 40}, "remaining_seconds_for_fetch": 300}
    dialogue.sync("JSON system", materials)
    first = dialogue.messages
    materials["remaining_seconds_for_fetch"] = 200
    materials["analysis_resources"]["remaining_model_calls"] = 39
    dialogue.sync("JSON system", materials)
    assert dialogue.messages == first
    materials["result_catalog"].append({"evidence_id": "new", "quality": "usable"})
    dialogue.sync("JSON system", materials)
    change = json.loads(dialogue.messages[-1]["content"])["material_changes"]
    assert change == {"result_catalog": [{"evidence_id": "new", "quality": "usable"}]}
    materials["result_catalog"] = materials["result_catalog"][1:]
    materials["analysis_resources"].update(phase="closing", remaining_model_calls=38)
    dialogue.sync("JSON system", materials)
    change = json.loads(dialogue.messages[-1]["content"])["material_changes"]
    assert change["result_catalog_removed"] == ["old"]
    assert change["analysis_resources"]["remaining_model_calls"] == 38
    assert dialogue.messages[:len(first)] == first
    bad = deepcopy(dialogue.messages)
    bad[1]["content"] = "rewritten"
    with pytest.raises(ValueError, match="cannot be rewritten"):
        dialogue.save_messages(bad)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["worker_execution"] = {"id": "new-owner", "expires_at": 9999999999}
    with pytest.raises(budget.BudgetExceeded, match="worker_execution_expired"):
        dialogue.sync("JSON system", materials)


def test_worker_initial_projection_deduplicates_dependency_results_without_mutating_source():
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis.worker_dialogue import model_materials

    record = {"evidence_id": "e1", "sql": "SELECT 1", "preview_rows": [[1]], "row_count": 1}
    source = {"request": {"question_raw": "用户问题", "conditions": {"period": "May"}},
        "task": {"constraints": ["主管建议"], "required_outputs": [{"output_id": "o1"}]},
        "required_outputs": [{"output_id": "o1"}], "business_basis": {
            "user": {"question_raw": "用户问题", "conditions": {"period": "May"}},
            "coordinator": {"constraints": ["主管建议"], "goal_basis": {"g1": {"origin": "user"}}}},
        "query_results": [record], "result": record, "results": [record],
        "dependencies": {"upstream": {"completion": {"status": "completed"}, "results": [record]}}}
    original = deepcopy(source)
    projected = model_materials(source)
    assert source == original
    assert projected["query_results"] == [record]
    assert "result" not in projected and "results" not in projected
    assert projected["dependencies"]["upstream"] == {
        "completion": {"status": "completed"}, "evidence_refs": ["e1"]}
    assert projected["task"]["constraints"] == ["主管建议"]
    assert projected["request"]["conditions"] == {"period": "May"}
    assert projected["business_basis"]["coordinator"]["goal_basis"]["g1"]["origin"] == "user"


def test_worker_feedback_retains_rewritten_sql_and_never_echoes_it_again(runtime):
    import json
    from dataswarm.knowledge.engine.analysis.worker_dialogue import WorkerDialogue

    aid = _start()
    dialogue = WorkerDialogue(_plan(aid))
    dialogue.sync("JSON system", {"analysis_resources": {}, "remaining_seconds_for_fetch": 100})
    dialogue.save_messages(dialogue.messages + [{"role": "assistant", "content":
        FetchAction(action="propose_query", sql="SELECT 1").model_dump_json()}])
    dialogue.feedback({"status": "query_succeeded", "result": {"evidence_id": "changed", "sql": "SELECT 1 LIMIT 20"}})
    assert json.loads(dialogue.messages[-1]["content"])["action_feedback"]["result"]["sql"] == "SELECT 1 LIMIT 20"
    dialogue.save_messages(dialogue.messages + [{"role": "assistant", "content":
        FetchAction(action="inspect_result", evidence_refs=["changed"]).model_dump_json()}])
    dialogue.feedback({"status": "result_inspected", "inputs": [{"evidence_id": "changed", "sql": "SELECT 1 LIMIT 20",
                                                                   "rows": [[1]]}]})
    item = json.loads(dialogue.messages[-1]["content"])["action_feedback"]["inputs"][0]
    assert "sql" not in item and item["rows"] == [[1]]


@pytest.mark.parametrize("attempt_status", [None, "running", "interrupted"])
def test_worker_never_replays_unknown_pending_action(runtime, monkeypatch, attempt_status):
    from dataswarm.knowledge.engine.analysis.worker_dialogue import WorkerDialogue

    aid = _start()
    body = _plan(aid)
    dialogue = WorkerDialogue(body)
    dialogue.sync("JSON", {"analysis_resources": {}, "remaining_seconds_for_fetch": 100})
    dialogue.save_messages(dialogue.messages + [{"role": "assistant", "content":
        FetchAction(action="propose_query", sql="SELECT 1").model_dump_json()}])
    pending = dialogue.pending()
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["worker_dialogue"]["pending"]["state"] = "executing"
        if attempt_status:
            state["attempts"][pending["attempt_id"]] = {"status": "running" if attempt_status == "running" else "completed",
                "response": {"reason": "worker_interrupted"} if attempt_status == "interrupted" else None}
    monkeypatch.setattr(fetch, "step", lambda *_a: pytest.fail("unknown action must not be replayed"))
    assert dialogue.execute_pending()["reason"] == "worker_action_indeterminate"
    assert dialogue.pending() == {**pending, "state": "executing"}


def _historical_start(body):
    """Seed an already interpreted analysis for downstream execution regressions."""
    from dataswarm.knowledge.engine.analysis.contracts import IntentSpec

    body = dict(body)
    intent = IntentSpec.model_validate(body.pop("intent")).model_dump()
    result = fetch.start({**body, "question_raw": intent["question_raw"]})
    with task_store.mutate(result["analysis_id"]) as state:
        state["intent"] = intent
    return result


def test_default_budget_matches_standard_effort():
    from dataswarm.knowledge.engine.analysis.contracts import BudgetLimits

    limits = BudgetLimits()
    assert limits.max_model_tokens == 3000000
    assert limits.max_model_calls == 64
    assert limits.wall_seconds == 1200
    assert limits.max_tasks == 3 and limits.max_task_rounds == 32 and limits.max_concurrent == 3
    assert limits.max_sql == 20
    assert set(limits.model_dump()) == {"max_tasks", "max_task_rounds", "max_concurrent",
                                        "max_model_calls", "max_model_tokens", "wall_seconds", "max_query_attempts", "max_sql"}


def test_completion_state_uses_explicit_gaps_without_rejecting_or_inventing_business_questions():
    action = FetchAction(action="complete_task", reason="已有本期金额", evidence_refs=["real"],
                         remaining_questions=["比较期金额缺失"])
    assert action.completion_status == "partial"
    action = FetchAction(action="complete_task", reason="仅能交付现有结果", evidence_refs=["real"],
                         completion_status="partial")
    assert action.completion_status == "partial" and action.remaining_questions == []


def test_review_core_flat_arguments_are_normalized_without_bypassing_review(monkeypatch):
    from dataswarm.knowledge.engine.analysis import runtime_api, planning_stage, lifecycle

    captured = []
    monkeypatch.setattr(lifecycle, "refresh", lambda _: {"phase": "exploring"})
    monkeypatch.setattr(planning_stage, "review", lambda body: captured.append(body) or {"ok": True})
    answer = {"summary": "金额30", "evidence_refs": ["e"]}
    assert runtime_api.handle("review-core", {"analysis_id": "a", "task_ids": ["t"], "answer": answer})["ok"]
    assert captured == [{"analysis_id": "a", "core_review": {"task_ids": ["t"], "answer": answer}}]
    with pytest.raises(ValueError, match="conflicting"):
        runtime_api.handle("review-core", {"analysis_id": "a", "task_ids": ["wrong"],
            "core_review": {"task_ids": ["t"], "answer": answer}})


def test_composite_output_key_and_binding_revision_never_requery(runtime):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid, required_outputs=[{"output_id": "trend", "description": "两国月度金额",
        "checks": [{"kind": "unique", "fields": ["期间", "国家"]},
                   {"kind": "coverage", "field": "国家", "values": ["USA", "Canada"]}]}])
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "result"}, spec, "SELECT month,country,amount",
        {"columns": ["month", "country", "amount"], "rows": [
            ["2025-01", "USA", 10], ["2025-01", "Canada", 5], ["2025-02", "USA", 20]], "row_count": 3}, "usable")["result"]
    proposal = {"action": "complete_task", "reason": "两国月度金额已取得", "evidence_refs": [record["evidence_id"]],
        "deliverable_bindings": [{"output_id": "trend", "evidence_id": record["evidence_id"],
                                  "fields": {"country": "country", "period": "month"}}]}
    rejected = fetch.step({**body, "attempt_id": "bad-binding", "proposal": proposal})
    assert rejected["status"] == "revise_completion"
    assert "国家" in str(rejected["acceptance_result"])
    blocked = fetch.step({**body, "attempt_id": "no-query", "proposal": {
        "action": "propose_query", "sql": "SELECT amount FROM orders"}})
    assert blocked["status"] == "revise_completion"
    proposal["deliverable_bindings"][0]["fields"] = {"国家": "country", "期间": "month"}
    done = fetch.step({**body, "attempt_id": "fixed-binding", "proposal": proposal})
    assert done["acceptance_result"]["status"] == "passed"
    assert done["completion"]["status"] == "completed"
    assert task_store.get(aid)["usage"]["query_attempts"] == 0


def test_parent_waits_without_empty_model_round_and_repeated_collection_is_terminal(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    _plan(aid)
    with task_store.mutate(aid) as state:
        task = state["tasks"]["t1"]
        task.update(status="succeeded", completion={"status": "completed", "summary": "金额30",
                                                   "evidence_refs": [], "remaining_questions": []})
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    calls = []

    def collect(*_args, **_kwargs):
        calls.append(True)
        return {"fetch_results": [], "pending_task_ids": ["t1"]} if len(calls) == 1 else {
            "fetch_results": [{"task_id": "t1", "status": "completed"}], "pending_task_ids": []}

    monkeypatch.setattr(rail._fetch_batch, "collect", collect)
    assert rail._collect_workers()["pending_task_ids"] == [] and len(calls) == 2
    from dataswarm.knowledge.engine.analysis.handoff import parent_feedback

    feedback = parent_feedback(task_store.get(aid))
    assert '"pending_task_ids": []' in feedback and "金额30" in feedback and "不再fetch-run" in feedback


@pytest.mark.asyncio
async def test_final_model_window_keeps_history_and_puts_completed_answer_at_tail(runtime, monkeypatch):
    from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall, ToolMessage, UserMessage
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    _plan(aid)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"].update(status="succeeded", completion={"status": "completed", "summary": "东部金额30",
            "evidence_refs": [], "remaining_questions": []})
    messages = [UserMessage(content="比较金额")]
    for call_id in ["old", "latest"]:
        messages.extend([AssistantMessage(content="", tool_calls=[ToolCall(id=call_id, type="function",
            name="analysis_task", arguments='{"action":"fetch-run","payload":{}}')]),
            ToolMessage(content='{"ok":true,"summary":"东部金额30","old_preview":"' + "x" * 1800 + '"}',
                        tool_call_id=call_id)])
    latest_content = messages[-1].content
    context = SimpleNamespace(get_messages=lambda: messages, _window_mutators=[])
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    rail._agent = SimpleNamespace()
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(budget, "model_ticket", lambda *_a, **_kw: "ticket")
    await rail.before_model_call(SimpleNamespace(inputs=SimpleNamespace(
        messages=messages, tools=[], model_context=context), extra={}))
    rail._tool_info = SimpleNamespace(name="analysis_task")
    rail._phase_tool_info = lambda _: rail._tool_info
    window = SimpleNamespace(context_messages=messages, tools=[])
    for mutate in context._window_mutators:
        window = await mutate(context, window)
    latest = next(m for m in window.context_messages if isinstance(m, ToolMessage) and m.tool_call_id == "latest")
    assert latest.content == latest_content
    assert "东部金额30" in latest.content
    assert "东部金额30" not in window.context_messages[-1].content
    import json
    from dataswarm.knowledge.engine.analysis import behavior_policy

    recovered = json.loads(window.context_messages[-1].content.split("当前分析执行状态：", 1)[1])
    assert recovered["behavior_policy"] == behavior_policy.receipt(task_store.get(aid))
    assert window.context_messages[-1].metadata["analysis_snapshot"] == aid
    assert not window.context_messages[-1].metadata.get("transient")
    assert "x" * 1800 in latest_content


@pytest.mark.parametrize("name,tasks,queries,calls,seconds", [
    ("quick", 2, 8, 32, 600), ("standard", 3, 20, 64, 1200), ("deep", 5, 32, 100, 1800)])
def test_effort_profile_is_snapshotted_at_start(runtime, name, tasks, queries, calls, seconds):
    response = _historical_start({"analysis_effort": name, "intent": {
        "question_raw": "Compare", "question_std": "Compare", "intent": "analysis", "goals": ["Compare"]}})
    state = task_store.get(response["analysis_id"])
    assert state["analysis_effort"] == name and state["policy_version"] == "effort-v5"
    assert state["limits"]["max_tasks"] == tasks
    assert state["limits"]["max_query_attempts"] is None
    assert state["limits"]["max_sql"] == queries
    assert state["limits"]["max_model_calls"] == calls
    assert state["limits"]["wall_seconds"] == seconds
    assert state["limits"]["max_concurrent"] == 3
    from dataswarm.knowledge.engine.analysis import behavior_policy, trace_view
    from dataswarm.knowledge.engine.analysis.handoff import runtime_status

    assert state["behavior_policy_version"] == response["behavior_policy_version"] == behavior_policy.VERSION
    assert response["behavior_policy"] == behavior_policy.receipt(state)
    context = fetch.context({"analysis_id": response["analysis_id"], "attempt_id": "policy-context"})
    assert context["behavior_policy"] == response["behavior_policy"]
    assert fetch.model_materials(context)["behavior_policy"] == response["behavior_policy"]
    assert context["analysis_effort"] == runtime_status(state)["analysis_effort"] == name
    assert trace_view.detail(task_store.get(state["analysis_id"]))["behavior_policy_version"] == behavior_policy.VERSION


def test_legacy_analysis_keeps_original_budget_and_has_no_new_behavior(runtime):
    from dataswarm.knowledge.engine.analysis import behavior_policy, trace_view
    from dataswarm.knowledge.engine.analysis.handoff import runtime_status

    aid = _start()
    with task_store.mutate(aid) as state:
        state.pop("behavior_policy_version")
        state["analysis_effort"] = "deep"
        original_limits = dict(state["limits"])
    context = fetch.context({"analysis_id": aid, "attempt_id": "legacy-context"})
    state = task_store.get(aid)
    assert context["behavior_policy"] == {"version": "", "rules": ""}
    assert behavior_policy.rules("") == ""
    assert runtime_status(state)["behavior_policy_version"] == ""
    assert trace_view.detail(state)["behavior_policy_version"] == ""
    assert state["limits"] == original_limits and "behavior_policy_version" not in state


def test_start_rejects_missing_policy_before_persisting_analysis(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import behavior_policy

    monkeypatch.setattr(behavior_policy, "rules", lambda _: (_ for _ in ()).throw(FileNotFoundError("policy")))
    monkeypatch.setattr(task_store, "create", lambda *_a: pytest.fail("invalid policy must not create state"))
    with pytest.raises(FileNotFoundError, match="policy"):
        _start()


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_worker_wire_prefix_is_shared_across_efforts_rounds_and_resumption(runtime, monkeypatch, protocol):
    import json
    from itertools import repeat
    from dataswarm.knowledge.engine.analysis import worker, behavior_policy

    current = {}

    def next_action():
        # First invocation returns partial work; resumption sees the same static
        # contract while its task state and resources have changed.
        if current["round"] == 0:
            value = FetchAction(
                action="request_evidence", tool="describe", missing="orders字段类型", arguments={"table": "orders"}
            )
        else:
            value = FetchAction(action="cannot_execute", reason="本任务缺少必要字段")
        current["round"] += 1
        return value

    wires = _worker_wire_provider(monkeypatch, repeat(next_action), protocol, completion_tokens=30)
    original_step = fetch.step

    def step(body):
        if body.get("proposal", {}).get("action") == "request_evidence":
            with task_store.mutate(body["analysis_id"]) as state:
                state["tasks"]["t1"]["status"] = "interrupted"
            return {"status": "interrupted", "reason": "delivery_checkpoint"}
        return original_step(body)

    monkeypatch.setattr(fetch, "step", step)
    for name in ("quick", "standard", "deep"):
        aid = _historical_start({"analysis_effort": name, "intent": {
            "question_raw": "比较金额", "question_std": "比较金额", "intent": "analysis", "goals": ["比较金额"]}
        })["analysis_id"]
        body = _plan(aid)
        current["round"] = 0
        assert worker.run(body)["status"] == "interrupted"
        assert worker.run(body)["status"] == "failed"
        assert wires[-1]["messages"][:len(wires[-2]["messages"])] == wires[-2]["messages"]
        for wire in wires[-2:]:
            first = next(m for m in wire["messages"] if m["content"].startswith("任务与材料：\n"))
            materials = json.loads(first["content"].split("任务与材料：\n", 1)[1])
            assert sum(m["content"].startswith("任务与材料：\n") for m in wire["messages"]) == 1
            assert materials["analysis_resources"]["analysis_effort"] == name
            assert materials["analysis_resources"]["behavior_policy_version"] == behavior_policy.VERSION
            assert "analysis_resources.analysis_effort" in materials["completion_contract"]["stop_when"]
            assert "所选档位" in materials["next_decision"]["deliver"]
            assert wire["model"] == "test"
            if protocol == "anthropic":
                assert wire["extra_body"]["temperature"] == 0.0
                assert "temperature" not in wire
            else:
                assert wire["temperature"] == 0.0
            assert not {"reasoning", "reasoning_effort", "thinking", "enable_thinking"} & wire.keys()
    prefixes = [wire["system"] if protocol == "anthropic" else wire["messages"][0]["content"] for wire in wires]
    assert len(wires) == 6 and len(set(prefixes)) == 1
    assert prefixes[0].endswith(behavior_policy.rules(behavior_policy.VERSION))
    # Removing the newly appended policy recovers the exact legacy prefix.
    old_aid = _start()
    with task_store.mutate(old_aid) as state:
        state.pop("behavior_policy_version")
    current["round"] = 1
    worker.run(_plan(old_aid))
    legacy_prefix = wires[-1]["system"] if protocol == "anthropic" else wires[-1]["messages"][0]["content"]
    assert prefixes[0] == legacy_prefix + "\n分析强度规则（按任务材料中的analysis_effort执行）：\n" + behavior_policy.rules(
        behavior_policy.VERSION)
    first_config = {key: value for key, value in wires[0].items() if key not in {"messages", "system"}}
    assert all({key: value for key, value in wire.items() if key not in {"messages", "system"}} == first_config
               for wire in wires)


def test_query_attempt_admission_is_atomic_and_idempotent(runtime):
    aid = _start({"max_query_attempts": 1})
    body = _plan(aid)

    def attempt(index):
        key = f"query-{index}"
        budget.reserve(aid, key, task_id="t1", lease=body["lease"], model_tokens=1, delivery=True)
        try:
            budget.reserve_query(aid, key, "t1", body["lease"])
            budget.reserve_query(aid, key, "t1", body["lease"])
            return True
        except budget.BudgetExceeded:
            return False

    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = list(pool.map(attempt, range(3)))
    assert sum(outcomes) == 1
    assert task_store.get(aid)["usage"]["query_attempts"] == 1


def test_query_limit_keeps_evidence_and_allows_completion_after_round_and_time_reserve(runtime, monkeypatch):
    import time

    aid = _start({"max_query_attempts": 1, "max_task_rounds": 2})
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    request = {**body, "attempt_id": "first", "proposal": {"action": "propose_query", "sql": "SELECT region,total FROM orders"}}
    first = fetch.step(request)
    assert fetch.step(request) == first
    response = fetch.step({**body, "attempt_id": "second", "proposal": {
        "action": "propose_query", "sql": "SELECT region,SUM(amount) total FROM orders GROUP BY region"}})
    assert response["status"] == "delivery_checkpoint"
    with task_store.mutate(aid) as state:
        state["deadline"] = time.time() + 10
    done = fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "已回答核心问题", "evidence_refs": [first["result"]["evidence_id"]]}})
    assert done["status"] == "completed"
    state = task_store.get(aid)
    assert state["usage"]["query_attempts"] == 1 and state["tasks"]["t1"]["rounds"] == 1


def test_rejected_sql_consumes_attempt_but_result_reuse_does_not(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import checks

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    monkeypatch.setattr(checks, "check_request", lambda *_: {"checks": [{"status": "fail", "name": "readonly"}]})
    response = fetch.step({**body, "attempt_id": "bad", "proposal": {
        "action": "propose_query", "sql": "SELECT bad FROM orders"}})
    assert response["reason"] == "sql_check_failed"
    assert task_store.get(aid)["usage"]["query_attempts"] == 1
    monkeypatch.setattr(checks, "check_request", lambda *_: {"checks": []})
    result = fetch.step({**body, "attempt_id": "good", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    fetch.step({**body, "attempt_id": "inspect", "proposal": {
        "action": "inspect_result", "evidence_refs": [result["evidence_id"]]}})
    assert task_store.get(aid)["usage"]["query_attempts"] == 2


def test_result_inspection_reads_the_full_small_file_instead_of_repeating_preview(runtime, monkeypatch):
    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    rows = [[f"r{index}", index] for index in range(40)]
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda request: {
        "ok": True, "columns": ["region", "total"], "row_count": 40, "rows": rows, "truncated": False})
    result = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    inspected = fetch.step({**body, "attempt_id": "inspect", "proposal": {
        "action": "inspect_result", "read_requests": [{"evidence_id": result["evidence_id"], "limit": 40}]}})
    assert inspected["status"] == "result_inspected"
    payload = inspected["inputs"][0]
    assert payload["row_count"] == 40
    assert [row["region"] for row in payload["rows"]] == [f"r{i}" for i in range(40)]
    assert payload["preview_only"] is False


def test_result_inspection_marks_a_small_table_as_complete_preview(runtime, monkeypatch):
    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    rows = [["east", 30], ["west", 20]]
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda request: {
        "ok": True, "columns": ["region", "total"], "row_count": len(rows), "rows": rows, "truncated": False})
    result = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    inspected = fetch.step({**body, "attempt_id": "inspect", "proposal": {
        "action": "inspect_result", "evidence_refs": [result["evidence_id"]]}})
    payload = inspected["inputs"][0]
    assert [row["region"] for row in payload["rows"]] == ["east", "west"]
    assert payload["preview_only"] is False


@pytest.mark.parametrize("row_count,json_chars", [
    (0, None), (5, None), (9, None), (12, None), (20, None), (21, None), (40, None),
    (6, 4000), (6, 4001), (1, 4000), (1, 4001), (21, 6000),
])
def test_result_previews_share_adaptive_limits_without_mutating_evidence(runtime, row_count, json_chars):
    import json
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis import result_tools
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
    from dataswarm.knowledge.engine.analysis.handoff import model_feedback

    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    rows = [{"region": f"地区{index}", "total": str(index)} for index in range(row_count)]
    if json_chars:
        rows[0]["region"] += "中" * (json_chars - len(json.dumps(rows, ensure_ascii=False)))
        assert len(json.dumps(rows, ensure_ascii=False)) == json_chars
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "result"}, spec, "SELECT region,total FROM orders",
        {"columns": ["region", "total"], "row_count": row_count, "rows": rows}, "usable")["result"]
    before = deepcopy(record)
    payload = fetch.step({**body, "attempt_id": "inspect", "proposal": {
        "action": "inspect_result", "read_requests": [{"evidence_id": record["evidence_id"], "limit": 100}]}})["inputs"][0]
    if row_count <= 20 and (json_chars or 0) <= 4000:
        expected = rows
    elif rows and len(json.dumps(rows[:1], ensure_ascii=False)) > 4000:
        expected = []
    else:
        expected = rows[:10]
        while len(json.dumps(expected, ensure_ascii=False)) > 4000:
            expected = expected[:-1]
    child = result_tools.model_record(record)
    parent = model_feedback({"results": [record]})["results"][0]
    assert payload["rows"] == rows and payload["has_more"] is False
    assert child["preview_rows"] == parent["preview_rows"] == expected
    assert child["preview_only"] == parent["preview_only"] == (len(expected) < row_count)
    assert len(json.dumps(child["preview_rows"], ensure_ascii=False)) <= 4000
    if child["preview_only"]:
        info = child["preview_truncation"]
        assert info == parent["preview_truncation"]
        assert info["returned_rows"] == len(expected) and info["total_rows"] == row_count
        assert info["reasons"] == (["row_limit"] if row_count > 20 else []) + (
            ["json_char_limit"] if (json_chars or 0) > 4000 else [])
    else:
        assert "preview_truncation" not in payload and "preview_truncation" not in child
    assert record == before


def test_preview_character_limit_keeps_whole_prefix_rows_and_escaped_json():
    import json
    from dataswarm.knowledge.engine.analysis.result_tools import model_record

    rows = [{"text": '引号"和换行\n' * 20} for _ in range(4)] + [{"text": "长文本" * 2000}]
    record = {"row_count": 6, "preview_rows": rows + [{"text": "tail"}]}
    view = model_record(record)
    assert view["preview_rows"] == rows[:4]
    assert len(json.dumps(view["preview_rows"], ensure_ascii=False)) <= 4000
    assert view["preview_truncation"]["reasons"] == ["json_char_limit"]
    assert view["preview_truncation"]["returned_rows"] == 4
    # Legacy records may have fewer stored rows; never label them as complete.
    legacy = model_record({"row_count": 12, "preview_rows": [{"v": i} for i in range(5)]})
    assert legacy["preview_only"] and legacy["preview_truncation"]["reasons"] == ["incomplete_stored_preview"]


def test_exploration_requires_current_explanation_and_never_blocks_core_delivery(runtime, monkeypatch):
    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    record = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "东部金额为3", "evidence_refs": [record["evidence_id"]]}})
    extra = {"task_id": "extra", "query_text": "进一步细分", "purpose": "探索", "goal_ids": ["g1"],
             "source_id": "src", "scope": "exploration", "required": True, "expected_output": "解释差异"}
    with pytest.raises(ValueError, match="current_answer"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [extra]})
    answer = {"summary": "东部金额为3；尚无额外比较证据。", "evidence_refs": [record["evidence_id"]]}
    with pytest.raises(ValueError, match="review-core"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [extra], "current_answer": answer})
    from dataswarm.knowledge.engine.analysis.planning_stage import review

    review({"analysis_id": aid, "core_review": {"task_ids": ["t1"], "answer": answer}})
    fetch.submit_plan({"analysis_id": aid, "tasks": [extra], "current_answer": answer})
    state = task_store.get(aid)
    assert not state["tasks"]["extra"]["spec"]["required"]
    assert state["current_answer"]["summary"] == answer["summary"]
    assert fetch.finish({"analysis_id": aid})["status"] == "completed"


def test_core_review_waits_for_returned_tasks_and_blocks_exploration_until_gap_is_filled(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import runtime_api

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    record = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    answer = {"summary": "已取得本期金额，缺少比较期", "evidence_refs": [record["evidence_id"]],
              "remaining_questions": ["比较期金额缺失"]}
    review = {"analysis_id": aid, "core_review": {"task_ids": ["t1"], "answer": answer}}
    with pytest.raises(ValueError, match="not returned"):
        runtime_api.handle("review-core", review)
    fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task", "reason": "只有本期",
        "evidence_refs": [record["evidence_id"]], "completion_status": "partial", "remaining_questions": ["比较期金额缺失"]}})
    inherited = runtime_api.handle("review-core", {**review, "core_review": {
        "task_ids": ["t1"], "answer": {**answer, "remaining_questions": []}}})
    assert inherited["planning_stage"] == "core"
    assert inherited["inherited_remaining_questions"] == ["比较期金额缺失"]
    assert inherited["current_answer"]["remaining_questions"] == ["比较期金额缺失"]
    assert runtime_api.handle("review-core", review)["planning_stage"] == "core"
    extra = {"task_id": "extra", "query_text": "新维度分析", "purpose": "补充", "goal_ids": ["g1"],
             "source_id": "src", "expected_output": "新方向结果"}
    with pytest.raises(ValueError, match="fills_gap"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [extra]})
    with pytest.raises(ValueError, match="review-core"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [{**extra, "scope": "exploration"}]})
    fetch.submit_plan({"analysis_id": aid, "tasks": [{**extra, "query_text": "取得比较期金额", "fills_gap": "比较期金额缺失"}]})
    assert task_store.get(aid)["tasks"]["extra"]["spec"]["fills_gap"] == "比较期金额缺失"
    with pytest.raises(ValueError, match="core_review.task_ids: expected="):
        runtime_api.handle("review-core", review)
    lease = fetch.dispatch({"analysis_id": aid})["tasks"][0]["lease"]
    supplement = {"analysis_id": aid, "task_id": "extra", "lease": lease}
    fetch.prepare({**supplement, "attempt_id": "prepare-extra"})
    other = fetch.step({**supplement, "attempt_id": "query-extra", "proposal": {
        "action": "propose_query", "sql": "SELECT region,SUM(amount) total FROM orders GROUP BY region"}})["result"]
    fetch.step({**supplement, "attempt_id": "done-extra", "proposal": {"action": "complete_task",
        "reason": "比较期金额已取得", "evidence_refs": [other["evidence_id"]]}})
    reviewed = runtime_api.handle("review-core", {"analysis_id": aid, "core_review": {
        "task_ids": ["t1", "extra"], "answer": {"summary": "本期及比较期已具备，直接问题已回答",
        "evidence_refs": [record["evidence_id"], other["evidence_id"]], "remaining_questions": []}}})
    assert reviewed["planning_stage"] == "supplementary"
    assert fetch.finish({"analysis_id": aid})["status"] == "completed"


def test_core_review_is_unavailable_after_global_closing(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import lifecycle, runtime_api

    aid = _start()
    _plan(aid)
    with task_store.mutate(aid) as state:
        lifecycle.transition(state, "test")
    response = runtime_api.handle("review-core", {"analysis_id": aid, "core_review": {
        "task_ids": ["t1"], "answer": {"summary": "当前答案", "evidence_refs": ["not-existing"]}}})
    assert response["phase"] == "closing"
    assert task_store.get(aid)["core_review"] is None


def test_reviewed_exploration_is_not_dispatched_after_core_evidence_becomes_stale(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import runtime_api

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    record = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task", "reason": "已回答",
        "evidence_refs": [record["evidence_id"]]}})
    runtime_api.handle("review-core", {"analysis_id": aid, "core_review": {"task_ids": ["t1"], "answer": {
        "summary": "east金额3", "evidence_refs": [record["evidence_id"]]}}})
    fetch.submit_plan({"analysis_id": aid, "tasks": [{"task_id": "extra", "query_text": "可选细分", "purpose": "补充",
        "goal_ids": ["g1"], "source_id": "src", "expected_output": "补充发现", "scope": "exploration"}]})
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["results"][0]["quality"] = "stale"
    assert fetch.dispatch({"analysis_id": aid}, include_optional=True)["tasks"] == []


def test_exploration_goal_provenance_overrides_accidental_required_flag(runtime):
    aid = _historical_start({"intent": {"question_raw": "比较金额", "question_std": "比较金额", "intent": "analysis",
        "goals": ["比较金额", "额外探索"], "goal_basis": {"g1": {"origin": "user", "reason": "比较金额"},
        "g2": {"origin": "exploration", "reason": "额外维度"}}}})["analysis_id"]
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    fetch.submit_plan({"analysis_id": aid, "tasks": [{"task_id": "extra", "query_text": "额外探索", "purpose": "探索",
        "goal_ids": ["g2"], "source_id": "src", "expected_output": "补充证据"}],
        "perspectives": [{"perspective_id": "p", "question": "额外洞察", "goal_ids": ["g2"], "rationale": "额外维度"}]})
    state = task_store.get(aid)
    assert not state["tasks"]["extra"]["spec"]["required"] and not state["perspectives"]["p"]["required"]
    assert fetch.finish({"analysis_id": aid})["missing_goals"] == ["g1"]


@pytest.mark.parametrize("wrong_total", [False, True])
def test_declared_output_properties_are_checked_on_verified_complete_files(runtime, monkeypatch, wrong_total):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid, required_outputs=[
        {"output_id": "regions", "description": "地区金额排名", "checks": [
            {"kind": "nonempty"}, {"kind": "coverage", "field": "region", "values": ["east", "west"]},
            {"kind": "unique", "field": "region"}, {"kind": "ordered", "field": "amount"},
            {"kind": "sum_equals", "field": "amount", "target_output": "total", "target_field": "amount"}]},
        {"output_id": "total", "description": "总体金额", "checks": [{"kind": "nonempty"}]}])
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    a = fetch._complete({**body, "attempt_id": "regions"}, spec, "SELECT region,amount",
        {"columns": ["region_label", "value"], "rows": [["east", 30], ["west", 20]], "row_count": 2}, "usable")["result"]
    b = fetch._complete({**body, "attempt_id": "total"}, spec, "SELECT total",
        {"columns": ["total_value"], "rows": [[60 if wrong_total else 50]], "row_count": 1}, "usable")["result"]
    response = fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "地区及总体金额已取得", "evidence_refs": [a["evidence_id"], b["evidence_id"]],
        "deliverable_bindings": [
            {"output_id": "regions", "evidence_id": a["evidence_id"], "fields": {"region": "region_label", "amount": "value"}},
            {"output_id": "total", "evidence_id": b["evidence_id"], "fields": {"amount": "total_value"}}]}})
    assert response["status"] == "completed"
    assert response["acceptance_result"]["status"] == ("failed" if wrong_total else "passed")
    assert response["completion"]["status"] == ("partial" if wrong_total else "completed")
    assert response["needs_parent_decision"] == wrong_total
    assert len(task_store.get(aid)["tasks"]["t1"]["results"]) == 2
    if wrong_total:
        assert response["completion"]["remaining_questions"]
        failed = next(check for check in response["acceptance_result"]["checks"] if check["kind"] == "sum_equals")
        assert failed["observed"]["actual_sum"] == "50"
        assert failed["observed"]["target_sum"] == "60"
        assert failed["observed"]["tolerance"] == 0.01
        assert "target_sum" in str(response["completion"]["remaining_questions"])
        from dataswarm.knowledge.engine.analysis import worker
        monkeypatch.setattr(worker, "build_default_provider", lambda: pytest.fail("failed acceptance must return to parent"))
        with pytest.raises(budget.BudgetExceeded):
            worker.run(body)


def test_missing_required_output_returns_partial_instead_of_query_repair(runtime):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid, required_outputs=[{"output_id": "comparison", "description": "两个期间金额",
        "checks": [{"kind": "coverage", "field": "period", "values": ["2017-07", "2017-08"]}]}])
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "result"}, spec, "SELECT month,amount",
        {"columns": ["month", "amount"], "rows": [["2017-08", 10]], "row_count": 1}, "usable")["result"]
    done = fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "已有8月金额", "evidence_refs": [record["evidence_id"]], "deliverable_bindings": [
            {"output_id": "comparison", "evidence_id": record["evidence_id"], "fields": {"period": "month"}}]}})
    assert done["completion"]["status"] == "partial" and done["needs_parent_decision"]
    assert done["acceptance_result"]["checks"][0]["status"] == "fail"
    assert done["acceptance_result"]["checks"][0]["observed"]["missing_values"] == ["2017-07"]
    assert task_store.get(aid)["tasks"]["t1"]["status"] == "succeeded"
    assert fetch.finish({"analysis_id": aid})["status"] == "partial"


def test_worker_returns_failed_acceptance_to_parent_without_another_model_round(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid, required_outputs=[{"output_id": "comparison", "description": "两个期间",
        "checks": [{"kind": "coverage", "field": "period", "values": ["2017-07", "2017-08"]}]}])
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT month,amount",
        {"columns": ["month", "amount"], "rows": [["2017-08", 10]], "row_count": 1}, "usable")["result"]
    calls = []

    class Provider(_WorkerProviderStub):
        output_budget = 1024
        timeout_s = 60
        last_completion = SimpleNamespace(input_tokens=10, output_tokens=10)

        def generate_typed(self, prompt, *_args, **_kwargs):
            assert not calls, "failed acceptance must not ask worker to repair itself"
            calls.append(prompt)
            self.before_request(prompt)
            return FetchAction(action="complete_task", reason="已有8月金额", evidence_refs=[record["evidence_id"]],
                deliverable_bindings=[{"output_id": "comparison", "evidence_id": record["evidence_id"],
                                       "fields": {"period": "month"}}])

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    response = worker.run(body)
    assert response["needs_parent_decision"] and response["completion"]["status"] == "partial"
    assert len(calls) == 1 and task_store.get(aid)["usage"]["query_attempts"] == 0


def test_acceptance_does_not_trust_tampered_files_or_fake_logical_columns(runtime):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid, required_outputs=[{"output_id": "amount", "description": "金额",
        "checks": [{"kind": "ordered", "field": "amount"}]}])
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "result"}, spec, "SELECT amount",
        {"columns": ["amount"], "rows": [[10]], "row_count": 1}, "usable")["result"]
    Path(record["artifact"]).write_text("amount\n999\n", encoding="utf-8")
    done = fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "金额已取得", "evidence_refs": [record["evidence_id"]], "deliverable_bindings": [
            {"output_id": "amount", "evidence_id": record["evidence_id"], "fields": {"amount": "amount"}}]}})
    assert done["needs_parent_decision"] and done["acceptance_result"]["status"] == "failed"
    assert any("hash" in c["detail"] for c in done["acceptance_result"]["checks"])


@pytest.mark.parametrize("check,rows,fields", [
    ({"kind": "unique", "field": "region"}, [["east", 10], ["east", 5]], {"region": "region"}),
    ({"kind": "ordered", "field": "amount"}, [["east", 5], ["west", 10]], {"amount": "amount"}),
    ({"kind": "ordered", "field": "amount"}, [["east", 10]], {"amount": "nonexistent"})])
def test_output_validation_rejects_wrong_properties_without_retrying(runtime, check, rows, fields):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid, required_outputs=[{"output_id": "regions", "description": "地区结果", "checks": [check]}])
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "result"}, spec, "SELECT region,amount",
        {"columns": ["region", "amount"], "rows": rows, "row_count": len(rows)}, "usable")["result"]
    response = fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "现有地区结果", "evidence_refs": [record["evidence_id"]], "deliverable_bindings": [
            {"output_id": "regions", "evidence_id": record["evidence_id"], "fields": fields}]}})
    if "nonexistent" in fields.values():
        assert response["status"] == "revise_completion"
        response = fetch.step({**body, "attempt_id": "binding-still-wrong", "proposal": {
            "action": "complete_task", "reason": "未能修正绑定", "evidence_refs": [record["evidence_id"]],
            "deliverable_bindings": [{"output_id": "regions", "evidence_id": record["evidence_id"], "fields": fields}]}})
    only_order = check["kind"] == "ordered" and "nonexistent" not in fields.values()
    assert response["status"] == "completed"
    assert response["completion"]["status"] == ("completed" if only_order else "partial")
    assert response["needs_parent_decision"] == (not only_order)
    state = task_store.get(aid)
    assert state["tasks"]["t1"]["deliverable_bindings"][0]["fields"] == fields
    assert state["usage"]["query_attempts"] == 0


def test_global_closing_blocks_parent_replanning_dispatch_and_child_queries(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import lifecycle, runtime_api

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    record = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    with task_store.mutate(aid) as state:
        lifecycle.transition(state, "test_resource_reserve")
    original = task_store.get(aid)
    assert original["usage"]["sql"] < original["limits"]["max_sql"]
    draft = {**original["tasks"]["t1"]["spec"], "task_id": "new"}
    assert fetch.submit_plan({"analysis_id": aid, "tasks": [draft]})["phase"] == "closing"
    assert runtime_api.handle("dispatch", {"analysis_id": aid})["tasks"] == []
    response = fetch.step({**body, "attempt_id": "blocked", "proposal": {
        "action": "propose_query", "sql": "SELECT more FROM orders"}})
    assert response["status"] == "delivery_checkpoint"
    assert task_store.get(aid)["usage"] == original["usage"]
    with pytest.raises(budget.BudgetExceeded, match="analysis_closing"):
        budget.reserve(aid, "bypass", task_id="t1", lease=body["lease"])
    with task_store.mutate(aid) as state:
        state["deadline"] += 100
        state["usage"]["sql"] = 0
    assert lifecycle.refresh(aid)["phase"] == "closing"
    done = fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "已充分回答地区金额", "evidence_refs": [record["evidence_id"]],
        "followup_questions": ["后续可调查季节性"]}})
    assert done["completion"]["status"] == "completed"
    assert done["completion"]["followup_questions"] == ["后续可调查季节性"]
    assert fetch.finish({"analysis_id": aid})["status"] == "completed"
    assert task_store.get(aid)["phase"] == "delivered"


@pytest.mark.parametrize("completion_status", ["completed", "partial"])
def test_closing_worker_computes_existing_evidence_then_summarizes(runtime, monkeypatch, completion_status):
    from dataswarm.knowledge.engine.analysis import worker, lifecycle

    aid = _start()
    body = _plan(aid, acceptance=["给出地区金额及已有数据支持的比较，不要求季节性归因"])
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    record = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    with task_store.mutate(aid) as state:
        lifecycle.transition(state, "test_reserve")
    calls = []

    class Provider(_WorkerProviderStub):
        output_budget = 1024
        timeout_s = 60

        def generate_typed(self, prompt, *_args, **_kwargs):
            self.before_request(prompt)
            calls.append(prompt)
            if len(calls) == 1:
                return FetchAction(action="compute", code="output={'columns':['amount'],'rows':[[3]]}",
                    reason="为报告整理已有金额", evidence_refs=[record["evidence_id"]])
            state = task_store.get(aid)
            ref = state["tasks"]["t1"]["results"][-1]["evidence_id"]
            return FetchAction(action="complete_task", reason="金额为3；已整理现有证据", evidence_refs=[ref],
                completion_status=completion_status, remaining_questions=["缺少用户要求的历史数据"] if completion_status == "partial" else [],
                followup_questions=["可选季节性分析"])

        last_completion = SimpleNamespace(input_tokens=10, output_tokens=10)

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda *_: pytest.fail("closing must never query"))
    result = worker.run(body)
    assert result["completion"]["status"] == completion_status
    assert len(calls) == 2 and '"settlement_only": true' in calls[0]
    assert "给出地区金额" in calls[0]
    assert task_store.get(aid)["usage"]["query_attempts"] == 1
    assert task_store.get(aid)["usage"]["model_calls"] == 2
    assert len(task_store.get(aid)["tasks"]["t1"]["results"]) == 2


def test_exploration_limit_transitions_without_discarding_inflight_results(runtime, monkeypatch):
    import time
    from dataswarm.knowledge.engine.analysis import lifecycle

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    with task_store.mutate(aid) as state:
        state["deadline"] = time.time() + budget.delivery_reserve(state) - 1
    before = lifecycle.refresh(aid)
    assert before["phase"] == "closing" and before["tasks"]["t1"]["status"] == "running"
    assert lifecycle.refresh(aid)["revision"] == before["revision"]


def test_parent_closing_tool_window_has_no_replanning_or_dispatch():
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    class Abilities:
        def add_ability(self, *_args):
            pass

    rail = AnalysisRuntimeRail("owner")
    rail.init(SimpleNamespace(ability_manager=Abilities()))
    rail.analysis_id = "analysis"
    tool = rail._phase_tool_info({"phase": "closing", "tasks": {}})
    assert set(tool.parameters["properties"]["action"]["enum"]) == {"fetch-run", "finish", "status", "read-results"}
    fields = tool.parameters["properties"]["payload"]["properties"]
    assert not {"tasks", "perspectives", "include_optional", "compile", "proposal"} & set(fields)


def test_closing_uses_conversation_lifetime_without_another_report_budget(runtime):
    from dataswarm.knowledge.engine.analysis import lifecycle
    import time

    aid = _start({"max_model_calls": 6})
    body = _plan(aid)
    with task_store.mutate(aid) as state:
        state["usage"]["model_calls"] = 6
        state["usage"]["model_tokens"] = state["limits"]["max_model_tokens"]
        state["deadline"] = time.time() - 1
        lifecycle.transition(state, "model_calls_reserved")
    budget.reserve(aid, "worker", task_id="t1", lease=body["lease"], model_tokens=1,
                   delivery=True, worker_settlement=True)
    budget.reserve(aid, "parent", model_tokens=1, delivery=True)
    current = task_store.get(aid)
    assert current["usage"]["model_calls"] == 8
    assert "report_generation" not in current
    with pytest.raises(budget.BudgetExceeded, match="analysis_closing"):
        budget.reserve(aid, "new-exploration", model_tokens=1)
    with budget.action_scope(aid, "worker"):
        with pytest.raises(budget.BudgetExceeded, match="analysis_closing"):
            budget.consume_sql()


def test_exhausted_exploration_keeps_normal_report_contract_and_renderer(runtime, monkeypatch, tmp_path):
    import time
    from dataswarm.knowledge.engine.analysis import lifecycle
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["deadline"] = time.time() - 1
        state["usage"]["model_calls"] = state["limits"]["max_model_calls"]
        state["usage"]["model_tokens"] = state["limits"]["max_model_tokens"]
        lifecycle.transition(state, "model_tokens_exhausted")
    spec = {"title": "地区金额", "summary": [{"text": "东部金额30", "evidence_refs": ["e"]}],
        "sections": [{"title": "地区比较", "conclusion": "东部金额30", "evidence_refs": ["e"]}]}
    assert report_gate({**spec, "analysis_id": aid}, task_store.get(aid))["ok"]
    assert fetch.finish({"analysis_id": aid, "summary": "东部金额30", "report_spec": spec})["status"] == "completed"
    calls = []
    monkeypatch.setattr(fetch, "render_report", lambda analysis_id, report_spec: calls.append(report_spec) or {"status": "completed"})
    assert fetch.render_report(aid, spec)["status"] == "completed" and calls == [spec]
    assert task_store.get(aid)["report"]["summary"] == "东部金额30"


@pytest.mark.asyncio
async def test_current_answer_streams_once_with_valid_evidence(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    record = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})["result"]
    answer = {"summary": "东部金额为3", "evidence_refs": [record["evidence_id"]], "remaining_questions": []}
    with task_store.mutate(aid) as state:
        state["current_answer"] = answer
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    emitted = []

    async def write_stream(chunk):
        emitted.append(chunk)

    ctx = SimpleNamespace(inputs=SimpleNamespace(tool_name="analysis_task", tool_result={"ok": True},
        tool_args={"action": "submit-plan", "payload": {"current_answer": answer}}),
        session=SimpleNamespace(write_stream=write_stream))
    await rail.after_tool_call(ctx)
    await rail.after_tool_call(ctx)
    assert len(emitted) == 1 and emitted[0].type == "llm_output"
    assert answer["summary"] in emitted[0].payload["content"]


def test_delivery_summary_discloses_exploratory_evidence_without_another_model_call():
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    report = {"answer_summary": "复购率为12%", "evidence": [{"authoritative": False}]}
    assert "探索口径" in AnalysisRuntimeRail._delivery_text(report)
    report["evidence"] = [{"authoritative": True}]
    assert "探索口径" not in AnalysisRuntimeRail._delivery_text(report)


def test_metric_adapter_preserves_in_filter_values():
    spec = compile_provider._spec_of({"selected_metrics": ["sales"], "filters": [
        {"field": "country", "op": "in", "values": ["USA", "Canada"]}]})
    assert spec["filters"][0]["value"] == ["USA", "Canada"]


def test_progressive_plan_preserves_uncovered_goals_for_delivery(runtime):
    aid = _historical_start({"intent": {"question_raw": "Compare and summarize", "question_std": "Compare and summarize",
        "intent": "analysis", "goals": ["Compare", "Summarize"]}})["analysis_id"]
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    result = fetch.submit_plan({"analysis_id": aid, "tasks": [{"task_id": "first", "query_text": "Compare amounts",
        "purpose": "Comparison", "source_id": "src", "goal_ids": ["g1"], "expected_output": "region,total"}]})
    assert result["unplanned_goals"] == ["g2"]
    assert task_store.get(aid)["intent"]["goals"] == ["Compare", "Summarize"]
    assert fetch.finish({"analysis_id": aid})["missing_goals"] == ["g1", "g2"]


def test_plan_can_edit_drafts_and_add_tasks_atomically(runtime):
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    task = {"task_id": "t1", "query_text": "Compare amounts", "purpose": "Comparison", "source_id": "src",
            "goal_ids": ["g1"], "expected_output": "region,total"}
    fetch.submit_plan({"analysis_id": aid, "tasks": [task]})
    fetch.submit_plan({"analysis_id": aid, "tasks": [
        {**task, "query_text": "Compare by region", "perspective_ids": ["p1"]},
        {**task, "task_id": "t2", "query_text": "Compare by month", "perspective_ids": ["p1"]}],
        "perspectives": [{"perspective_id": "p1", "question": "What comparison supports the summary?",
                          "rationale": "Reuse the same factual comparison", "goal_ids": ["g1"]}]})
    state = task_store.get(aid)
    assert set(state["tasks"]) == {"t1", "t2"}
    assert state["tasks"]["t1"]["spec"]["query_text"] == "Compare by region"
    assert state["tasks"]["t1"]["rounds"] == 0
    assert state["tasks"]["t1"]["batch"] == 0 and state["tasks"]["t2"]["batch"] == 1


@pytest.mark.parametrize("status", ["running", "failed"])
def test_plan_can_add_work_without_successful_previous_batch(runtime, status):
    aid = _start()
    body = _plan(aid)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["status"] = status
    before = task_store.get(aid)["tasks"]["t1"]
    result = fetch.submit_plan({"analysis_id": aid, "tasks": [{
        **before["spec"], "task_id": "t2", "query_text": "核对金额字段的有效覆盖"}]})
    state = task_store.get(aid)
    assert result["ok"] and state["tasks"]["t1"] == before
    if status == "running":
        assert fetch.dispatch({"analysis_id": aid})["tasks"] == []
        assert state["tasks"]["t1"]["lease"] == body["lease"]


def test_repeated_physical_request_reuses_evidence_without_failing_task(runtime):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid)
    task = task_store.get(aid)["tasks"]["t1"]
    action = FetchAction(action="request_evidence", tool="list_tables", missing="核对可用表")
    first = {"evidence_id": "physical-1", "request_digest": "unused", "response": {"tables": ["orders"]}}
    import hashlib
    import json

    first["request_digest"] = hashlib.sha256(json.dumps({"tool": "list_tables", "args": {"source_id": "src"}},
                                                       sort_keys=True).encode()).hexdigest()
    task["evidence_requests"] = [first]
    result = fetch._evidence(body, TaskSpec.model_validate(task["spec"]), task, action)
    assert result["reused"] and result["evidence_id"] == "physical-1"
    assert task_store.get(aid)["tasks"]["t1"]["status"] == "running"


def test_repeated_query_returns_feedback_instead_of_terminating_task():
    from dataswarm.knowledge.engine.analysis import recovery

    task = {"status": "running", "rounds": 2}
    result = recovery.reject(task, "no_progress", "Use prior feedback")
    assert result["status"] == "revise_query" and task["status"] == "repairing"


def test_model_materials_keeps_recalled_unbound_fact_tables():
    tables = [{"table": name, "source_id": "src", "columns": [{"name": column}]}
              for name, column in [("orders", "payment_value"), ("items", "price"), ("payments", "amount")]]
    projected = fetch.model_materials({"packs": {"metrics_candidates": [
        {"metric_key": "gmv", "bindings": [{"source_table": "orders"}]}], "schema_tables": tables}})
    assert {t["table"] for t in projected["packs"]["schema_tables"]} == {"orders", "items", "payments"}


def test_planning_outline_shows_same_source_alternative_fact_tables(runtime, monkeypatch):
    from dataswarm.knowledge.engine.metrics import semantic_link, store as metric_store
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta

    tables = [TableMeta(source_id="src", source_type="mysql", database="db", name=name,
                        columns=[ColumnMeta(source_id="src", source_type="mysql", database="db", table=name, name=column)])
              for name, column in [("orders", "payment_value"), ("items", "price")]]
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda _: ([], {
        "src": SimpleNamespace(tables=tables), "unrelated": SimpleNamespace(tables=tables)}))
    monkeypatch.setattr(metric_store, "list_effective_published", lambda _: [])
    context = {"packs": {"schema_tables": [{"source_id": "src", "table": "orders"}]}}
    fetch._planning_schema_outline(context, None)
    projected = fetch.model_materials(context)["packs"]["schema_outline"]
    assert [{key: item[key] for key in ("source_id", "table", "columns")} for item in projected] == [
        {"source_id": "src", "table": "orders", "columns": ["payment_value"]},
        {"source_id": "src", "table": "items", "columns": ["price"]}]
    assert [item["sql_identifier"] for item in projected] == ['`db`.`orders`', '`db`.`items`']


def test_planning_keeps_recall_verdict_without_metric_injection(runtime, monkeypatch):
    from dataswarm.knowledge.engine.metrics import semantic_link, store as metric_store

    revision = SimpleNamespace(revision_id="r1", display_name="Sales", definition_payload=lambda: {"expression": "SUM(amount)"})
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda _: ([], {"src": SimpleNamespace(tables=[])}))
    monkeypatch.setattr(semantic_link, "resolve_source_map", lambda _: {"bound": "src", "other": "unrelated"})
    monkeypatch.setattr(metric_store, "list_effective_published", lambda _: [
        (SimpleNamespace(metric_key="sales", name="Sales"), revision),
        (SimpleNamespace(metric_key="private", name="Other"), SimpleNamespace(**{**vars(revision), "revision_id": "r2"}))])
    monkeypatch.setattr(metric_store, "list_bindings", lambda rid: [SimpleNamespace(
        datasource_ref="bound" if rid == "r1" else "other", source_table="orders", column_map={})])
    context = {"packs": {"schema_tables": [{"source_id": "src", "table": "orders"}]}}
    fetch._planning_schema_outline(context, None)
    assert context["packs"].get("metrics_candidates", []) == []


def test_recalled_metric_summary_gets_authorized_published_time_definition(runtime, monkeypatch):
    from dataswarm.knowledge.engine.metrics import semantic_link, store as metric_store
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    monkeypatch.setattr(semantic_link, "current_snapshots", lambda _: ([], {"src": SimpleNamespace(tables=[])}))
    monkeypatch.setattr(semantic_link, "resolve_source_map", lambda _: {"bound": "src"})
    revision = SimpleNamespace(revision_id="r1", definition_payload=lambda: {
        "time_dimension": "sales.date", "allowed_dimensions": ["sales.country"]})
    monkeypatch.setattr(metric_store, "list_effective_published", lambda _: [(SimpleNamespace(metric_key="sales"), revision)])
    monkeypatch.setattr(metric_store, "list_bindings", lambda _: [SimpleNamespace(
        datasource_ref="bound", source_table="sales", column_map={})])
    context = {"packs": {"schema_tables": [{"source_id": "src"}], "metrics_candidates": [
        {"metric_key": "sales", "revision_id": "r1", "matched_on": ["name"]}]}}
    fetch._planning_schema_outline(context, None)
    task = TaskSpec(task_id="monthly", query_text="Monthly sales", purpose="trend", goal_ids=["g1"],
                    source_id="src", selected_metrics=["sales"], expected_output="month,total",
                    time={"start": "2025-01-01", "end_exclusive": "2026-01-01", "grain": "month"})
    fetch._canonical_metric_parameters(task, context)
    assert task.time["dimension"] == "sales.date"
    assert context["packs"]["metrics_candidates"][0]["matched_on"] == ["name"]
    # A stale recall revision must not silently acquire the current definition.
    context["packs"]["metrics_candidates"] = [{"metric_key": "sales", "revision_id": "old"}]
    fetch._planning_schema_outline(context, None)
    assert "definition" not in context["packs"]["metrics_candidates"][0]


def test_metric_time_request_without_definition_is_rejected_before_freezing(runtime):
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    with task_store.mutate(aid) as state:
        state["context"]["packs"]["metrics_candidates"] = [{"metric_key": "sales"}]
    with pytest.raises(ValueError, match="time.dimension"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [{"task_id": "monthly", "query_text": "Monthly sales",
            "purpose": "trend", "goal_ids": ["g1"], "source_id": "src", "selected_metrics": ["sales"],
            "expected_output": "month,total", "time": {"start": "2025-01-01", "end_exclusive": "2026-01-01"}}]})
    assert task_store.get(aid)["tasks"] == {}


def test_model_materials_preserves_outline_when_full_metadata_is_bounded():
    tables = [{"table": name, "source_id": "src", "comment": "x" * 15000, "columns": [{"name": "price"}]}
              for name in ("orders", "customers", "products", "items")]
    projected = fetch.model_materials({"packs": {"schema_tables": tables}})["packs"]
    assert len(projected["schema_tables"]) == 3
    assert {t["table"] for t in projected["schema_outline"]} == {"orders", "customers", "products", "items"}


def test_model_materials_full_context_route_keeps_gate_approved_structure():
    tables = [{"table": f"t{i}", "source_id": "src",
               "columns": [{"name": f"c{j}", "field_context": {"values": "y" * 100}} for j in range(40)]}
              for i in range(12)]
    projected = fetch.model_materials({"route": "full_context",
                                       "packs": {"schema_tables": tables, "metrics_candidates": []}})["packs"]
    # 小目录快速通道：结构已过 32768 token 门，投影不再截表/截列/降级
    assert len(projected["schema_tables"]) == 12
    assert all(len(t["columns"]) == 40 for t in projected["schema_tables"])
    # 超限只省略观测值；不能删掉模型所需统计与采样边界。
    assert all(c["field_context"] == {"observed_values_omitted": True}
               for t in projected["schema_tables"] for c in t["columns"])
    assert "field_supplements" in projected
    # 非快速通道路由保持原有限额（8 表 × 30 列）
    normal = fetch.model_materials({"route": "full_recall",
                                    "packs": {"schema_tables": tables, "metrics_candidates": []}})["packs"]
    assert len(normal["schema_tables"]) == 8
    assert all(len(t["columns"]) == 30 for t in normal["schema_tables"])


def test_merged_materials_adopts_planning_caliber_and_flags_drift():
    materials = {"packs": {
        "metrics_candidates": [{"metric_key": "gmv", "revision_id": "r2", "matched_on": ["name"]},
                               {"metric_key": "orders", "revision_id": "r1"}],
        "glossary": [{"term_id": "t1", "name": "活跃客户", "definition": "召回新定义"}]},
        "warnings": ["w0"]}
    public = {
        "metrics_selected": [{"metric_key": "gmv", "revision_id": "r1", "definition": {"expression": "SUM(amount)"}}],
        "metrics_candidates": [],
        "glossary": [{"term_id": "t1", "name": "活跃客户", "definition": "规划采用定义"}],
        "knowledge_rules": [{"asset_id": "k1", "revision": 3, "scope": {"workspace_wide": True}}],
        "knowledge_assets": []}
    merged = fetch.merged_materials(materials, public)
    # 规划采用的指标成为唯一权威对象：候选去重、带采用标记
    assert merged["packs"]["metrics_selected"] == [
        {"metric_key": "gmv", "revision_id": "r1", "definition": {"expression": "SUM(amount)"},
         "planning_adopted": True}]
    assert [m["metric_key"] for m in merged["packs"]["metrics_candidates"]] == ["orders"]
    assert not any(m.get("planning_adopted") for m in merged["packs"]["metrics_candidates"])
    # 版本漂移显式告警，而不是静默混用两套口径
    assert "w0" in merged["warnings"]
    assert any("gmv" in w and "r1" in w for w in merged["warnings"])
    assert any("t1" in w for w in merged["warnings"])
    # 术语与规则采用规划内容并带标记
    assert merged["packs"]["glossary"] == [
        {"term_id": "t1", "name": "活跃客户", "definition": "规划采用定义", "planning_adopted": True}]
    assert merged["packs"]["knowledge_rules"] == [
        {"asset_id": "k1", "revision": 3, "scope": {"workspace_wide": True}, "planning_adopted": True}]
    # 存储的任务上下文永不被就地修改
    assert materials["packs"]["glossary"][0]["definition"] == "召回新定义"
    assert len(materials["packs"]["metrics_candidates"]) == 2
    assert materials["warnings"] == ["w0"]


def test_prepare_merges_adopted_context_into_single_materials(runtime):
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    with task_store.mutate(aid) as state:
        state["context"]["packs"]["metrics_candidates"] = [
            {"metric_key": "gmv", "revision_id": "r1", "definition": {"expression": "SUM(amount)"}}]
    fetch.submit_plan({"analysis_id": aid, "tasks": [
        {"task_id": "t1", "query_text": "按客户地区汇总订单金额", "purpose": "比较地区金额", "goal_ids": ["g1"],
         "source_id": "src", "expected_output": "region,total", "reference_metrics": ["gmv"]}]})
    leased = fetch.dispatch({"analysis_id": aid})["tasks"][0]
    response = fetch.prepare({"analysis_id": aid, "task_id": "t1", "lease": leased["lease"],
                              "attempt_id": "prepare-merged"})
    assert "public_context" not in response
    adopted = [m for m in response["materials"]["packs"]["metrics_candidates"] if m.get("planning_adopted")]
    assert [m["metric_key"] for m in adopted] == ["gmv"]
    # 服务端存储保持纯召回材料，采用标记只存在于模型面响应
    stored = task_store.get(aid)["tasks"]["t1"]["context"]
    assert not any(m.get("planning_adopted") for m in stored["packs"].get("metrics_candidates") or [])
    # attempt 重放走同一合并口径
    replay = budget.replay_response(aid, task_store.get(aid)["attempts"]["prepare-merged"])
    assert "public_context" not in replay
    assert any(m.get("planning_adopted") for m in replay["materials"]["packs"]["metrics_candidates"])


def test_worker_prompt_carries_merged_caliber_contract(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker

    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    with task_store.mutate(aid) as state:
        state["context"]["packs"]["metrics_candidates"] = [
            {"metric_key": "gmv", "revision_id": "r1", "definition": {"expression": "SUM(amount)"}}]
    fetch.submit_plan({"analysis_id": aid, "tasks": [
        {"task_id": "t1", "query_text": "按客户地区汇总订单金额", "purpose": "比较地区金额", "goal_ids": ["g1"],
         "source_id": "src", "expected_output": "region,total", "reference_metrics": ["gmv"],
         "execution_hint": "delegate"}]})
    leased = fetch.dispatch({"analysis_id": aid})["tasks"][0]

    class Provider(_WorkerProviderStub):
        output_budget = 8192
        timeout_s = 60

        def generate_typed(self, prompt, *_args, **_kwargs):
            # 模型面契约：口径标记与解释句真实到达 worker prompt，旧并列键消失
            assert "planning_adopted=true 的对象是规划采用口径" in prompt
            assert "规划采用标记不代表用户已确认" in prompt
            assert '"planning_adopted": true' in prompt
            assert '"question_raw": "比较各地区订单金额"' in prompt
            assert '"public_context"' not in prompt
            assert "inputs始终为{evidence_id:完整CSV行字典列表}" in prompt
            assert "join.input" in prompt and "shift" in prompt
            self.before_request(prompt)
            self.last_completion = SimpleNamespace(input_tokens=10, output_tokens=5)
            return FetchAction(action="cannot_execute", reason="prompt contract verified")

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    result = worker.run({"analysis_id": aid, "task_id": "t1", "lease": leased["lease"]})
    assert result["status"] == "failed"


def test_worker_inherits_same_source_candidates_when_task_recall_misses(runtime, monkeypatch):
    import json

    from dataswarm.knowledge.engine.analysis import worker

    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    inherited = {"metric_key": "completed_sales", "revision_id": "r1",
                 "definition": {"expression": "SUM(amount)", "time_dimension": "orders.created_at"},
                 "bindings": [{"source_id": "src", "source_table": "orders"}]}
    with task_store.mutate(aid) as state:
        state["context"]["packs"]["metrics_candidates"] = [inherited, {
            **inherited, "metric_key": "foreign", "bindings": [{"source_id": "other"}]}]
    body = _plan(aid, execution_hint="delegate")

    class Provider(_WorkerProviderStub):
        output_budget = 8192
        timeout_s = 60

        def generate_typed(self, prompt, *_args, **_kwargs):
            wire = json.loads(prompt.split("\n任务与材料：", 1)[1].split("\n最近反馈：", 1)[0])
            candidates = wire["materials"]["packs"]["metrics_candidates"]
            candidate = next(m for m in candidates if m["metric_key"] == "completed_sales")
            assert candidate["definition"] == inherited["definition"]
            assert candidate["inherited_candidate"] is True
            assert not candidate.get("planning_adopted")
            assert all(m["metric_key"] != "foreign" for m in candidates)
            self.before_request(prompt)
            self.last_completion = SimpleNamespace(input_tokens=10, output_tokens=5)
            return FetchAction(action="cannot_execute", reason="inherited candidates verified")

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    worker.run(body)
    assert not task_store.get(aid)["context"]["packs"]["metrics_candidates"][0].get("inherited_candidate")


def test_inherited_candidate_does_not_override_fresh_task_revision():
    source = {"metric_key": "sales", "revision_id": "r1", "inherited_candidate": True}
    current = {"metric_key": "sales", "revision_id": "r2", "definition": {"unit": "USD"}}
    merged = fetch.merged_materials({"packs": {"metrics_candidates": [current]}},
                                   {"metrics_candidates": [source]})
    assert merged["packs"]["metrics_candidates"] == [current]
    assert "保留子召回版本" in merged["warnings"][0]


def test_parent_semantics_union_keeps_unselected_terms_and_same_source_rules():
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    spec = TaskSpec(task_id="summary", query_text="区域表现", purpose="compare", goal_ids=["g1"],
                    expected_output="comparison")
    packs = {"glossary": [{"term_id": "date-term", "name": "业务日期", "definition": "按确认日期归属"}],
             "knowledge_rules": [{"asset_id": "referenced", "revision": 1, "scope": {}},
                                 {"asset_id": "unrelated", "revision": 1, "scope": {}}]}
    public = fetch.relevant_public_context(
        {"context": {"packs": packs}}, spec.model_copy(update={"material_refs": ["referenced"]}))
    merged = fetch.merged_materials({"packs": {}}, public)["packs"]
    assert merged["glossary"][0]["term_id"] == "date-term"
    assert not merged["glossary"][0].get("planning_adopted")
    # 多源开放探索：知识按 material_refs 引用继承（不再有同源继承通道），未引用的不进任务材料
    assert [item["asset_id"] for item in merged["knowledge_rules"]] == ["referenced"]
    assert not packs["glossary"][0].get("inherited_candidate")


def test_parent_compute_missing_attempt_guidance_has_no_worker_dependency():
    from dataswarm.knowledge.engine.analysis import runtime_api

    with pytest.raises(ValueError, match="调用方为本次输入指定唯一ID"):
        runtime_api.handle("compute-results", {"analysis_id": "test", "proposal": {}})


def test_parent_shortcut_metric_remains_a_worker_candidate_without_explicit_selection():
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    metric = {"metric_key": "sales", "revision_id": "r1", "definition": {"unit": "USD"},
              "bindings": [{"source_id": "src"}]}
    spec = TaskSpec(task_id="summary", query_text="区域表现", purpose="compare", goal_ids=["g1"],
                    source_id="src", expected_output="comparison")
    public = fetch.relevant_public_context({"context": {"packs": {"metrics_selected": [metric]}}}, spec)
    projected = fetch.model_materials(fetch.merged_materials({"packs": {}}, public))["packs"]
    assert projected["metrics_selected"] == []
    assert projected["metrics_candidates"][0]["metric_key"] == "sales"
    assert projected["metrics_candidates"][0]["inherited_candidate"]
    assert not projected["metrics_candidates"][0].get("planning_adopted")


def test_inherited_candidate_does_not_duplicate_task_shortcut_selection():
    metric = {"metric_key": "sales", "revision_id": "r2"}
    projected = fetch.merged_materials({"packs": {"metrics_selected": [metric]}},
        {"metrics_candidates": [{"metric_key": "sales", "revision_id": "r1", "inherited_candidate": True}]})
    assert projected["packs"]["metrics_selected"] == [metric]
    assert projected["packs"]["metrics_candidates"] == []


def test_full_context_route_skips_task_recall_and_filters_by_source(runtime):
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    with task_store.mutate(aid) as state:
        state["context"].update(route="full_context", packs={
            "schema_tables": [{"source_id": "src", "table_id": "orders", "table": "orders", "columns": []},
                              {"source_id": "other", "table_id": "x", "table": "x", "columns": []}],
            "schema_outline": [{"source_id": "src", "table": "orders", "columns": ["amount"]},
                               {"source_id": "other", "table": "x", "columns": ["y"]}],
            "metrics_candidates": [
                {"metric_key": "gmv", "revision_id": "r1", "bindings": [{"source_id": "src"}]},
                {"metric_key": "ext", "revision_id": "r1", "bindings": [{"source_id": "other"}]}],
            "glossary": [{"term_id": "t1", "name": "活跃客户", "definition": "d"}]})
    recalls = len(runtime[1])
    fetch.submit_plan({"analysis_id": aid, "tasks": [
        {"task_id": "t1", "query_text": "按客户地区汇总订单金额", "purpose": "比较地区金额", "goal_ids": ["g1"],
         "source_id": "src", "expected_output": "region,total"}]})
    leased = fetch.dispatch({"analysis_id": aid})["tasks"][0]
    response = fetch.prepare({"analysis_id": aid, "task_id": "t1", "lease": leased["lease"],
                              "attempt_id": "fast-path"})
    # 小目录快速通道：零取数召回调用；多源开放探索——材料为全量公共语义（不再按任务源过滤）
    assert len(runtime[1]) == recalls
    packs = response["materials"]["packs"]
    assert [t["table"] for t in packs["schema_tables"]] == ["orders", "x"]
    assert [t["table"] for t in packs["schema_outline"]] == ["orders", "x"]
    assert [m["metric_key"] for m in packs["metrics_candidates"]] == ["gmv", "ext"]
    assert [t["term_id"] for t in packs["glossary"]] == ["t1"]
    assert any("full_context" in w for w in response["materials"]["warnings"])
    # 任务上下文保存的是过滤后的全量材料，路由标记可追溯
    saved = task_store.get(aid)["tasks"]["t1"]["context"]
    assert saved["route"] == "full_context"


def _seed_delivery_evidence(aid, tmp_path, *, metric_versions=None, task_id="t1"):
    import hashlib

    csv = tmp_path / "evidence.csv"
    csv.write_text("region,total\neast,30\n", encoding="utf-8")
    with task_store.mutate(aid) as state:
        state["tasks"][task_id].update(status="succeeded", result={
            "evidence_id": "e", "quality": "usable", "artifact": str(csv),
            "artifact_hash": hashlib.sha256(csv.read_bytes()).hexdigest(), "row_count": 1,
            "columns": ["region", "total"], "preview_rows": [{"region": "east", "total": 30}],
            "checks": [], "limitations": [], "metric_versions": metric_versions or {},
            "semantic_versions": {"snapshots": [{"source_id": "src", "snapshot_id": "s1"}]}})


@pytest.mark.parametrize("entry", ["finish", "render_report", "budget_report"])
def test_all_delivery_entries_exclude_revoked_evidence(runtime, monkeypatch, tmp_path, entry):
    from dataswarm.knowledge.engine.metrics import store
    from dataswarm.knowledge.engine.analysis.trace_view import summary

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path, metric_versions={"sales": "r1"})
    monkeypatch.setattr(store, "published_revision_of", lambda *_: SimpleNamespace(revision_id="r1"))
    finished = fetch.finish({"analysis_id": aid})
    assert finished["status"] == "completed"
    monkeypatch.setattr(store, "published_revision_of", lambda *_: None)
    monkeypatch.setattr("subprocess.run", lambda *_a, **_kw: pytest.fail("revoked evidence cannot reach renderer"))
    if entry == "render_report":
        with pytest.raises(ValueError, match="report_gate failed"):
            fetch.render_report(aid, {"sections": [{"evidence_refs": ["e"]}]})
    elif entry == "budget_report":
        report = fetch.budget_report(aid, "model_tokens_exhausted")
        assert report["evidence"] == [] and not report.get("html_path")
    else:
        assert fetch.finish({"analysis_id": aid})["evidence"] == []
    state = task_store.get(aid)
    assert state["status"] == "failed"
    assert state["tasks"]["t1"]["result"]["quality"] == "stale"
    assert state["report"]["missing_goals"] == ["g1"]
    assert state["report"]["unfinished_tasks"] == ["t1"]
    assert state["report"]["evidence"] == []
    assert summary(state)["completed_tasks"] == 0
    assert state["usage"]["sql"] == state["usage"]["model_calls"] == 0
    assert fetch.finish({"analysis_id": aid})["evidence"] == []


def test_budget_delivery_keeps_valid_results_when_another_result_is_stale(runtime, monkeypatch, tmp_path):
    from copy import deepcopy
    from dataswarm.knowledge.engine.metrics import store

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path, metric_versions={"sales": "r1"})
    with task_store.mutate(aid) as state:
        second = deepcopy(state["tasks"]["t1"])
        second["spec"].update(task_id="t2", purpose="有效地区比较")
        second["result"].update(evidence_id="valid", metric_versions={})
        state["tasks"]["t2"] = second
    monkeypatch.setattr(store, "published_revision_of", lambda *_: None)
    captured = []
    monkeypatch.setattr(fetch, "render_report", lambda _aid, spec: captured.append(spec) or {"status": "partial"})
    assert fetch.budget_report(aid, "model_tokens_exhausted")["phase"] == "closing"
    assert captured == []
    state = task_store.get(aid)
    from dataswarm.knowledge.engine.analysis.evidence import available

    assert state["status"] == "running" and state["report"] is None
    assert set(available(state)) == {"valid"}


def test_revocation_during_render_does_not_publish_artifact_paths(runtime, monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.metrics import store

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path, metric_versions={"sales": "r1"})
    current = ["r1"]
    monkeypatch.setattr(store, "published_revision_of", lambda *_: SimpleNamespace(revision_id=current[0]))
    fetch.finish({"analysis_id": aid})
    monkeypatch.setattr(fetch, "get_user_workspace_dir", lambda: tmp_path)

    def render(command, **_kwargs):
        if "render" in command:
            Path(command[command.index("--html") + 1]).write_text("<!doctype html><html></html>", encoding="utf-8")
            Path(command[command.index("--md") + 1]).write_text("# evidence", encoding="utf-8")
            current[0] = "r2"
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("subprocess.run", render)
    with pytest.raises(ValueError, match="changed during report rendering"):
        fetch.render_report(
            aid, {"sections": [{"evidence_refs": ["e"], "chart": {"type": "bar", "x": "region", "y": "total"}}]}
        )
    state = task_store.get(aid)
    assert not state["report"].get("html_path")
    assert state["tasks"]["t1"]["result"]["quality"] == "stale"


def test_revocation_after_render_prevents_delivery(runtime, monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.metrics import store

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path, metric_versions={"sales": "r1"})
    monkeypatch.setattr(store, "published_revision_of", lambda *_: SimpleNamespace(revision_id="r1"))
    fetch.finish({"analysis_id": aid})
    with task_store.mutate(aid) as state:
        state["report"].update(html_path="old.html", md_path="old.md", validation="passed", delivery_status="rendered")
    monkeypatch.setattr(store, "published_revision_of", lambda *_: None)
    with pytest.raises(ValueError, match="changed before delivery"):
        fetch.check_delivery_versions(aid)
    assert not task_store.get(aid)["report"].get("html_path")
    assert task_store.get(aid)["report"]["evidence"] == []


def test_result_and_material_contracts_reject_invalid_shapes():
    from dataswarm.knowledge.engine.analysis.contracts import MaterialPack, TaskResult

    with pytest.raises(ValidationError):
        MaterialPack.model_validate({"route": "unknown_route", "invented": True})
    with pytest.raises(ValidationError):
        TaskResult.model_validate({"quality": "pass", "row_count": -1})


def test_invalidated_view_cannot_remain_answered_after_live_version_check(monkeypatch):
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate
    from dataswarm.knowledge.engine.metrics import store

    state = {"workspace_id": "ws", "analysis_id": "a", "intent": {"goals": ["total"]},
        "perspectives": {"p": {"perspective_id": "p", "question": "规模", "required": True}},
        "tasks": {"t": {"status": "succeeded", "spec": {"task_id": "t", "required": True,
            "goal_ids": ["g1"], "perspective_ids": ["p"]}, "result": {"evidence_id": "e",
            "quality": "usable", "metric_versions": {"sales": "r1"}}}}}
    monkeypatch.setattr(store, "published_revision_of", lambda *_: None)
    gate = report_gate({"analysis_id": "a", "sections": [{"conclusion": "增长", "perspective_ids": ["p"],
        "evidence_refs": ["e"]}]}, state, verify_versions=True)
    assert gate["perspectives"]["missing_required"] == ["p"]
    assert gate["perspectives"]["answered"] == 0


def test_stale_dependency_cannot_start_a_followup_task(runtime):
    from copy import deepcopy

    aid = _start()
    _plan(aid)
    with task_store.mutate(aid) as state:
        first = state["tasks"]["t1"]
        first.update(status="succeeded", result={"quality": "stale", "evidence_id": "old"})
        child = deepcopy(first)
        child.update(status="planned", result={}, lease="")
        child["spec"].update(task_id="child", depends_on=["t1"])
        state["tasks"]["child"] = child
    assert fetch.dispatch({"analysis_id": aid})["tasks"] == []
    assert task_store.get(aid)["tasks"]["child"]["status"] == "cancelled"


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    from dataswarm.skill_runtime import ensure_product_skills

    ensure_product_skills(tmp_path)
    meta = tmp_path / "meta.db"
    ctx = SimpleNamespace(workspace_id="ws", metadata_db_ref=f"sqlite://{meta}", business_db_ref="duckdb://test")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: ctx)
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: ctx)
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(Path(__file__).resolve().parents[3] / "deploy/schema"))
    monkeypatch.setattr(fetch, "_artifact_dir", lambda aid, tid: _folder(tmp_path / aid / tid))
    material = {"route": "full_recall", "semantic_versions": {"snapshots": [{"source_id": "src", "snapshot_id": "s1"}]},
                "packs": {"schema_tables": [{"source_id": "src", "table_id": "orders", "table": "orders",
                                                 "columns": []}]}, "scope": {}}
    calls = []

    def context(question, **kwargs):
        calls.append((question, kwargs))
        return material

    monkeypatch.setattr(fetch.service, "build_context", context)
    monkeypatch.setattr(fetch, "_versions_current", lambda *_: True)
    from dataswarm.knowledge.engine.semantic import repository

    monkeypatch.setattr(repository, "latest_published_snapshot", lambda *_: SimpleNamespace(snapshot_id="s1", tables=[]))
    from dataswarm.knowledge.engine.datasource import store as source_store

    row = {"source_id": "src", "workspace_id": "ws", "source_type": "csv", "enabled": True,
           "db_ref": "duckdb://test", "config": {"location": "test"}}
    monkeypatch.setattr(source_store, "list_sources_readonly", lambda workspace_id=None: [row])
    monkeypatch.setattr(source_store, "find_local_source", lambda source_id, workspace_id=None:
                        row if source_id == "src" and workspace_id == "ws" else None)
    return ctx, calls


def _folder(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


def _start(limits=None):
    return _historical_start({"intent": {"question_raw": "比较各地区订单金额", "question_std": "比较各地区订单金额",
                                   "intent": "analysis", "goals": ["地区金额"]},
                        "limits": {"max_concurrent": 1, **(limits or {})}})["analysis_id"]


def _plan(aid, **changes):
    task = {"task_id": "t1", "query_text": "按客户地区汇总订单金额", "purpose": "比较地区金额", "goal_ids": ["g1"],
            "source_id": "src", "expected_output": "region,total", **changes}
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    fetch.submit_plan({"analysis_id": aid, "tasks": [task]})
    leased = fetch.dispatch({"analysis_id": aid})["tasks"][0]
    return {"analysis_id": aid, "task_id": "t1", "lease": leased["lease"]}


def test_compute_contract_can_be_read_before_prepare_without_sql_or_task_rounds(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import algorithm_tools

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    aid = _start({"max_task_rounds": 1})
    body = _plan(aid)
    request = {**body, "attempt_id": "formula-doc", "proposal": {
        "action": "describe_compute", "algorithm": "formula_breakdown"}}
    first = fetch.step(request)
    assert first["status"] == "computation_described" and not first["reused"]
    assert "每个期间须恰好一行" in first["computation_doc"]["documentation"]
    assert fetch.step(request) == first
    before = task_store.get(aid)
    monkeypatch.setattr(algorithm_tools, "describe", lambda _: pytest.fail("reuse the task's loaded contract"))
    repeated = fetch.step({**request, "attempt_id": "formula-doc-again"})
    assert repeated["reused"] and repeated["computation_doc"] == first["computation_doc"]
    state = task_store.get(aid)
    assert state["tasks"]["t1"]["context"] is None
    assert state["tasks"]["t1"]["rounds"] == 0
    assert state["usage"]["sql"] == state["usage"]["query_attempts"] == 0
    assert state["usage"]["tools"] == before["usage"]["tools"] + 1
    assert state["tasks"]["t1"]["computation_docs"]["formula_breakdown"] == first["computation_doc"]
    with pytest.raises(budget.BudgetExceeded):
        fetch.step({**request, "lease": "wrong", "attempt_id": "wrong-lease"})
    with pytest.raises(ValidationError, match="execution fields"):
        FetchAction(action="describe_compute", algorithm="table_ops", sql="SELECT 1")


def test_compute_contract_is_available_during_closing_without_reopening_exploration(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import algorithm_tools, lifecycle

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    aid = _start()
    body = _plan(aid)
    with task_store.mutate(aid) as state:
        lifecycle.transition(state, "sql_exhausted")
    response = fetch.step({**body, "attempt_id": "helper-doc", "proposal": {
        "action": "describe_compute", "algorithm": "distribution"}})
    assert response["status"] == "computation_described"
    assert "top_share" in response["computation_doc"]["documentation"]
    state = task_store.get(aid)
    assert state["phase"] == "closing" and state["tasks"]["t1"]["rounds"] == 0
    assert state["usage"]["sql"] == 0


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_worker_loads_computation_docs_at_tail_and_keeps_them_after_resume(runtime, monkeypatch, protocol):
    import json
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis import worker, algorithm_tools
    from dataswarm.knowledge.engine.knowledge.extraction_llm import ExtractionLLMProvider

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    aid = _start()
    body = _plan(aid)
    wires = []
    actions = [FetchAction(action="describe_compute", algorithm="formula_breakdown"),
               FetchAction(action="request_evidence", tool="list_tables", missing="确认来源"),
               FetchAction(action="cannot_execute", reason="当前缺少可用数据")]

    def create(**kwargs):
        wires.append(deepcopy(kwargs))
        value = actions[len(wires) - 1].model_dump_json()
        if protocol == "openai":
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=value), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20))
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=value)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20))

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                             messages=SimpleNamespace(create=create))
    monkeypatch.setattr(worker, "build_default_provider", lambda: ExtractionLLMProvider(
        model="test", api_key="test", api_base="http://unused", protocol=protocol, client=client))
    original_step = fetch.step

    def step(request):
        if request.get("proposal", {}).get("action") == "request_evidence":
            with task_store.mutate(aid) as state:
                state["tasks"]["t1"]["status"] = "interrupted"
            return {"status": "interrupted", "reason": "delivery_checkpoint"}
        return original_step(request)

    monkeypatch.setattr(fetch, "step", step)
    assert worker.run(body)["status"] == "interrupted"
    assert worker.run(body)["status"] == "failed"
    prefixes = [wire["system"] if protocol == "anthropic" else wire["messages"][0]["content"] for wire in wires]
    assert len(wires) == 3 and len(set(prefixes)) == 1
    assert "baseline_period" not in prefixes[0]
    first = next(m for m in wires[0]["messages"] if m["content"].startswith("任务与材料：\n"))
    data = json.loads(first["content"].split("任务与材料：\n", 1)[1])
    assert list(data)[-2:] == ["remaining_seconds_for_fetch", "analysis_resources"]
    assert not data["computation_docs"]
    for index, wire in enumerate(wires):
        assert first in wire["messages"]
        assert sum(m["content"].startswith("任务与材料：\n") for m in wire["messages"]) == 1
        if index > 0:
            assert wire["messages"][:len(wires[index - 1]["messages"])] == wires[index - 1]["messages"]
            docs = [m for m in wire["messages"] if "baseline_period" in m["content"]]
            assert len(docs) == 1
            assert json.loads(docs[0]["content"])["action_feedback"]["computation_doc"]["algorithm"] == "formula_breakdown"
    assert task_store.get(aid)["usage"]["sql"] == 0


def test_business_brief_requires_explicit_source_and_preserves_deliverable(runtime):
    from dataswarm.knowledge.engine.analysis.contracts import TaskBrief

    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    brief = TaskBrief(task_id="t1", query_text="核实地区差异", purpose="比较", goal_ids=["g1"],
                      constraints=["排除取消订单"], expected_output="各地区金额及数据缺口")
    # 多源开放探索（2026-11-28）：任务不再要求/校验 source_id
    fetch.submit_plan({"analysis_id": aid, "tasks": [brief.model_dump()]})
    task = task_store.get(aid)["tasks"]["t1"]
    assert task["spec"]["constraints"] == ["排除取消订单"]
    # Different required deliveries must not collapse merely because query text matches.
    fetch.submit_plan({"analysis_id": aid, "tasks": [{**brief.model_dump(), "task_id": "t2",
                       "expected_output": "各地区订单数及数据缺口"}]})
    assert len(task_store.get(aid)["tasks"]) == 2
    with task_store.mutate(aid) as state:
        state["context"]["semantic_versions"]["snapshots"].append({"source_id": "other", "snapshot_id": "s2"})
    # 存量口径字段读入不再触发校验错误
    fetch.submit_plan({"analysis_id": aid, "tasks": [{**brief.model_dump(), "task_id": "t3",
                       "source_id": "legacy-src"}]})


def _query_runtime(monkeypatch):
    """Keep lifecycle and result checks real while isolating the business connector."""
    from dataswarm.knowledge.engine.analysis import checks, source

    monkeypatch.setattr(source, "source_type_of", lambda *_: "duckdb")
    monkeypatch.setattr(checks, "check_request", lambda *_: {"checks": []})
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda request: {
        "ok": True, "columns": ["region", "total"], "row_count": 1,
        "rows": [["east", 30 if "SUM" in request.get("sql", "") else 3]], "truncated": False})


def test_existing_algorithm_returns_real_computation_evidence_without_generated_code(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT month,amount FROM orders",
        {"columns": ["month", "amount"], "rows": [["2017-07-01", 100], ["2017-08-01", 125],
         ["2017-09-01", 150]], "row_count": 3}, "usable")["result"]
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda *_: pytest.fail("algorithm must reuse CSV"))
    response = fetch.step({**body, "attempt_id": "trend", "proposal": {"action": "compute",
        "algorithm": "trend_profile", "params": {"time_field": "month", "metric_field": "amount"},
        "evidence_refs": [record["evidence_id"]], "reason": "分析已取得月度走势"}})
    assert response["status"] == "computation_succeeded"
    outputs = {r["computation"]["output_name"]: r for r in response["results"]}
    assert outputs["series"]["row_count"] == 3
    summary = {r["metric"]: r["value"] for r in outputs["summary"]["preview_rows"]}
    assert summary["net_change_pct"] == 50
    assert all(r["input_evidence_refs"] == [record["evidence_id"]] for r in outputs.values())


def test_parent_computes_completed_task_results_without_reopening_and_replays(runtime, monkeypatch):
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis import algorithm_tools, evidence, runtime_api
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT region,total FROM orders",
        {"columns": ["region", "total"], "rows": [["001", 2], ["002", 10]], "row_count": 2}, "usable")["result"]
    fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task", "reason": "结果完整",
               "evidence_refs": [record["evidence_id"]]}})
    before = deepcopy(task_store.get(aid)["tasks"])
    payload = {"analysis_id": aid, "attempt_id": "parent-sum", "proposal": {"action": "compute",
        "algorithm": "table_ops", "reason": "汇总已有结果", "evidence_refs": [record["evidence_id"]],
        "params": {"steps": [{"op": "cast", "column": "total", "type": "number"},
            {"op": "aggregate", "measures": [{"column": "total", "function": "sum", "as": "sum"}]}]}}}
    result = runtime_api.handle("compute-results", payload)
    assert result["status"] == "computation_succeeded", result
    assert result["results"][0]["preview_rows"] == [{"sum": 12}]
    state = task_store.get(aid)
    assert state["tasks"] == before and len(state["computations"]) == 1
    assert state["usage"]["sql"] == 0
    assert runtime_api.handle("compute-results", payload) == result
    assert len(task_store.get(aid)["computations"]) == 1
    ref = result["results"][0]["evidence_id"]
    assert ref in evidence.available(state)
    report = {"analysis_id": aid, "sections": [{"title": "汇总", "conclusion": "合计12", "evidence_refs": [ref]}]}
    assert report_gate(report, state)["ok"]
    from dataswarm.knowledge.engine.analysis.trace_view import detail

    trace = detail(state)
    assert trace["task_count"] == 1 and result["computation_id"] in trace["computations"]
    assert (runtime_api.handle("compute-results", {**payload, "attempt_id": "invalid-input", "proposal": {
        **payload["proposal"], "params": {"steps": [{"op": "cast", "column": "missing", "type": "number"}]}}})
        ["status"] == "revise_computation")
    assert task_store.get(aid)["attempts"]["invalid-input"]["status"] == "completed"
    with pytest.raises(ValueError, match="different action payload"):
        runtime_api.handle("compute-results", {**payload, "proposal": {**payload["proposal"], "reason": "changed"}})
    # Source invalidation must propagate to the parent output and report.
    Path(record["artifact"]).write_text("changed", encoding="utf-8")
    assert evidence.refresh(aid)
    assert ref not in evidence.available(task_store.get(aid))


def test_parent_join_registers_both_inputs_and_invalidates_on_secondary_change(runtime, monkeypatch):
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis import algorithm_tools, evidence, runtime_api
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    records = [fetch._complete({**body, "attempt_id": name}, spec, "SELECT region FROM orders",
        {"columns": ["region", column], "rows": [["001", value]], "row_count": 1}, "usable")["result"]
        for name, column, value in [("amounts", "amount", 12), ("counts", "count", 3)]]
    refs = [r["evidence_id"] for r in records]
    fetch.step({**body, "attempt_id": "done", "proposal": {
        "action": "complete_task", "reason": "必要事实已取得", "evidence_refs": refs}})
    before = deepcopy(task_store.get(aid)["tasks"])
    payload = {"analysis_id": aid, "attempt_id": "parent-join", "proposal": {
        "action": "compute", "algorithm": "table_ops", "reason": "关联已有同粒度结果", "evidence_refs": refs,
        "params": {"input_evidence_ref": refs[0], "steps": [
            {"op": "join", "input": refs[1], "on": ["region"], "validate": "one_to_one"}]}}}
    result = runtime_api.handle("compute-results", payload)
    assert result["status"] == "computation_succeeded", result
    output = result["results"][0]
    assert output["preview_rows"] == [{"region": "001", "amount": "12", "count": "3"}]
    assert output["input_evidence_refs"] == refs
    assert set(output["computation"]["input_hashes"]) == set(refs)
    assert task_store.get(aid)["tasks"] == before and task_store.get(aid)["usage"]["sql"] == 0
    assert runtime_api.handle("compute-results", payload) == result
    Path(records[1]["artifact"]).write_text("changed", encoding="utf-8")
    assert evidence.refresh(aid)
    assert output["evidence_id"] not in evidence.available(task_store.get(aid))


def test_parent_join_across_sources_invalidates_on_secondary_readdress(runtime, monkeypatch):
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis import algorithm_tools, evidence, runtime_api
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
    from dataswarm.knowledge.engine.datasource import store as source_store

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    generations = {"src": 1, "other": 1}
    monkeypatch.setattr(source_store, "find_local_source", lambda source_id, workspace_id=None:
                        {"source_id": source_id, "enabled": True,
                         "binding_generation": generations[source_id]} if source_id in generations else None)
    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    first = fetch._complete({**body, "attempt_id": "amounts"}, spec, "SELECT region,amount FROM orders",
        {"columns": ["region", "amount"], "rows": [["001", 12]], "row_count": 1}, "usable")["result"]
    second = fetch._complete({**body, "attempt_id": "counts"}, spec, "SELECT region,count FROM orders",
        {"columns": ["region", "count"], "rows": [["001", 3]], "row_count": 1}, "usable")["result"]
    with task_store.mutate(aid) as state:
        other = deepcopy(state["tasks"]["t1"])
        other["spec"]["task_id"] = "t2"
        other["spec"]["source_id"] = "other"
        other["results"] = [{**second, "semantic_versions": {"snapshots": []},
                             "source_bindings": [{"source_id": "other", "binding_generation": 1}]}]
        other["result"] = other["results"][0]
        state["tasks"]["t1"]["results"] = [first]
        state["tasks"]["t1"]["result"] = first
        state["tasks"]["t2"] = other
    refs = [first["evidence_id"], second["evidence_id"]]
    result = runtime_api.handle("compute-results", {"analysis_id": aid, "attempt_id": "cross-source",
        "proposal": {"action": "compute", "algorithm": "table_ops", "reason": "跨源关联", "evidence_refs": refs,
            "params": {"input_evidence_ref": refs[0], "steps": [
                {"op": "join", "input": refs[1], "on": ["region"], "validate": "one_to_one"}]}}})
    assert result["status"] == "computation_succeeded", result
    output = result["results"][0]
    assert output["preview_rows"] == [{"region": "001", "amount": "12", "count": "3"}]
    assert output["input_sources"] == [{"evidence_id": refs[0], "source_id": "src"},
                                       {"evidence_id": refs[1], "source_id": "other"}]
    assert {item["source_id"] for item in output["source_bindings"]} == {"src", "other"}
    generations["other"] = 2
    assert evidence.refresh(aid)
    assert output["evidence_id"] not in evidence.available(task_store.get(aid))


def test_parent_computation_can_be_rendered_from_its_own_evidence(runtime, monkeypatch, tmp_path):
    import json
    import subprocess
    import sys
    from dataswarm.knowledge.engine.analysis import algorithm_tools, runtime_api
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    root = Path(__file__).resolve().parents[3]
    monkeypatch.setattr(algorithm_tools, "directory", lambda: root / "dataswarm/skills/data-insight")
    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT region,total FROM orders",
        {"columns": ["region", "total"], "rows": [["east", 2], ["west", 10]], "row_count": 2}, "usable")["result"]
    fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task", "reason": "已完成",
               "evidence_refs": [record["evidence_id"]]}})
    output = runtime_api.handle("compute-results", {"analysis_id": aid, "attempt_id": "render-calc",
        "proposal": {"action": "compute", "reason": "按已有总量排序", "algorithm": "table_ops",
            "evidence_refs": [record["evidence_id"]], "params": {"steps": [
                {"op": "cast", "column": "total", "type": "number"},
                {"op": "sort", "order_by": [{"column": "total", "direction": "desc"}]}]}}})
    ref = output["results"][0]["evidence_id"]
    report = {"analysis_id": aid, "title": "地区比较", "sections": [{"title": "比较",
        "conclusion": "西部较高", "evidence_refs": [ref], "chart": {"type": "bar", "x": "region", "y": "total"}}]}
    finished = fetch.finish({"analysis_id": aid, "report_spec": report})
    report.update(report_type="analysis", manifest_path=finished["manifest_path"])
    folder = Path(finished["manifest_path"]).parent
    path = folder / "input.json"
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    script = root / "dataswarm/skills/dw-report/scripts/dw_report.py"
    process = subprocess.run([sys.executable, str(script), "render", "--spec", str(path),
        "--html", str(folder / "parent-report.html")], capture_output=True, text=True, encoding="utf-8")
    assert process.returncode == 0, process.stdout + process.stderr
    assert (folder / "parent-report.html").is_file()
    with pytest.raises(ValueError, match="analysis_finished"):
        runtime_api.handle("compute-results", {"analysis_id": aid, "attempt_id": "after-finish",
            "proposal": {"action": "compute", "reason": "不能重开", "algorithm": "table_ops",
                "evidence_refs": [ref], "params": {"steps": [{"op": "limit", "n": 1}]}}})


def test_worker_table_operations_register_multiple_outputs_and_allow_parent_closing(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import algorithm_tools, runtime_api
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT region,total FROM orders",
        {"columns": ["region", "total"], "rows": [["001", 2], ["002", 10]], "row_count": 2}, "usable")["result"]
    proposal = {"action": "compute", "algorithm": "table_ops", "reason": "排序并选取第一名",
        "evidence_refs": [record["evidence_id"]], "params": {"steps": [
            {"op": "cast", "column": "total", "type": "number"},
            {"op": "sort", "order_by": [{"column": "total", "direction": "desc"}], "emit": "all"},
            {"op": "limit", "n": 1, "emit": "top"}]}}
    result = fetch.step({**body, "attempt_id": "worker-calc", "proposal": proposal})
    assert result["status"] == "computation_succeeded", result
    assert len(result["results"]) == 2
    assert result["results"][1]["preview_rows"][0] == {"region": "002", "total": 10}
    with task_store.mutate(aid) as state:
        state["phase"] = "closing"
        state["deadline"] = 0
    result = runtime_api.handle("compute-results", {"analysis_id": aid, "attempt_id": "closing-calc", "proposal": proposal})
    assert result["status"] == "computation_succeeded", result
    assert task_store.get(aid)["usage"]["sql"] == 0


def test_optional_work_does_not_delay_core_delivery_but_can_be_explicitly_dispatched(runtime):
    aid = _start({"max_concurrent": 3})
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    base = {"purpose": "比较", "goal_ids": ["g1"], "source_id": "src", "expected_output": "金额"}
    fetch.submit_plan({"analysis_id": aid, "tasks": [
        {**base, "task_id": "core", "query_text": "核心金额"},
        {**base, "task_id": "optional", "query_text": "可选历史探索", "required": False}]})
    selected = fetch.dispatch({"analysis_id": aid})["tasks"]
    assert [t["task"]["task_id"] for t in selected] == ["core"]
    assert task_store.get(aid)["tasks"]["optional"]["status"] == "planned"
    assert fetch.dispatch({"analysis_id": aid}, include_optional=True)["tasks"] == []
    with task_store.mutate(aid) as state:
        state["tasks"]["core"].update(status="succeeded", result={"evidence_id": "core-result", "quality": "usable"})
    from dataswarm.knowledge.engine.analysis.planning_stage import review

    assert fetch.dispatch({"analysis_id": aid}, include_optional=True)["tasks"] == []
    review({"analysis_id": aid, "core_review": {"task_ids": ["core"], "answer": {
        "summary": "核心金额已取得", "evidence_refs": ["core-result"]}}})
    assert fetch.dispatch({"analysis_id": aid}, include_optional=True)["tasks"][0]["task"]["task_id"] == "optional"


def test_optional_producer_required_by_core_task_is_still_dispatched(runtime):
    aid = _start({"max_concurrent": 3})
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    base = {"purpose": "比较", "goal_ids": ["g1"], "source_id": "src", "expected_output": "金额"}
    fetch.submit_plan({"analysis_id": aid, "tasks": [
        {**base, "task_id": "producer", "query_text": "公共基线", "required": False},
        {**base, "task_id": "core", "query_text": "解释差异", "depends_on": ["producer"]}]})
    assert [t["task"]["task_id"] for t in fetch.dispatch({"analysis_id": aid})["tasks"]] == ["producer"]


def test_failed_custom_computation_keeps_source_for_local_repair(runtime):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT n",
        {"columns": ["n"], "rows": [[1]], "row_count": 1}, "usable")["result"]
    code = "output = missing_variable"
    response = fetch.step({**body, "attempt_id": "bad", "proposal": {"action": "compute", "code": code,
        "reason": "计算", "evidence_refs": [record["evidence_id"]]}})
    assert response["status"] == "revise_computation"
    assert task_store.get(aid)["tasks"]["t1"]["pending_computation"]["code"] == code


def test_public_structure_is_not_lost_after_task_recall_miss():
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
    spec = TaskSpec(task_id="t", query_text="金额", purpose="比较", goal_ids=["g1"], source_id="s", expected_output="结果")
    state = {"context": {"packs": {"schema_tables": [{"source_id": "s", "table": "sales", "columns": [{"name": "amount"}]}],
            "schema_outline": [{"source_id": "s", "table": "sales", "columns": ["amount"]}]}}}
    result = fetch.merged_materials({"packs": {"schema_tables": []}}, fetch.relevant_public_context(state, spec))
    assert result["packs"]["schema_tables"][0]["table"] == "sales"
    assert result["packs"]["schema_outline"][0]["columns"] == ["amount"]


def test_report_time_reserve_stops_fetch_but_allows_parent_synthesis(runtime, monkeypatch):
    import time
    from dataswarm.knowledge.engine.analysis import worker

    aid = _start()
    body = _plan(aid)
    with task_store.mutate(aid) as state:
        state["deadline"] = time.time() + budget.delivery_reserve(state) - 1
    monkeypatch.setattr(worker, "build_default_provider", lambda: pytest.fail("fetch checkpoint must not call model"))
    assert worker.run(body)["reason"] == "delivery_checkpoint"
    assert task_store.get(aid)["tasks"]["t1"]["status"] == "interrupted"
    ticket = budget.model_ticket(aid, "write explanation", 100, delivery=True)
    budget.settle(aid, ticket, {"status": "completed"}, 100)


def test_budget_stop_preserves_business_findings_for_normal_report_instead_of_stitching(runtime, monkeypatch):
    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    record = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,SUM(amount) total FROM orders GROUP BY region"}})["result"]
    response = fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "已回答地区金额", "evidence_refs": [record["evidence_id"]], "findings": [
            {"text": "东部金额为30，是现有数据的主要贡献地区。", "kind": "interpretation", "evidence_refs": [record["evidence_id"]]}]}})
    assert response["status"] == "completed"
    captured = []
    monkeypatch.setattr(fetch, "render_report", lambda aid, spec: captured.append(spec) or spec)
    result = fetch.budget_report(aid, "model_calls_exhausted")
    assert result["phase"] == "closing" and captured == []
    state = task_store.get(aid)
    assert state["report"] is None and state["status"] == "running"
    assert state["tasks"]["t1"]["completion"]["summary"] == "已回答地区金额"
    assert state["tasks"]["t1"]["findings"][0]["text"] == "东部金额为30，是现有数据的主要贡献地区。"


@pytest.mark.parametrize("shared", [False, True])
def test_physical_sql_limit_applies_to_parallel_reads_and_retries(runtime, shared):
    from contextlib import nullcontext

    aid = _start({"max_sql": 1})
    with task_store.mutate(aid) as state:
        state.pop("sql_budget_scope", None)  # Historical global SQL contract.

    def attempt(index):
        key = f"physical-{index}"
        budget.reserve(aid, key, model_tokens=1, delivery=True)
        try:
            with budget.action_scope(aid, key):
                with budget.shared_query_scope(aid, f"q{index}") if shared else nullcontext():
                    budget.consume_sql()
            return True
        except budget.BudgetExceeded as exc:
            assert str(exc) == "sql_exhausted"
            return False

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sum(pool.map(attempt, range(3))) == 1
    state = task_store.get(aid)
    assert state["usage"]["sql"] == 1
    budget.reserve(aid, "schema")
    with budget.action_scope(aid, "schema"):
        budget.consume_sql(metadata=True)
    assert task_store.get(aid)["usage"]["schema_sql"] == 1


def test_partial_report_groups_findings_and_keeps_visuals():
    from dataswarm.knowledge.engine.analysis.partial_report import sections

    record = {"evidence_id": "e", "columns": ["month", "revenue"], "row_count": 2,
              "preview_rows": [{"month": "2017-07", "revenue": 10}, {"month": "2017-08", "revenue": 12}]}
    state = {"tasks": {"t": {"status": "interrupted", "spec": {"task_id": "t", "purpose": "回答营收变化"},
        "results": [record], "findings": [
            {"text": "营收增加20%", "evidence_refs": ["e"], "kind": "fact"},
            {"text": "增长原因尚未验证", "evidence_refs": ["e"], "kind": "interpretation"}]}}}
    report = sections(state)
    assert len(report) == 1 and report[0]["title"] == "营收变化"
    assert report[0]["conclusion"] == "营收增加20%"
    assert report[0]["narrative"] == ["增长原因尚未验证"]
    assert report[0]["chart"] == {"type": "line", "x": "month", "y": "revenue"}
    assert report[0]["data_evidence_ref"] == "e"


def test_partial_report_never_discards_same_columns_with_different_conditions():
    from dataswarm.knowledge.engine.analysis.partial_report import sections

    records = [{"evidence_id": ref, "artifact_hash": ref, "columns": ["region", "amount"],
                "preview_rows": [{"region": "east", "amount": value}]} for ref, value in [("july", 10), ("august", 12)]]
    state = {"tasks": {"t": {"status": "interrupted", "spec": {"task_id": "t", "purpose": "月份比较"},
                             "results": records}}}
    report = sections(state)
    assert len(report) == 1 and set(report[0]["evidence_refs"]) == {"july", "august"}
    assert report[0]["table"]["rows"] == [{"region": "east", "amount": 12}]
    assert report[0]["supporting_tables"][0]["rows"] == [{"region": "east", "amount": 10}]


def test_fallback_uses_explicit_time_measure_binding_but_never_plots_mixed_grains():
    from dataswarm.knowledge.engine.analysis.partial_report import _visual

    record = {"evidence_id": "monthly", "columns": ["month", "orders", "revenue"], "preview_rows": [
        {"month": "2025-01", "orders": 2, "revenue": 10}, {"month": "2025-02", "orders": 3, "revenue": 20}]}
    assert "chart" not in _visual(record)
    assert _visual(record, {"period": "month", "revenue": "revenue"})["chart"] == {
        "type": "line", "x": "month", "y": "revenue"}
    record["preview_rows"].append({"month": "2025Q1", "orders": 5, "revenue": 30})
    assert "chart" not in _visual(record, {"period": "month", "revenue": "revenue"})


def test_compute_uses_full_csv_and_registers_multiple_reportable_artifacts(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import result_tools
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    baseline = fetch._complete({**body, "attempt_id": "baseline"}, spec, "SELECT amount FROM orders",
        {"columns": ["amount"], "rows": [[i] for i in range(1, 31)], "row_count": 30}, "usable")["result"]
    assert len(baseline["preview_rows"]) == 20
    _query_runtime(monkeypatch)
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda *_: pytest.fail("calculation must not query the database"))
    request = {**body, "attempt_id": "compute", "proposal": {
        "action": "compute", "evidence_refs": [baseline["evidence_id"]], "reason": "合计和自选算法",
        "params": {"scale": 2}, "code": """
import statistics
rows = next(iter(inputs.values()))
output = {
    'sum': helpers['aggregate'](rows, [], {'total': ('amount', 'sum')}),
    'custom': {'columns': ['scaled_median'], 'rows': [[statistics.median(float(r['amount']) for r in rows) * params['scale']]]},
}
"""}}
    first = fetch.step(request)
    assert first["status"] == "computation_succeeded"
    assert fetch.step(request) == first
    assert len(task_store.get(aid)["tasks"]["t1"]["results"]) == 3
    total, custom = first["results"]
    assert total["preview_rows"] == [{"total": 465.0}]
    assert custom["preview_rows"] == [{"scaled_median": 31.0}]
    assert total["kind"] == "computation" and total["sql"] == "" and not total["authoritative"]
    assert total["input_evidence_refs"] == [baseline["evidence_id"]]
    assert Path(total["computation"]["script"]).is_file()
    assert total["computation"]["input_hashes"][baseline["evidence_id"]] == baseline["artifact_hash"]
    assert "computation" not in result_tools.model_record(total)
    assert result_tools.model_record(total)["input_evidence_refs"] == [baseline["evidence_id"]]
    assert result_tools.load_inputs(task_store.get(aid), "src", [total["evidence_id"]])[0]["rows"] == [{"total": "465.0"}]
    fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "计算完成", "evidence_refs": [total["evidence_id"], custom["evidence_id"]]}})
    report = {"analysis_id": aid, "sections": [{"title": "Total", "conclusion": "Total is 465",
        "evidence_refs": [total["evidence_id"]], "chart": {"type": "bar", "x": "total", "y": "total"}}]}
    assert report_gate(report, task_store.get(aid))["ok"]
    assert task_store.get(aid)["usage"]["sql"] == 0
    from dataswarm.knowledge.engine.analysis import evidence

    Path(baseline["artifact"]).write_text("amount\n999\n", encoding="utf-8")
    assert evidence.refresh(aid)
    state = task_store.get(aid)
    assert state["tasks"]["t1"]["results"][1]["quality"] == "stale"
    assert not report_gate(report, state)["ok"]


def test_worker_reuses_sibling_evidence_without_declared_dependency(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker, evidence

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    original = fetch.step({**body, "attempt_id": "query", "proposal": {"action": "propose_query",
        "sql": "SELECT region,SUM(amount) total FROM orders GROUP BY region"}})["result"]
    fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "地区金额已确认", "evidence_refs": [original["evidence_id"]]}})
    from dataswarm.knowledge.engine.analysis.planning_stage import review

    review({"analysis_id": aid, "core_review": {"task_ids": ["t1"], "answer": {
        "summary": "地区金额已回答", "evidence_refs": [original["evidence_id"]]}}})
    fetch.submit_plan({"analysis_id": aid, "tasks": [{"task_id": "t2", "query_text": "核实地区金额排序",
        "purpose": "复用比较结果", "goal_ids": ["g1"], "source_id": "src", "expected_output": "地区金额", "scope": "exploration"}]})
    lease = fetch.dispatch({"analysis_id": aid}, include_optional=True)["tasks"][0]["lease"]
    second = {"analysis_id": aid, "task_id": "t2", "lease": lease}
    fetch.prepare({**second, "attempt_id": "prepare2"})
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda *_: pytest.fail("reuse must not query the database"))

    class Provider(_WorkerProviderStub):
        output_budget = 8192
        timeout_s = 60

        def generate_typed(self, prompt, *_args, **_kwargs):
            self.before_request(prompt)
            self.last_completion = SimpleNamespace(input_tokens=100, output_tokens=20)
            assert 'result_catalog' in prompt and original["evidence_id"] in prompt
            task = task_store.get(aid)["tasks"]["t2"]
            if not task["results"]:
                return FetchAction(action="reuse_result", reason="条件和粒度适配", evidence_refs=[original["evidence_id"]])
            return FetchAction(action="complete_task", reason="已复用结果",
                               evidence_refs=[task["results"][0]["evidence_id"]])

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    response = worker.run(second)
    reused = response["results"][0]
    assert response["status"] == "completed" and reused["kind"] == "reuse"
    assert reused["input_evidence_refs"] == [original["evidence_id"]]
    assert reused["preview_rows"] == [{"region": "east", "total": "30"}]
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["results"][0]["quality"] = "stale"
        state["tasks"]["t1"]["result"]["quality"] = "stale"
    assert not evidence.available(task_store.get(aid))
    assert evidence.refresh(aid)
    assert task_store.get(aid)["tasks"]["t2"]["results"][0]["quality"] == "stale"


def test_computation_rejects_tampered_or_foreign_inputs_and_invalid_outputs(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import result_tools
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    record = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT 1",
        {"columns": ["n"], "rows": [[1]], "row_count": 1}, "qualified")["result"]
    # 多源开放探索：结果目录不再按任务源过滤（证据带 source_ids 溯源）
    catalog_entries = result_tools.catalog(task_store.get(aid))
    assert [e["evidence_id"] for e in catalog_entries] == [record["evidence_id"]]
    with pytest.raises(ValueError, match="this analysis and data source"):
        result_tools.load_inputs(task_store.get(aid), "other", [record["evidence_id"]])
    with pytest.raises(ValueError, match="this analysis and data source"):
        result_tools.load_inputs(task_store.get(_start()), "src", [record["evidence_id"]])
    broken = fetch.step({**body, "attempt_id": "invalid", "proposal": {"action": "compute",
        "reason": "测试结构", "evidence_refs": [record["evidence_id"]],
        "code": "output = {'valid': {'columns': ['n'], 'rows': [[2]]}, 'invalid': {'columns': ['n'], 'rows': [[1, 2]]}}"}})
    assert broken["reason"] == "computation_error"
    assert len(task_store.get(aid)["tasks"]["t1"]["results"]) == 1
    Path(record["artifact"]).write_text("n\n99\n", encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        result_tools.load_inputs(task_store.get(aid), "src", [record["evidence_id"]])


def test_model_failure_preserves_evidence_without_sql_repair(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    fetch.step({**body, "attempt_id": "query", "proposal": {"action": "propose_query", "sql": "SELECT COUNT(*) FROM orders"}})
    before = task_store.get(aid)["tasks"]["t1"]

    class Provider(_WorkerProviderStub):
        output_budget = 8192
        timeout_s = 60

        def generate_typed(self, prompt, *_args, **_kwargs):
            self.before_request(prompt)
            raise RuntimeError("model response interrupted")

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    response = worker.run(body)
    after = task_store.get(aid)["tasks"]["t1"]
    assert response["status"] == "resume_task" and response["reason"] == "model_error"
    assert after["status"] == "interrupted" and "worker_execution" not in after
    assert after["repairs"] == before["repairs"] and after["results"] == before["results"]


def test_interrupted_worker_releases_slot_and_resumes_original_task(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker

    aid = _start()
    body = _plan(aid)
    spec = task_store.get(aid)["tasks"]["t1"]["spec"]
    monkeypatch.setattr(worker, "_run", lambda _: {"status": "resume_task"})
    worker.run(body)
    before = task_store.get(aid)["tasks"]["t1"]
    fetch.submit_plan({"analysis_id": aid, "tasks": [{**spec, "task_id": "t2", "query_text": "其他独立问题"}]})
    second = fetch.dispatch({"analysis_id": aid})["tasks"][0]
    assert second["task"]["task_id"] == "t2"
    assert worker.run(body)["status"] == "resume_task"
    worker.run({"analysis_id": aid, "task_id": "t2", "lease": second["lease"]})
    worker.run(body)
    after = task_store.get(aid)["tasks"]["t1"]
    assert after["lease"] == before["lease"] and after["rounds"] == before["rounds"]


def test_expired_worker_is_reclaimed_and_late_execution_is_fenced(runtime):
    import time
    from dataswarm.knowledge.engine.analysis import recovery

    aid = _start()
    body = _plan(aid)
    budget.reserve(aid, "abandoned", task_id="t1", lease=body["lease"])
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["worker_execution"] = {"id": "old", "expires_at": time.time() - 1}
        recovery.reclaim_expired(state)
    state = task_store.get(aid)
    assert state["tasks"]["t1"]["status"] == "interrupted"
    assert state["attempts"]["abandoned"]["status"] == "completed"
    assert state["tasks"]["t1"]["lease"] != body["lease"]
    with pytest.raises(budget.BudgetExceeded):
        budget.active(state, "t1", body["lease"])
    with budget.worker_scope("old"), pytest.raises(budget.BudgetExceeded):
        budget.active(state, "t1", state["tasks"]["t1"]["lease"])


def test_worker_recovers_one_invalid_model_reply_without_repeating_successful_queries(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker
    from dataswarm.knowledge.engine.knowledge.extraction_llm import ExtractionLLMProvider

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    record = fetch.step({**body, "attempt_id": "query", "proposal": {"action": "propose_query", "sql": "SELECT 1"}})["result"]

    class Provider(ExtractionLLMProvider):
        calls = 0

        def _complete(self, prompt, temperature):
            self.before_request(prompt)
            self.calls += 1
            self.last_completion = SimpleNamespace(input_tokens=10, output_tokens=5)
            self.completions.append(self.last_completion)
            if self.calls == 1:
                return '{"action":"compute","reason":"missing evidence"}'
            assert 'validation_errors' in prompt and 'evidence_refs' in prompt
            assert self._messages(prompt)[0]['content'] == self.stable_prefix
            return FetchAction(action="complete_task", reason="已有证据足够",
                               evidence_refs=[record["evidence_id"]]).model_dump_json()

    monkeypatch.setattr(worker, "build_default_provider", lambda: Provider(model="test", api_key="test",
        api_base="http://unused", max_tokens=8192, timeout_s=60))
    assert worker.run(body)["status"] == "completed"
    state = task_store.get(aid)
    assert state["usage"]["model_calls"] == 2 and len(state["tasks"]["t1"]["results"]) == 1
    assert state["usage"]["model_tokens"] == 30
    usage = [a["response"]["model_usage"] for a in state["attempts"].values()
             if a.get("response", {}).get("model_usage")]
    assert len(usage) == 2 and all(u["input_tokens"] == 10 and u["actual"] for u in usage)
    observed = [e for e in state["events"] if e["kind"] == "model_request_usage"]
    assert len(observed) == 2 and all(e["facts"]["output_tokens"] == 5 for e in observed)


def test_business_handoff_separates_coordinator_guess_from_user_and_published_definition():
    from dataswarm.knowledge.engine.analysis.handoff import business_basis, progress

    state = {"intent": {"question_raw": "按支付金额分析", "goals": ["收入"], "conditions": {"status": "paid"}},
             "assumptions": {}}
    task = {"spec": {"task_id": "t", "constraints": ["收入等于商品金额"], "expected_output": "收入"},
            "status": "succeeded", "completion": {"status": "partial", "remaining_questions": ["退款"]}}
    basis = business_basis(state, task, {"packs": {"metrics_candidates": [{"metric_key": "revenue", "planning_adopted": True}]}})
    assert basis["user"]["conditions"] == {"status": "paid"}
    assert basis["coordinator"]["constraints"] == ["收入等于商品金额"]
    assert basis["definitions"][0]["origin"] == "published_definition"
    assert progress(task)["execution"] == "succeeded" and progress(task)["completion"] == "partial"


def test_runtime_tail_keeps_control_and_missing_work_without_repeating_evidence(runtime, tmp_path):
    import json
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis.handoff import runtime_status

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["completion"] = {"status": "partial", "summary": "long-business-answer" * 100,
                                               "remaining_questions": ["缺少基期"]}
        state["current_answer"] = {"summary": "long-synthesis" * 100}
    state = task_store.get(aid)
    original = deepcopy(state)
    view = runtime_status(state)
    assert view["tasks"]["t1"]["completion"] == "partial"
    assert view["tasks"]["t1"]["remaining_questions"] == ["缺少基期"]
    assert view["tasks"]["t1"]["evidence"] == [{"id": "e", "quality": "usable"}]
    assert "long-business-answer" not in str(view) and "long-synthesis" not in str(view)
    assert "preview_rows" not in str(view) and "report_contract" not in view
    assert len(json.dumps(view)) < 2000 and state == original
    state["phase"] = "closing"
    assert "禁止新查询" in runtime_status(state)["next_action"]


def test_model_feedback_preserves_evidence_collection_without_copying_audit_code():
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis.handoff import model_feedback

    record = {"evidence_id": "e", "artifact_hash": "hash", "columns": ["v"], "row_count": 8,
              "preview_rows": [{"v": index} for index in range(8)], "computation": {"code": "audit-only"}}
    original = {"status": "completed", "evidence": [record], "results": [record], "result": record}
    before = deepcopy(original)
    view = model_feedback(original)
    assert len(view["evidence"]) == 1 and view["evidence"][0]["evidence_id"] == "e"
    assert len(view["evidence"][0]["preview_rows"]) == 8
    assert "audit-only" not in str(view) and view["result"] == {"evidence_id": "e"}
    assert original == before


@pytest.mark.parametrize("completion_status", ["completed", "partial"])
def test_parent_worker_receipt_keeps_conclusions_and_indexes_all_results(
        runtime, monkeypatch, completion_status):
    import json
    from copy import deepcopy
    from dataswarm.knowledge.client import analysis_rail as module
    from dataswarm.knowledge.engine.analysis.handoff import model_feedback

    aid = _start()
    _plan(aid)
    records = [{"evidence_id": f"e{i}", "artifact": f"/owned/e{i}.csv", "artifact_hash": "hash",
                "columns": ["v"], "row_count": 1, "quality": "usable", "kind": "computation",
                "sql": "SELECT " + "v," * 1000 + "v FROM orders", "preview_rows": [{"v": i}],
                "note": "intermediate explanation " * 100, "limitations": ["scope_warning"],
                "data_scope": {"complete": False}, "input_evidence_refs": []} for i in range(7)]
    records[1]["input_evidence_refs"] = ["e0"]
    completion = {"status": completion_status, "summary": "业务结论", "evidence_refs": ["e1"],
                  "remaining_questions": ["缺基期"] if completion_status == "partial" else [],
                  "followup_questions": ["可选后续方向"]}
    acceptance = {"status": "failed" if completion_status == "partial" else "passed",
                  "checks": [{"evidence_id": "e4", "status": "fail", "detail": "coverage gap"}]}
    with task_store.mutate(aid) as state:
        task = state["tasks"]["t1"]
        task.update(status="succeeded", results=records, result=records[-1], completion=completion,
                    deliverable_bindings=[{"output_id": "bound", "evidence_id": "e2"}], acceptance_result=acceptance)
        state["data_products"] = {"shared": {"spec": {"producer_task_id": "t1"}, "evidence_id": "e3"}}
    entry = {"task_id": "t1", "status": "completed", "results": records, "result": records[-1],
             "completion": completion, "findings": [{"text": "已被最终结论替代", "evidence_refs": ["e5"]}],
             "acceptance_result": acceptance, "needs_parent_decision": completion_status == "partial"}
    original = deepcopy(entry)
    before = task_store.get(aid)
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(rail._fetch_batch, "collect", lambda *_args, **_kwargs: {
        "fetch_results": [deepcopy(entry)], "pending_task_ids": []})
    receipt = model_feedback(rail._collect_workers())["fetch_results"][0]
    assert [record["evidence_id"] for record in receipt["results"]] == [f"e{i}" for i in range(7)]
    assert receipt["result"] == {"evidence_id": "e6"}
    assert receipt["completion"] == completion and receipt["acceptance_result"] == acceptance
    assert receipt["needs_parent_decision"] == (completion_status == "partial")
    if completion_status == "completed":
        assert "findings" not in receipt
    else:
        assert receipt["findings"] == entry["findings"]
    for record in receipt["results"]:
        assert "preview_rows" not in record and "sql" not in record and "note" not in record
        assert record["artifact"] and record["columns"] == ["v"] and record["row_count"] == 1
        assert record["data_scope"] == {"complete": False} and record["limitations"] == ["scope_warning"]
    assert receipt["results"][1]["input_evidence_refs"] == ["e0"]
    assert len(json.dumps(receipt)) < len(json.dumps(model_feedback(original)))
    assert task_store.get(aid) == before and entry == original


def test_parent_worker_receipt_preserves_unfinished_findings_and_indexes_legacy_results():
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis.handoff import parent_task_feedback

    record = {"evidence_id": "e", "columns": ["v"], "row_count": 1, "preview_rows": [{"v": 3}]}
    entry = {"task_id": "t", "status": "failed", "results": [record], "findings": [{"text": "已有发现"}]}
    state = {"tasks": {"t": {"results": [record], "completion": None}}}
    before = deepcopy(state)
    receipt = parent_task_feedback(state, entry)
    assert receipt["findings"] == entry["findings"] and receipt["status"] == "failed"
    assert "preview_rows" not in receipt["results"][0]
    assert state == before
    state["tasks"]["t"]["completion"] = {"status": "completed", "summary": "legacy"}
    entry["status"] = "completed"
    receipt = parent_task_feedback(state, entry)
    assert receipt["results"][0]["evidence_id"] == "e" and "preview_rows" not in receipt["results"][0]
    assert "result_catalog" not in receipt
    entry["status"] = "interrupted"
    receipt = parent_task_feedback(state, entry)
    assert receipt["status"] == "interrupted" and receipt["findings"] == entry["findings"]


def test_parent_can_compute_an_indexed_intermediate_after_receipt_compaction(runtime):
    from dataswarm.knowledge.engine.analysis import result_tools
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
    from dataswarm.knowledge.engine.analysis.handoff import parent_task_feedback

    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    first, final = [fetch._complete({**body, "attempt_id": name}, spec, sql,
        {"columns": ["amount"], "rows": rows, "row_count": len(rows)}, "usable")["result"]
        for name, sql, rows in [("intermediate", "SELECT amount FROM orders", [[3], [7]]),
                                ("final", "SELECT SUM(amount) amount FROM orders", [[10]])]]
    done = fetch.step({**body, "attempt_id": "done", "proposal": {"action": "complete_task",
        "reason": "总额10", "evidence_refs": [final["evidence_id"]]}})
    state = task_store.get(aid)
    receipt = parent_task_feedback(state, {"task_id": "t1", **done})
    indexed = receipt["results"][0]
    assert indexed["evidence_id"] == first["evidence_id"] and Path(indexed["artifact"]).is_file()
    # The same authorized input loader used by compute still resolves the full file.
    loaded = result_tools.load_inputs(state, "src", [indexed["evidence_id"]])[0]
    assert loaded["rows"] == [{"amount": "3"}, {"amount": "7"}]
    from dataswarm.knowledge.engine.analysis import runtime_api

    computed = runtime_api.handle("compute-results", {"analysis_id": aid, "attempt_id": "parent-check",
        "proposal": {"action": "compute", "reason": "复核中间结果合计", "evidence_refs": [indexed["evidence_id"]],
                     "code": "output = {'columns': ['total'], 'rows': [[sum(float(r['amount']) "
                             "for r in next(iter(inputs.values())))]]}"}})
    assert computed["status"] == "computation_succeeded"
    assert computed["results"][0]["preview_rows"] == [{"total": 10.0}]
    assert task_store.get(aid)["tasks"] == state["tasks"]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_spec", [False, True])
@pytest.mark.parametrize("status", ["completed", "partial", "failed"])
async def test_finish_model_receipt_indexes_evidence_and_preserves_delivery_fields(
        runtime, monkeypatch, status, with_spec):
    from copy import deepcopy
    from dataswarm.knowledge.client import analysis_rail as module
    from dataswarm.knowledge.engine.analysis import report_recovery, evidence

    aid = _start()
    _plan(aid)
    raw = {"status": status, "analysis_id": aid, "delivery_status": "rendered",
           "html_path": "/owned/report.html", "md_path": "/owned/report.md", "validation": "passed",
           "missing_goals": ["g1"] if status != "completed" else [],
           "recovery": {"last_errors": ["仍有待核验结论"]}, "answer_summary": "业务结论",
           "evidence": [{"evidence_id": "e", "artifact": "/owned/e.csv", "artifact_hash": "hash",
                         "columns": ["amount"], "row_count": 12, "quality": "qualified",
                         "limitations": ["input_scope_unknown"], "data_scope": {"complete": None},
                         "preview_rows": [{"amount": 10}], "sql": "SELECT amount FROM orders",
                         "note": "long intermediate explanation", "input_evidence_refs": ["base"]}]}
    before = deepcopy(raw)
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(module.runtime_api, "handle", lambda *_args, **_kwargs: raw)
    rendered = []
    monkeypatch.setattr(evidence, "refresh", lambda _: False)
    monkeypatch.setattr(report_recovery, "prepare", lambda _aid, spec: {
        "ok": True, "spec": deepcopy(spec), "gate": {"status": status}})
    monkeypatch.setattr(fetch, "render_report", lambda *_: rendered.append(True) or raw)
    body = {"summary": "业务结论"}
    if with_spec:
        body["report_spec"] = {"title": "报告"}
    receipt = await rail.invoke("finish", body)
    assert bool(rendered) == with_spec
    assert {key: value for key, value in receipt.items() if key != "evidence"} == {
        key: value for key, value in raw.items() if key != "evidence"}
    indexed = receipt["evidence"][0]
    assert indexed["evidence_id"] == "e" and indexed["artifact"] == "/owned/e.csv"
    assert indexed["limitations"] == ["input_scope_unknown"] and indexed["input_evidence_refs"] == ["base"]
    assert "preview_rows" not in indexed and "sql" not in indexed and "note" not in indexed
    assert raw == before


@pytest.mark.asyncio
async def test_finish_validation_errors_reach_parent_without_repeating_evidence(runtime, monkeypatch):
    from copy import deepcopy
    from dataswarm.knowledge.client import analysis_rail as module
    from dataswarm.knowledge.engine.analysis import report_recovery, evidence

    aid = _start()
    _plan(aid)
    error = {"ok": False, "reason": "report_validation", "errors": ["sections[0]: missing evidence"],
             "available_evidence": ["e"], "revision": 1, "max_revisions": 2, "next_action": "修正引用"}
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(evidence, "refresh", lambda _: False)
    monkeypatch.setattr(report_recovery, "prepare", lambda *_: deepcopy(error))
    assert await rail.invoke("finish", {"report_spec": {"title": "报告"}}) == error


@pytest.mark.parametrize("error,category,retryable", [
    (TimeoutError(), "timeout", True),
    (ConnectionError(), "unavailable", True),
    (RuntimeError(), "provider_error", False),
])
def test_model_failure_classification_keeps_transport_errors_out_of_sql(error, category, retryable):
    from dataswarm.knowledge.engine.analysis.recovery import model_failure

    assert model_failure(error)["category"] == category
    assert model_failure(error)["retryable"] is retryable


def test_qualified_evidence_can_complete_business_task_without_ambiguous_execution_status(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
    from dataswarm.knowledge.engine.analysis.handoff import progress

    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    spec = TaskSpec.model_validate(task_store.get(aid)["tasks"]["t1"]["spec"])
    result = fetch._complete({**body, "attempt_id": "base"}, spec, "SELECT 1",
        {"columns": ["n"], "rows": [[1]], "row_count": 1}, "qualified")["result"]
    fetch.step({**body, "attempt_id": "complete", "proposal": {"action": "complete_task", "reason": "业务要求已满足",
        "evidence_refs": [result["evidence_id"]]}})
    task = task_store.get(aid)["tasks"]["t1"]
    assert progress(task) == {"execution": "succeeded", "completion": "completed", "remaining_questions": [],
                              "valid_results": 1, "qualified_results": 1}


def test_optional_computation_helpers_handle_grouped_missing_values_and_concentration():
    from dataswarm.knowledge.engine.analysis import compute_helpers as helpers

    assert helpers.aggregate([{"group": "a", "n": "2"}, {"group": "a", "n": ""},
                              {"group": "a", "n": "4"}], ["group"],
                             {"sum": ("n", "sum"), "median": ("n", "median"), "count": ("n", "count")}) == {
        "columns": ["group", "sum", "median", "count"], "rows": [["a", 6.0, 3.0, 2]]}
    distribution = helpers.distribution([10, 20, 30, 40], top_n=2)
    assert distribution["top_share"] == .7 and distribution["hhi"] == pytest.approx(.3)
    assert distribution["q1"] == 17.5 and distribution["q3"] == 32.5
    assert helpers.distribution([0])["hhi"] is None
    with pytest.raises(ValueError):
        helpers.distribution([-1])


@pytest.mark.parametrize("table,limit", [
    ({"columns": ["x", "x"], "rows": []}, 10),
    ({"columns": ["x"], "rows": [[float("nan")]]}, 10),
    ({"columns": ["x"], "rows": [[float("inf")]]}, 10),
    ({"columns": ["x"], "rows": [[1], [2]]}, 1),
    ({"columns": ["x"], "rows": [[{"nested": 1}]]}, 10),
])
def test_computation_never_registers_malformed_or_silently_truncated_tables(table, limit):
    from dataswarm.knowledge.engine.analysis.result_tools import _validate_table

    with pytest.raises(ValueError):
        _validate_table(table, limit)


def test_worker_collects_multiple_queries_and_resumes_before_explicit_completion(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker

    aid = _start()
    body = _plan(aid, constraints=["排除取消订单"])
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    first_request = {**body, "attempt_id": "baseline", "proposal": {
        "action": "propose_query", "sql": "SELECT region,SUM(amount) total FROM orders GROUP BY region"}}
    first = fetch.step(first_request)
    assert first["status"] == "query_succeeded"
    assert task_store.get(aid)["tasks"]["t1"]["status"] == "running"
    assert fetch.step(first_request) == first

    class Provider(_WorkerProviderStub):
        output_budget = 8192
        timeout_s = 60

        def generate_typed(self, prompt, *_args, **_kwargs):
            self.before_request(prompt)
            self.last_completion = SimpleNamespace(input_tokens=100, output_tokens=20)
            records = task_store.get(aid)["tasks"]["t1"]["results"]
            assert "排除取消订单" in prompt and first["result"]["evidence_id"] in prompt
            if len(records) == 1:
                return FetchAction(action="propose_query", sql="SELECT region,COUNT(*) total FROM orders GROUP BY region")
            return FetchAction(action="complete_task", reason="地区金额和订单数已核验",
                               evidence_refs=[r["evidence_id"] for r in records])

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    completed = worker.run(body)
    assert completed["status"] == "completed" and len(completed["results"]) == 2
    assert task_store.get(aid)["tasks"]["t1"]["rounds"] == 2
    report = fetch.finish({"analysis_id": aid})
    assert report["status"] == "completed" and len(report["evidence"]) == 2
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    gate = report_gate({"analysis_id": aid, "sections": [{"conclusion": "金额与订单数已核验",
        "evidence_refs": [r["evidence_id"] for r in completed["results"]]}]}, task_store.get(aid))
    assert gate["ok"]
    import json
    import subprocess
    import sys

    folder = Path(report["manifest_path"]).parent
    spec = {"analysis_id": aid, "manifest_path": report["manifest_path"], "title": "地区金额及订单数",
        "sections": [{"title": f"查询{i}", "conclusion": "可复核的地区统计",
                      "evidence_refs": [r["evidence_id"]], "chart": {"type": "bar", "x": "region", "y": "total"}}
                     for i, r in enumerate(completed["results"])]}
    spec_file = folder / "multi_result_spec.json"
    spec_file.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    script = Path(__file__).resolve().parents[3] / "dataswarm/skills/dw-report/scripts/dw_report.py"
    rendered = subprocess.run([sys.executable, str(script), "render", "--spec", str(spec_file),
        "--html", str(folder / "multi.html"), "--md", str(folder / "multi.md")],
        capture_output=True, text=True, encoding="utf-8")
    assert rendered.returncode == 0, rendered.stdout + rendered.stderr
    verified = subprocess.run([sys.executable, str(script), "verify", "--html", str(folder / "multi.html"),
        "--min-charts", "2"], capture_output=True, text=True, encoding="utf-8")
    assert verified.returncode == 0, verified.stdout + verified.stderr


@pytest.mark.parametrize("stop", ["partial", "cannot_execute", "round_limit"])
def test_successful_queries_survive_incomplete_task_without_satisfying_dependency(runtime, monkeypatch, stop):
    from dataswarm.knowledge.engine.analysis import evidence

    aid = _start({"max_task_rounds": 1 if stop == "round_limit" else 4})
    body = _plan(aid)
    parent = task_store.get(aid)["tasks"]["t1"]["spec"]
    fetch.submit_plan({"analysis_id": aid, "tasks": [{**parent, "task_id": "followup",
        "query_text": "进一步核对", "depends_on": ["t1"], "required": False}]})
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    query = fetch.step({**body, "attempt_id": "first", "proposal": {"action": "propose_query",
        "sql": "SELECT region,SUM(amount) total FROM orders GROUP BY region"}})
    proposal = ({"action": "complete_task", "completion_status": "partial", "reason": "金额已取得，订单数缺失",
                 "remaining_questions": ["订单数"], "evidence_refs": [query["result"]["evidence_id"]]}
                if stop == "partial" else {"action": "cannot_execute", "reason": "后续数据不可得"})
    fetch.step({**body, "attempt_id": "stop", "proposal": proposal})
    state = task_store.get(aid)
    assert not evidence.usable(state["tasks"]["t1"])
    assert fetch.dispatch({"analysis_id": aid})["tasks"] == []
    report = fetch.finish({"analysis_id": aid})
    assert report["status"] == "partial" and report["unfinished_tasks"] == ["t1"]
    assert report["evidence"] == [query["result"]]
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    spec = {"analysis_id": aid, "sections": [{"conclusion": "已有金额证据，订单数仍缺失",
                                             "evidence_refs": [query["result"]["evidence_id"]]}]}
    gate = report_gate(spec, task_store.get(aid))
    assert gate["ok"] and gate["status"] == "partial" and gate["missing_required"] == ["t1"]


def test_completion_cannot_use_foreign_or_physical_evidence(runtime, monkeypatch):
    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    for index, refs in enumerate((["other-task-query"], ["physical-1"])):
        response = fetch.step({**body, "attempt_id": f"bad-complete-{index}", "proposal": {
            "action": "complete_task", "reason": "尝试完成", "evidence_refs": refs}})
        assert response["status"] == ("revise_completion" if index == 0 else "completed")
    completion = task_store.get(aid)["tasks"]["t1"]["completion"]
    assert completion["status"] == "partial" and completion["evidence_refs"] == []


def test_worker_can_raise_query_row_limit_to_recover_truncation(runtime, monkeypatch):
    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    calls = []

    def query(request):
        calls.append(request["limit"])
        return {"ok": True, "columns": ["region", "total"], "row_count": 1,
                "rows": [["east", 30]], "truncated": request["limit"] == 500}

    monkeypatch.setattr(fetch, "_execute_with_retry", query)
    proposal = {"action": "propose_query", "sql": "SELECT region,total FROM orders"}
    assert fetch.step({**body, "attempt_id": "truncated", "proposal": proposal})["status"] == "revise_query"
    result = fetch.step({**body, "attempt_id": "expanded", "proposal": {**proposal, "row_limit": 1000}})
    assert result["status"] == "query_succeeded" and calls == [500, 1000]
    assert len(task_store.get(aid)["tasks"]["t1"]["results"]) == 1


def test_worker_selects_and_repairs_metric_parameters_without_revising_parent_brief(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import evidence

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["context"]["packs"]["metrics_candidates"] = [{"metric_key": "sales",
            "revision_id": "r1", "definition": {"allowed_dimensions": ["orders.region"]}}]
    monkeypatch.setattr(compile_provider, "compile_request", lambda body: {
        "covered": True, "sql": "SELECT region,SUM(amount) total FROM orders GROUP BY region",
        "query_id": "compiled-1", "sql_template": "SELECT 1", "params": []})
    calls = []

    def compiled_query(request):
        calls.append(request)
        return {"ok": True, "columns": ["region", "total"], "row_count": 1,
                "rows": [["east", 30]], "authoritative": True}

    monkeypatch.setattr(fetch, "_execute_with_retry", compiled_query)
    failed = fetch.step({**body, "attempt_id": "bad-dimension", "proposal": {"action": "compile_metric",
        "metric_query": {"selected_metrics": ["sales"], "dimensions": ["missing"]}}})
    assert failed["status"] == "revise_query"
    good = fetch.step({**body, "attempt_id": "compiled", "proposal": {"action": "compile_metric",
        "metric_query": {"selected_metrics": ["sales"], "dimensions": ["region"]}}})
    assert good["status"] == "query_succeeded" and len(calls) == 1
    assert good["result"]["authoritative"] and good["result"]["metric_versions"] == {"sales": "r1"}
    task = task_store.get(aid)["tasks"]["t1"]
    assert task["spec"]["selected_metrics"] == [] and not evidence.usable(task)


def _declared_source_compile_stub(monkeypatch, seen):
    """Keep the real compile entry; replace only the metric compiler it calls."""
    from dataswarm.knowledge.engine.metrics import service as metric_service

    def compile_only(spec, workspace_id, *, session_id, question, source_id):
        seen.append(source_id)
        return SimpleNamespace(
            sql_executable="SELECT SUM(amount) total FROM orders",
            compiled=SimpleNamespace(sql="SELECT SUM(amount) total FROM orders", params=[], dialect="duckdb",
                                     datasource_ref="duckdb://test", release_id="rel-1", revision_ids=["rev-1"],
                                     metric_keys=["sales"]),
            query_id="query-1", warnings=[])
    monkeypatch.setattr(metric_service, "compile_only", compile_only)


def _sales_candidate(state):
    state["tasks"]["t1"]["context"]["packs"]["metrics_candidates"] = [{
        "metric_key": "sales", "revision_id": "rev-1",
        "definition": {"allowed_dimensions": [], "time_dimension": "orders.month", "time_grains": ["month"]}}]


def test_worker_compile_metric_passes_declared_source_when_task_declares_none(runtime, monkeypatch):
    """A task without a legacy source still reaches the compiler with the action's source."""
    aid = _start()
    body = _plan(aid, source_id="")
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    with task_store.mutate(aid) as state:
        _sales_candidate(state)
    seen = []
    _declared_source_compile_stub(monkeypatch, seen)
    response = fetch.step({**body, "attempt_id": "compiled", "proposal": {"action": "compile_metric",
        "source_id": "src", "metric_query": {"selected_metrics": ["sales"],
            "time": {"start": "2017-07-01", "end": "2017-08-01", "grain": "month"}}}})
    assert seen == ["src"]
    assert response["status"] == "query_succeeded"
    assert response["result"]["source_bindings"] == [{"source_id": "src", "binding_generation": 1}]


def _queried_evidence(body):
    """Prepare the task and return one evidence id produced by a declared-source query."""
    fetch.prepare({**body, "attempt_id": "prepare"})
    base = fetch.step({**body, "attempt_id": "base", "proposal": {"action": "propose_query",
        "sql": "SELECT region,total FROM orders", "source_id": "src"}})
    assert base["status"] == "query_succeeded"
    return base["result"]["evidence_id"]


def test_worker_computation_keeps_declared_source_when_task_declares_none(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import algorithm_tools

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    evidence_id = _queried_evidence(body)
    response = fetch.step({**body, "attempt_id": "sum", "proposal": {"action": "compute",
        "algorithm": "table_ops", "reason": "汇总已有结果", "evidence_refs": [evidence_id], "source_id": "src",
        "params": {"steps": [{"op": "cast", "column": "total", "type": "number"},
            {"op": "aggregate", "measures": [{"column": "total", "function": "sum", "as": "sum"}]}]}}})
    assert response["status"] == "computation_succeeded", response
    assert response["results"][0]["source_bindings"] == [{"source_id": "src", "binding_generation": 1}]


def test_worker_reused_result_keeps_declared_source_when_task_declares_none(runtime, monkeypatch):
    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    evidence_id = _queried_evidence(body)
    response = fetch.step({**body, "attempt_id": "reuse", "proposal": {"action": "reuse_result",
        "reason": "粒度适配", "evidence_refs": [evidence_id], "source_id": "src"}})
    assert response["status"] == "results_reused", response
    assert response["results"][0]["source_bindings"] == [{"source_id": "src", "binding_generation": 1}]


def test_worker_reads_and_completes_results_without_declaring_a_source(runtime, monkeypatch):
    """Viewing results and completing a task touch no data source, so no source_id is needed."""
    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    evidence_id = _queried_evidence(body)
    inspected = fetch.step({**body, "attempt_id": "inspect", "proposal": {
        "action": "inspect_result", "evidence_refs": [evidence_id]}})
    assert inspected["status"] == "result_inspected", inspected
    done = fetch.step({**body, "attempt_id": "done", "proposal": {
        "action": "complete_task", "reason": "已回答核心问题", "evidence_refs": [evidence_id]}})
    assert done["status"] == "completed", done


def test_worker_computation_takes_the_source_of_its_input_evidence(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import algorithm_tools

    monkeypatch.setattr(algorithm_tools, "directory", lambda: Path(__file__).resolve().parents[3]
                        / "dataswarm/skills/data-insight")
    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    evidence_id = _queried_evidence(body)
    response = fetch.step({**body, "attempt_id": "sum", "proposal": {"action": "compute",
        "algorithm": "table_ops", "reason": "汇总已有结果", "evidence_refs": [evidence_id],
        "params": {"steps": [{"op": "cast", "column": "total", "type": "number"},
            {"op": "aggregate", "measures": [{"column": "total", "function": "sum", "as": "sum"}]}]}}})
    assert response["status"] == "computation_succeeded", response
    assert response["results"][0]["source_bindings"] == [{"source_id": "src", "binding_generation": 1}]


def test_worker_reuse_takes_the_source_of_its_input_evidence(runtime, monkeypatch):
    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    evidence_id = _queried_evidence(body)
    response = fetch.step({**body, "attempt_id": "reuse", "proposal": {"action": "reuse_result",
        "reason": "粒度适配", "evidence_refs": [evidence_id]}})
    assert response["status"] == "results_reused", response
    assert response["results"][0]["source_bindings"] == [{"source_id": "src", "binding_generation": 1}]


def test_worker_computation_over_sources_that_disagree_asks_for_a_declared_source(runtime, monkeypatch):
    """Inputs from more than one source cannot name the owner of a new result."""
    from dataswarm.knowledge.engine.datasource import store as source_store

    monkeypatch.setattr(source_store, "find_local_source", lambda source_id, workspace_id=None: {
        "source_id": source_id, "workspace_id": "ws", "enabled": True, "binding_generation": 1})
    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    evidence_id = _queried_evidence(body)
    foreign = "t1-foreign"
    with task_store.mutate(body["analysis_id"]) as state:
        task = state["tasks"]["t1"]
        task["results"].append({**task["results"][0], "evidence_id": foreign,
                                "source_bindings": [{"source_id": "other", "binding_generation": 1}]})
    response = fetch.step({**body, "attempt_id": "mix", "proposal": {"action": "reuse_result",
        "reason": "合并两份结果", "evidence_refs": [evidence_id, foreign]}})
    assert response["status"] == "inspect_inputs", response
    assert "本动作未声明目标数据源" in response["detail"]


def test_worker_sql_without_a_declared_source_is_returned_with_available_sources(runtime, monkeypatch):
    """Running SQL still needs the source on the action."""
    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    response = fetch.step({**body, "attempt_id": "query", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})
    assert response["status"] == "revise_query" and "本动作未声明目标数据源" in response["detail"]


@pytest.mark.parametrize("proposal", [
    {"action": "inspect_result", "evidence_refs": ["EVIDENCE"]},
    {"action": "complete_task", "reason": "已回答核心问题", "evidence_refs": ["EVIDENCE"]}])
def test_result_actions_without_a_source_still_stop_when_the_data_map_changed(runtime, monkeypatch, proposal):
    """Not declaring a source must not let a task carry on with an outdated data map."""
    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    evidence_id = _queried_evidence(body)
    monkeypatch.setattr(fetch, "_versions_current", lambda context, source_id: source_id != "src")
    response = fetch.step({**body, "attempt_id": "after-update", "proposal": {
        **proposal, "evidence_refs": [evidence_id]}})
    assert response["status"] == "failed" and response["reason"] == "revocation", response


def test_confirmed_empty_result_is_bound_to_the_source_declared_on_the_action(runtime, monkeypatch):
    """Confirming an empty query registers a result, so it needs the query's source like any other."""
    from dataswarm.knowledge.engine.analysis import explore

    body = _plan(_start(), source_id="")
    _query_runtime(monkeypatch)
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda *_: {
        "ok": True, "row_count": 0, "columns": ["region", "total"], "rows": []})
    monkeypatch.setattr(explore, "probe_request", lambda *_: {"count": 0})
    fetch.prepare({**body, "attempt_id": "prepare"})
    empty = fetch.step({**body, "attempt_id": "empty", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders", "source_id": "src"}})
    assert empty["status"] == "diagnose_empty", empty
    evidence = fetch.step({**body, "attempt_id": "probe", "proposal": {
        "action": "request_evidence", "tool": "probe", "missing": "核实过滤范围没有记录",
        "arguments": {"table": "orders"}, "source_id": "src"}})
    final = fetch.step({**body, "attempt_id": "confirm", "proposal": {
        "action": "confirm_empty", "evidence_refs": [evidence["evidence_id"]], "reason": "已核实范围为空",
        "source_id": "src"}})
    assert final["status"] == "query_succeeded", final
    assert final["result"]["source_bindings"] == [{"source_id": "src", "binding_generation": 1}]


def test_metric_order_error_tells_the_worker_how_to_write_the_sort():
    from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
    from dataswarm.knowledge.engine.analysis.planning import metric_parameters

    task = TaskSpec.model_validate({
        "task_id": "t1", "query_text": "按月份看成交额", "purpose": "趋势", "goal_ids": ["g1"],
        "expected_output": "month,total", "selected_metrics": ["sales"],
        "time": {"dimension": "orders.month", "start": "2017-07-01", "end_exclusive": "2017-08-01",
                 "grain": "month"},
        "order_by": [{"time_bucket": "asc"}]})
    with pytest.raises(ValueError) as exc:
        metric_parameters(task, {"packs": {}})
    message = str(exc.value)
    assert "'time_bucket': 'asc'" in message
    assert '"field"' in message and '"direction"' in message and "time_bucket" in message.split("field 允许")[-1]


def test_prepare_precompile_passes_metric_bound_source_to_compiler(runtime, monkeypatch):
    """A planned metric query has no fetch action yet; its source is the metric's binding."""
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    with task_store.mutate(aid) as state:
        state["context"]["packs"]["metrics_selected"] = [{
            "metric_key": "sales", "revision_id": "rev-1", "bindings": [{"source_id": "src"}],
            "definition": {"allowed_dimensions": [], "time_dimension": "orders.month", "time_grains": ["month"]}}]
    fetch.submit_plan({"analysis_id": aid, "tasks": [{
        "task_id": "t1", "query_text": "按客户地区汇总订单金额", "purpose": "比较地区金额", "goal_ids": ["g1"],
        "source_id": "", "selected_metrics": ["sales"], "expected_output": "month,total",
        "time": {"dimension": "orders.month", "start": "2017-07-01", "end": "2017-08-01", "grain": "month"}}]})
    leased = fetch.dispatch({"analysis_id": aid})["tasks"][0]
    _query_runtime(monkeypatch)
    seen = []
    _declared_source_compile_stub(monkeypatch, seen)
    response = fetch.prepare({"analysis_id": aid, "task_id": "t1", "lease": leased["lease"], "attempt_id": "prepare"})
    assert seen == ["src"], response


@pytest.mark.parametrize("qualified", ["orders", "biz_eval_nw.orders", "cata.logdb.orders",
                                       "`biz_eval_nw`.`orders`", "[biz_eval_nw].[orders]", '"biz_eval_nw"."orders"'])
def test_temp_scope_keeps_only_the_table_name(qualified):
    from dataswarm.knowledge.engine.analysis import checks

    tables = checks.temp_scope_tables_of({"tables": {qualified: ["id", "order_date"]}})
    assert tables == {"orders": ["id", "order_date"]}


def test_temp_scope_merges_columns_of_one_table_written_differently():
    from dataswarm.knowledge.engine.analysis import checks

    tables = checks.temp_scope_tables_of({"tables": {"biz_eval_nw.orders": ["id"],
                                                     "orders": ["order_date", "customer_id"]}})
    assert tables == {"orders": ["id", "order_date", "customer_id"]}


def test_qualified_describe_is_not_mistaken_for_a_table_missing_from_the_snapshot(monkeypatch):
    """A schema- or catalog-qualified name is the snapshot's own table, not a new discovery."""
    from dataswarm.knowledge.engine.analysis import checks
    from dataswarm.knowledge.engine.semantic import repository

    monkeypatch.setattr(repository, "latest_published_snapshot", lambda _: SimpleNamespace(tables=[
        SimpleNamespace(name="orders", status="active", columns=[
            SimpleNamespace(name=name, status="active") for name in ("id", "order_date")])]))
    temp = checks.temp_scope_tables_of({"tables": {"cata.logdb.orders": ["id", "order_date"]}})
    assert execute._has_new_scope("src", temp) is False


def test_qualified_temp_scope_covers_a_table_missing_from_the_snapshot(monkeypatch):
    import sqlglot

    from dataswarm.knowledge.engine.analysis import checks

    monkeypatch.setattr(checks, "_snapshot_scope_tables", lambda: {})
    scope = {"tables": {"cata.logdb.orders": ["id"]}}
    assert execute._structure_compatible("SELECT id FROM orders", scope, source_type="mysql") is None
    parsed = sqlglot.parse_one("SELECT o.ship_name FROM orders o", read="mysql")
    assert checks.uses_temp_scope(parsed, checks.temp_scope_tables_of(scope)) is True


def test_describe_reports_an_unknown_table_as_revisable_feedback(runtime, monkeypatch):
    """An unknown table is a correctable argument, not a reason to interrupt the task."""
    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError
    from dataswarm.knowledge.engine.analysis import execute
    from dataswarm.knowledge.engine.datasource import access, store as source_store

    monkeypatch.setattr(source_store, "find_source", lambda *args, **kwargs: {
        "source_id": "src", "workspace_id": "ws", "enabled": True, "binding_generation": 1})
    monkeypatch.setattr(execute, "_authorized_ref", lambda *args: "duckdb://test")

    def read(body):
        raise QueryValidationError("dataset is absent or ambiguous; use a catalog sql_identifier")

    monkeypatch.setattr(access, "read", read)
    body = _plan(_start(), source_id="")
    fetch.prepare({**body, "attempt_id": "prepare"})
    response = fetch.step({**body, "attempt_id": "probe", "proposal": {
        "action": "request_evidence", "tool": "describe", "missing": "订单表的结构",
        "arguments": {"table": "biz_eval_nw.no_such_table"}, "source_id": "src"}})
    assert response["status"] == "revise_query", response
    assert "找不到表 biz_eval_nw.no_such_table" in response["detail"]
    assert task_store.get(body["analysis_id"])["tasks"]["t1"]["status"] == "repairing"


SNAPSHOT_CHANGED_ERROR = {"reason": "revocation", "detail": "语义快照已变更，不能沿用旧字段上下文执行"}


def test_status_tells_the_agent_to_finish_the_analysis_when_the_data_map_changed(runtime):
    """A data-map update ends the tasks; the agent may finish and fetch on its own."""
    from dataswarm.knowledge.engine.analysis.handoff import SNAPSHOT_CHANGED_NEXT_ACTION, runtime_status

    aid = _start()
    _plan(aid)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"].update(status="failed", last_error=dict(SNAPSHOT_CHANGED_ERROR))
    next_action = runtime_status(task_store.get(aid))["next_action"]
    assert next_action == SNAPSHOT_CHANGED_NEXT_ACTION
    assert all(word in next_action for word in ("数据地图已更新", "finish", "取数"))
    # 指标被撤销属于不能换工具绕过的情况，不给出这条指引
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["last_error"] = {"reason": "revocation", "detail": "指标 sales 已撤销或非 published"}
    assert runtime_status(task_store.get(aid))["next_action"] != SNAPSHOT_CHANGED_NEXT_ACTION


def test_worker_results_tell_the_agent_to_finish_the_analysis_when_the_data_map_changed(runtime):
    from dataswarm.knowledge.engine.analysis.handoff import SNAPSHOT_CHANGED_NEXT_ACTION
    from dataswarm.knowledge.engine.analysis.session_runtime import AnalysisSession

    aid = _start()
    _plan(aid)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"].update(status="failed", last_error=dict(SNAPSHOT_CHANGED_ERROR))
    owner = AnalysisSession("session", "ws")
    owner.analysis_id = aid
    collected = owner._collect_workers()
    assert collected["next_action"] == SNAPSHOT_CHANGED_NEXT_ACTION
    assert collected["fetch_results"] == []


def test_revoking_one_query_invalidates_its_completion_without_discarding_other_queries(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import evidence

    aid = _start()
    body = _plan(aid)
    _query_runtime(monkeypatch)
    fetch.prepare({**body, "attempt_id": "prepare"})
    records = [fetch.step({**body, "attempt_id": f"query-{i}", "proposal": {"action": "propose_query",
        "sql": f"SELECT region,{i} total FROM orders"}})["result"] for i in range(2)]
    fetch.step({**body, "attempt_id": "complete", "proposal": {"action": "complete_task", "reason": "两项事实已取得",
        "evidence_refs": [r["evidence_id"] for r in records]}})
    monkeypatch.setattr(evidence, "version_issues", lambda result, _: ["口径撤销"]
                        if result["evidence_id"] == records[0]["evidence_id"] else [])
    report = fetch.finish({"analysis_id": aid})
    assert report["status"] == "partial" and len(report["evidence"]) == 1
    assert report["evidence"][0]["evidence_id"] == records[1]["evidence_id"]
    assert task_store.get(aid)["tasks"]["t1"]["results"][0]["quality"] == "stale"


def test_failed_task_replacement_preserves_history_and_budget(runtime, tmp_path):
    aid = _start()
    _plan(aid)
    with task_store.mutate(aid) as state:
        old = state["tasks"]["t1"]
        old.update(status="failed", rounds=3, last_error={"reason": "execution_error"})
        original = dict(old["spec"])
        state["usage"]["sql"] = 3
    fetch.submit_plan({"analysis_id": aid, "tasks": [{**original, "task_id": "replacement", "supersedes": "t1"}]})
    state = task_store.get(aid)
    assert state["tasks"]["t1"]["rounds"] == 3 and state["usage"]["sql"] == 3
    assert state["tasks"]["replacement"]["rounds"] == 3
    assert state["tasks"]["t1"]["replacement_id"] == "replacement"
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        result = state["tasks"]["t1"]["result"]
        state["tasks"]["t1"].update(status="failed", result={})
        state["tasks"]["replacement"].update(status="qualified", result=result)
    assert fetch.finish({"analysis_id": aid})["status"] == "completed"


def test_replacement_cannot_erase_security_failure_or_change_scope(runtime):
    aid = _start()
    _plan(aid)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"].update(status="failed", last_error={"reason": "authorization"})
        original = dict(state["tasks"]["t1"]["spec"])
    with pytest.raises(ValueError, match="安全"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [{**original, "task_id": "r", "supersedes": "t1"}]})
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["last_error"] = {"reason": "execution_error"}
    with pytest.raises(ValueError, match="原口径"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [{**original, "task_id": "r", "supersedes": "t1",
                           "filters": [{"field": "country", "value": "USA"}]}]})
    assert "replacement_id" not in task_store.get(aid)["tasks"]["t1"]


def test_plan_collects_task_errors_and_never_commits_half_a_batch(runtime):
    from dataswarm.knowledge.engine.analysis.planning import PlanValidationError

    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    before = task_store.get(aid)
    with pytest.raises(PlanValidationError) as failure:
        fetch.submit_plan({"analysis_id": aid, "tasks": [
            {"task_id": "one", "query_text": "x"}, {"task_id": "two", "query_text": "y"}]})
    assert {e["task_id"] for e in failure.value.errors} == {"one", "two"}
    assert {e["path"] for e in failure.value.errors} == {
        f"tasks[{i}].{field}" for i in range(2) for field in ("purpose", "goal_ids", "expected_output")}
    assert task_store.get(aid) == before


def test_malformed_fetch_does_not_consume_rounds_or_create_attempt(runtime):
    aid = _start()
    body = _plan(aid)
    before = task_store.get(aid)
    with pytest.raises(ValidationError):
        fetch.step({**body, "attempt_id": "bad", "proposal": {"action": "request_evidence", "tool": "describe"}})
    assert task_store.get(aid) == before


def test_plan_validation_cannot_overwrite_concurrent_state_change(runtime, monkeypatch):
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    original = fetch._plan_candidate

    def validate(candidate, body):
        result = original(candidate, body)
        with task_store.mutate(aid) as current:
            current["usage"]["tools"] += 1
        return result

    monkeypatch.setattr(fetch, "_plan_candidate", validate)
    task = {"task_id": "one", "query_text": "region total", "purpose": "compare", "source_id": "src",
            "goal_ids": ["g1"], "expected_output": "region,total"}
    with pytest.raises(ValueError, match="changed during validation"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [task]})
    assert task_store.get(aid)["tasks"] == {}
    assert task_store.get(aid)["usage"]["tools"] >= 1


def test_unexecuted_draft_edits_in_place_but_running_history_is_immutable(runtime):
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    task = {"task_id": "one", "query_text": "region total", "purpose": "compare", "source_id": "src",
            "goal_ids": ["g1"], "expected_output": "region,total"}
    fetch.submit_plan({"analysis_id": aid, "tasks": [task]})
    fetch.submit_plan({"analysis_id": aid, "tasks": [{**task, "row_limit": 1000}]})
    state = task_store.get(aid)
    assert list(state["tasks"]) == ["one"] and state["tasks"]["one"]["spec"]["row_limit"] == 1000
    assert state["tasks"]["one"]["rounds"] == 0 and state["usage"]["sql"] == 0
    fetch.dispatch({"analysis_id": aid})
    with pytest.raises(ValueError, match="execution history"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [task]})


def test_metric_compile_plan_error_is_editable_before_any_execution_round(runtime, monkeypatch):
    aid = _start()
    body = _plan(aid, selected_metrics=[])
    with task_store.mutate(aid) as state:
        state["context"]["packs"]["metrics_candidates"] = [{"metric_key": "sales"}]
        state["tasks"]["t1"]["spec"]["selected_metrics"] = ["sales"]
    monkeypatch.setattr(compile_provider, "compile_request", lambda _: {
        "covered": False, "action": "fix_plan", "detail": "unsupported grouping"})
    response = fetch.prepare({**body, "attempt_id": "prepare-invalid-metric"})
    state = task_store.get(aid)
    assert response["status"] == "revise_plan"
    assert state["tasks"]["t1"]["status"] == "planned"
    assert state["tasks"]["t1"]["rounds"] == 0 and state["usage"]["sql"] == 0
    assert all(a["status"] == "completed" for a in state["attempts"].values())
    assert fetch.prepare({**body, "attempt_id": "prepare-invalid-metric"}) == response


def test_assumption_can_change_with_draft_but_not_after_execution(runtime, tmp_path):
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    task = {"task_id": "one", "query_text": "region total", "purpose": "compare", "source_id": "src",
            "goal_ids": ["g1"], "expected_output": "region,total"}
    decision = {"decision_id": "d1", "issue": "caliber", "candidates": ["A", "B"], "selected": "A",
                "basis_refs": ["orders.amount"], "reason": "Known field", "affected_tasks": ["one"],
                "impact": "Amount scope", "unverified": True}
    fetch.submit_plan({"analysis_id": aid, "tasks": [task], "assumptions": [decision]})
    changed = {**decision, "selected": "B"}
    fetch.submit_plan({"analysis_id": aid, "tasks": [task], "assumptions": [changed]})
    assert task_store.get(aid)["assumptions"]["d1"]["selected"] == "B"
    _seed_delivery_evidence(aid, tmp_path, task_id="one")
    with task_store.mutate(aid) as state:
        state["tasks"]["one"].update(rounds=1, execution_started=True)
    second = {**task, "task_id": "two", "query_text": "another region total"}
    before = task_store.get(aid)
    with pytest.raises(ValueError, match="immutable"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [second], "assumptions": [decision]})
    assert task_store.get(aid) == before


@pytest.mark.parametrize("incomplete", [False, True])
def test_report_completion_is_computed_from_coverage_before_render(runtime, monkeypatch, tmp_path, incomplete):
    import json

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    if incomplete:
        with task_store.mutate(aid) as state:
            state["intent"]["goals"].append("unanswered comparison")
    report = fetch.finish({"analysis_id": aid})
    expected = "partial" if incomplete else "completed"
    assert report["status"] == expected
    monkeypatch.setattr(fetch, "get_user_workspace_dir", lambda: tmp_path)

    def capture(command, **_kwargs):
        spec = json.loads(Path(command[command.index("--spec") + 1]).read_text("utf-8"))
        assert spec["status"] == "partial"  # Explicit semantic gaps survive structural coverage.
        raise RuntimeError("captured before renderer execution")

    monkeypatch.setattr("subprocess.run", capture)
    with pytest.raises(RuntimeError, match="captured before renderer execution"):
        fetch.render_report(
            aid,
            {
                "status": "completed" if incomplete else "partial",
                "sections": [{"evidence_refs": ["e"], "chart": {"type": "bar", "x": "region", "y": "total"}}],
            },
        )


@pytest.mark.parametrize("execution_hint", ["direct", "delegate"])
def test_llm_sql_cross_table_never_invokes_metric_compiler(runtime, monkeypatch, execution_hint, tmp_path):
    from dataswarm.knowledge.engine.analysis import checks
    aid = _start()
    body = _plan(aid, execution_hint=execution_hint)
    fetch.prepare({**body, "attempt_id": "prepare"})
    monkeypatch.setattr(compile_provider, "compile_request", lambda *_: pytest.fail("LLM SQL must not be compiled"))
    monkeypatch.setattr(checks, "_snapshot_scope_tables", lambda: {"orders": ["customer_id", "amount"],
                                                                "customers": ["id", "region"]})
    monkeypatch.setattr(execute, "_authorized_ref", lambda *_: "duckdb://test")
    monkeypatch.setattr(execute, "_structure_compatible", lambda *a, **kw: None)
    conn = duckdb.connect()
    conn.execute("CREATE TABLE orders(customer_id INTEGER,amount INTEGER)")
    conn.execute("CREATE TABLE customers(id INTEGER,region VARCHAR)")
    conn.execute("INSERT INTO customers VALUES(1,'east'),(2,'west')")
    conn.execute("INSERT INTO orders VALUES(1,10),(1,20),(2,5)")

    def query_source(sid, sql, **kwargs):
        cursor = conn.execute(sql)
        rows = cursor.fetchall()
        return {"ok": True, "columns": [d[0] for d in cursor.description], "rows": rows,
                "row_count": len(rows), "truncated": False}

    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
    monkeypatch.setattr(DuckDBConnector, "query", lambda self, sql, params=None, limit=100: query_source("src", sql))
    sql = "SELECT c.region,SUM(o.amount) AS total FROM orders o JOIN customers c ON o.customer_id=c.id GROUP BY c.region"
    if execution_hint == "delegate":
        from dataswarm.knowledge.engine.analysis import worker

        class Provider(_WorkerProviderStub):
            output_budget = 8192
            timeout_s = 60

            def generate_typed(self, prompt, *_args, **_kwargs):
                assert "chat_history" not in prompt
                self.before_request(prompt)
                self.last_completion = SimpleNamespace(input_tokens=100, output_tokens=20)
                evidence = task_store.get(aid)["tasks"]["t1"].get("results") or []
                if evidence:
                    return FetchAction(action="complete_task", reason="地区金额已核验",
                                       evidence_refs=[evidence[0]["evidence_id"]])
                return FetchAction(action="propose_query", sql=sql)

        monkeypatch.setattr(worker, "build_default_provider", Provider)
        result = worker.run(body)
        sql_attempt = next(key for key, attempt in task_store.get(aid)["attempts"].items() if attempt["sql_count"])
    else:
        sql_attempt = "sql1"
        result = fetch.step({**body, "attempt_id": sql_attempt, "proposal": {"action": "propose_query", "sql": sql}})
    assert result["ok"]
    assert result["result"]["authoritative"] is False
    assert "east,30" in Path(result["result"]["artifact"]).read_text(encoding="utf-8")
    assert task_store.get(aid)["usage"]["sql"] == 1
    assert runtime[1][1][0] == "按客户地区汇总订单金额"
    replay_proposal = (FetchAction(action="propose_query", sql=sql).model_dump() if execution_hint == "delegate"
                       else {"action": "propose_query", "sql": sql})
    replayed = fetch.step({**body, "attempt_id": sql_attempt, "proposal": replay_proposal})
    assert replayed["status"] == "query_succeeded" and replayed["result"] == result["result"]
    assert task_store.get(aid)["usage"]["sql"] == 1
    if execution_hint == "direct":
        assert task_store.get(aid)["tasks"]["t1"]["status"] == "running"
        fetch.step({**body, "attempt_id": "complete", "proposal": {"action": "complete_task",
            "reason": "地区金额已核验", "evidence_refs": [result["result"]["evidence_id"]]}})
    finished = fetch.finish({"analysis_id": aid})
    assert finished["status"] == "completed"
    # Use the real report resolver/render/HTML verifier against the new native snapshot.
    import json
    import subprocess
    import sys

    ref = result["result"]["evidence_id"]
    spec = {"report_type": "analysis", "analysis_id": aid, "manifest_path": finished["manifest_path"],
            "title": "地区订单金额", "sections": [{"title": "地区比较", "conclusion": "各地区金额见实际查询证据",
                "evidence_refs": [ref], "chart": {"type": "bar", "x": "region", "y": "total"}}]}
    folder = Path(finished["manifest_path"]).parent
    spec_file = folder / "input_spec.json"
    spec_file.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    script = Path(__file__).resolve().parents[3] / "dataswarm/skills/dw-report/scripts/dw_report.py"
    rendered = subprocess.run([sys.executable, str(script), "render", "--spec", str(spec_file),
                               "--html", str(folder / "report.html")], capture_output=True, text=True, encoding="utf-8")
    assert rendered.returncode == 0, rendered.stdout + rendered.stderr
    verified = subprocess.run([sys.executable, str(script), "verify", "--html", str(folder / "report.html"),
                               "--min-charts", "1"], capture_output=True, text=True, encoding="utf-8")
    assert verified.returncode == 0, verified.stdout + verified.stderr
    monkeypatch.setattr(fetch, "get_user_workspace_dir", lambda: tmp_path)
    checkpoint = fetch.budget_report(aid, "test_budget")
    # A completed analysis remains completed; a late budget notice cannot reopen it.
    assert checkpoint["status"] == "completed" and not checkpoint.get("html_path")
    empty = fetch.budget_report(aid, "model_returned_no_deliverable")
    assert "尚未生成可交付报告" in empty["summary"]
    assert not empty.get("html_path") and empty["delivery_status"] == "not_sent"
    assert empty["status"] == "partial"
    conn.close()


def test_concurrent_model_quota_is_atomic(runtime):
    aid = _start({"max_model_calls": 1})

    def attempt(number):
        key = f"a{number}"
        try:
            budget.reserve(aid, key, model_tokens=100, delivery=True)
            return True
        except budget.BudgetExceeded:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, range(2)))
    assert sum(outcomes) == 1
    assert task_store.get(aid)["usage"]["model_calls"] == 1


def test_shared_rounds_stop_repairs_without_restarting_recall(runtime, monkeypatch):
    aid = _start({"max_task_rounds": 3})
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    monkeypatch.setattr(fetch, "_step", lambda body, *_: fetch._reject(body, "sql_check_failed", "missing column"))
    for i in range(3):
        request = {**body, "attempt_id": f"fix-{i}", "proposal": {"action": "propose_query", "sql": f"SELECT {i}"}}
        result = fetch.step(request)
        assert result["status"] == "revise_query"
        assert fetch.step(request) == result
    result = fetch.step({**body, "attempt_id": "exhausted"})
    assert result["reason"] == "task_rounds_exhausted"
    assert fetch.step({**body, "attempt_id": "exhausted"}) == result
    assert task_store.get(aid)["tasks"]["t1"]["rounds"] == 3
    assert len(runtime[1]) == 2
    with pytest.raises(budget.BudgetExceeded):
        budget.reserve(aid, "after-fail", task_id="t1", lease=body["lease"])


def test_contract_rejects_queryspec_on_llm_path():
    with pytest.raises(ValidationError):
        FetchAction.model_validate({"action": "propose_query", "query_spec": {"metrics": ["x"]}})


def test_serial_fetch_waits_for_current_task_before_leasing_next(runtime):
    from dataswarm.knowledge.engine.analysis.contracts import BudgetLimits

    with pytest.raises(ValidationError):
        BudgetLimits(max_concurrent=9)
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    fetch.submit_plan({"analysis_id": aid, "tasks": [{
        "task_id": f"t{i}", "query_text": f"统计地区{i}金额", "purpose": "地区比较", "goal_ids": ["g1"],
        "source_id": "src", "expected_output": "amount", "execution_hint": hint,
    } for i, hint in enumerate(["direct", "delegate"], 1)]})
    assert len(fetch.dispatch({"analysis_id": aid})["tasks"]) == 1
    assert fetch.dispatch({"analysis_id": aid})["tasks"] == []
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["status"] = "repairing"
    assert fetch.dispatch({"analysis_id": aid})["tasks"] == []
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["status"] = "failed"
    next_task = fetch.dispatch({"analysis_id": aid})["tasks"]
    assert len(next_task) == 1 and next_task[0]["task"]["task_id"] == "t2"


def test_legacy_sessions_without_sql_limit_keep_historical_statistics(runtime):
    aid = _start()
    with task_store.mutate(aid) as state:
        state["limits"].pop("max_sql")
    with task_store.mutate(aid) as state:
        state["usage"].update(sql=1000, tools=1000)
    budget.reserve(aid, "beyond-old-caps")
    with budget.action_scope(aid, "beyond-old-caps"):
        budget.consume_sql()
    state = task_store.get(aid)
    assert state["usage"]["sql"] == state["usage"]["tools"] == 1001


def test_multiple_increment_batches_and_dedup_share_only_total_task_limit(runtime):
    aid = _start({"max_tasks": 4})
    _plan(aid)
    for i in range(1, 4):
        with task_store.mutate(aid) as state:
            for task in state["tasks"].values():
                task.update(status="succeeded", result={"quality": "usable"})
        fetch.submit_plan({"analysis_id": aid, "tasks": [{"task_id": f"extra{i}",
            "query_text": f"比较第{i}个业务维度", "purpose": "验证差异", "goal_ids": ["g1"],
            "source_id": "src", "expected_output": "amount"}]})
    with task_store.mutate(aid) as state:
        state["tasks"]["extra3"].update(status="succeeded", result={"quality": "usable"})
    duplicate = {**task_store.get(aid)["tasks"]["extra3"]["spec"], "task_id": "alias"}
    fetch.submit_plan({"analysis_id": aid, "tasks": [duplicate]})
    assert len(task_store.get(aid)["tasks"]) == 4
    assert task_store.get(aid)["increment_batches"] == 3
    with pytest.raises(budget.BudgetExceeded, match="task_limit"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [{**duplicate, "task_id": "fifth",
                                                           "query_text": "新的第五项取数"}]})
    assert task_store.get(aid)["increment_batches"] == 3


def test_mixed_fetch_actions_share_rounds_and_last_round_can_complete(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import checks, explore, source

    aid = _start({"max_task_rounds": 4})
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    assert task_store.get(aid)["tasks"]["t1"]["rounds"] == 0
    monkeypatch.setattr(source, "source_type_of", lambda *_: "duckdb")
    monkeypatch.setattr(checks, "check_request", lambda *_: {"checks": []})
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda *_: {
        "ok": True, "row_count": 0, "columns": ["region", "total"], "rows": []})
    monkeypatch.setattr(explore, "probe_request", lambda *_: {"count": 0})
    first = fetch.step({**body, "attempt_id": "empty", "proposal": {
        "action": "propose_query", "sql": "SELECT region,total FROM orders"}})
    assert first["status"] == "diagnose_empty"
    evidence = fetch.step({**body, "attempt_id": "probe", "proposal": {
        "action": "request_evidence", "tool": "probe", "missing": "核实过滤范围没有记录",
        "arguments": {"table": "orders"}}})
    final = fetch.step({**body, "attempt_id": "confirm", "proposal": {
        "action": "confirm_empty", "evidence_refs": [evidence["evidence_id"]], "reason": "已核实范围为空"}})
    assert final["status"] == "query_succeeded"
    completed = fetch.step({**body, "attempt_id": "complete", "proposal": {"action": "complete_task",
        "reason": "已确认范围为空", "evidence_refs": [final["result"]["evidence_id"]]}})
    assert completed["status"] == "completed"
    assert task_store.get(aid)["tasks"]["t1"]["rounds"] == 3


def test_worker_resumption_does_not_reset_rounds_or_call_model_after_limit(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker

    aid = _start({"max_task_rounds": 1})
    body = _plan(aid, execution_hint="delegate")
    fetch.prepare({**body, "attempt_id": "prepare"})
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"].update(rounds=1, status="repairing")

    class Provider(_WorkerProviderStub):
        output_budget = 32768
        timeout_s = 60

        def generate_typed(self, *_a, **_kw):
            pytest.fail("exhausted worker must not call the model")

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    result = worker.run(body)
    assert result["reason"] == "delivery_checkpoint"
    assert task_store.get(aid)["usage"]["model_calls"] == 0


def test_worker_uses_default_conversation_output_configuration(tmp_path, monkeypatch):
    import json
    from dataswarm.knowledge.engine.analysis import worker
    from dataswarm.knowledge.engine.metrics import llm
    from jiuwenswarm.common import config as common_config

    path = tmp_path / "models.yaml"
    path.write_text(json.dumps({"models": {"defaults": [
        {"model_client_config": {"model_name": "other"}, "model_config_obj": {"max_tokens": 1000}},
        {"is_default": True, "model_client_config": {"model_name": "chosen", "api_key": "test-key",
             "api_base": "http://test", "client_provider": "Anthropic"},
         "model_config_obj": {"max_tokens": 32768, "context_window": 123456}}]}}), encoding="utf-8")
    config = llm.load_llm_config(str(path))
    monkeypatch.setattr(llm, "load_llm_config", lambda: config)
    monkeypatch.setattr(common_config, "get_config", lambda: {})
    provider = worker.build_default_provider()
    assert provider.model == "chosen"
    assert provider.protocol == "anthropic"
    assert provider.output_budget == 32768
    assert provider.context_window_tokens == 123456
    assert provider.disable_thinking is False


def test_overview_accepts_relevant_view_without_count_threshold(runtime):
    from dataswarm.knowledge.engine.analysis.contracts import IntentSpec

    aid = _historical_start({"intent": IntentSpec(question_raw="经营概览", question_std="经营概览",
        intent="analysis", goals=["经营表现"], analysis_scope="overview").model_dump()})["analysis_id"]
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    task = {"task_id": "one", "query_text": "地区金额", "purpose": "对比", "goal_ids": ["g1"],
            "source_id": "src", "expected_output": "金额", "perspective_ids": ["p1"]}
    with pytest.raises(ValueError, match="unknown analysis perspective"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [task]})
    views = [{"perspective_id": f"p{i}", "question": q, "goal_ids": ["g1"], "rationale": "已召回材料支持"}
             for i, q in enumerate(["规模如何", "地区差异", "集中程度"], 1)]
    fetch.submit_plan({"analysis_id": aid, "tasks": [task], "perspectives": views[:1]})
    assert len(task_store.get(aid)["perspectives"]) == 1


@pytest.mark.asyncio
async def test_completed_fetch_runs_next_ready_task_in_isolated_worker(runtime, monkeypatch, tmp_path):
    from dataswarm.knowledge.client import analysis_rail as module
    from dataswarm.knowledge.engine.analysis import worker as worker_module

    aid = _start()
    _plan(aid)
    from copy import deepcopy
    with task_store.mutate(aid) as state:
        child = deepcopy(state["tasks"]["t1"])
        child.update(status="planned", lease="", context=None)
        child["spec"].update(task_id="t2", depends_on=["t1"])
        state["tasks"]["t2"] = child
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)

    def complete(action, body):
        _seed_delivery_evidence(aid, tmp_path)
        return {"status": "completed", "result": task_store.get(aid)["tasks"]["t1"]["result"]}

    monkeypatch.setattr(module.runtime_api, "handle", complete)
    executed = []

    def isolated_run(body):
        executed.append(body)
        return {"status": "completed", "result": {"evidence_id": "e2", "quality": "usable"}}

    monkeypatch.setattr(worker_module, "run", isolated_run)
    result = await rail.invoke("fetch-step", {"attempt_id": "fetch1", "proposal": {"action": "propose_query", "sql": "SELECT 1"}})
    # 编排方只拿到终态结果，材料与 SQL 轮次留在隔离上下文
    assert result["fetch_results"] == [{"task_id": "t2", "status": "completed",
                                        "result": {"evidence_id": "e2", "quality": "usable"}}]
    assert executed and executed[0]["task_id"] == "t2"
    assert executed[0]["lease"] == task_store.get(aid)["tasks"]["t2"]["lease"]


@pytest.mark.asyncio
async def test_provider_rate_limit_stops_auto_dispatch_without_spreading_failures_to_other_tasks(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as module
    from dataswarm.knowledge.engine.analysis import worker as worker_module

    aid = _start({"max_concurrent": 1})
    _plan(aid)
    original = task_store.get(aid)["tasks"]["t1"]["spec"]
    fetch.submit_plan({"analysis_id": aid, "tasks": [{**original, "task_id": "t2", "query_text": "第二项独立问题"}]})
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["status"] = "planned"
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    called = []

    def unavailable(request):
        called.append(request["task_id"])
        return fetch._reject(request, "model_error", {"category": "rate_limited", "retryable": False})

    monkeypatch.setattr(worker_module, "run", unavailable)
    result = await rail.invoke("dispatch", {})
    assert called == ["t1"] and result["fetch_results"][0]["reason"] == "model_error"
    assert task_store.get(aid)["tasks"]["t2"]["status"] == "planned"
    assert task_store.get(aid)["tasks"]["t1"]["status"] == "interrupted"


def test_worker_duplicate_invocation_returns_in_progress_without_model_call(runtime, monkeypatch):
    import time
    from dataswarm.knowledge.engine.analysis import worker

    aid = _start()
    body = _plan(aid)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["worker_execution"] = {"id": "live", "expires_at": time.time() + 300}
    monkeypatch.setattr(worker, "_run", lambda _: pytest.fail("duplicate must not start execution"))
    assert worker.run(body)["status"] == "in_progress"


@pytest.mark.parametrize("status,category", [(401, "authentication"), (403, "authentication"), (429, "rate_limited")])
def test_provider_admission_failures_are_not_automatically_retried(status, category):
    from dataswarm.knowledge.engine.analysis.recovery import model_failure

    class Failure(RuntimeError):
        status_code = status

    result = model_failure(Failure())
    assert result["category"] == category and not result["retryable"]


@pytest.mark.asyncio
async def test_rejected_report_does_not_finish_analysis(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    result = await rail.invoke("finish", {"analysis_id": aid, "report_spec": {"sections": []}})
    assert not result["ok"]
    assert task_store.get(aid)["status"] == "running"


@pytest.mark.asyncio
async def test_finish_moves_misplaced_report_fields_into_report_spec(runtime, monkeypatch):
    """report_spec 提前闭合时报告字段落在 payload 顶层：归位进 report_spec，不被静默丢弃。"""
    from dataswarm.knowledge.client import analysis_rail as module
    from dataswarm.knowledge.engine.analysis import report_contract

    aid = _start()
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    seen = []

    def capture(spec, _state):
        seen.append(spec)
        return spec, [], ["captured"]

    monkeypatch.setattr(report_contract, "normalize_evidence_refs", capture)
    result = await rail.invoke("finish", {"analysis_id": aid, "report_spec": {"sections": []},
                                          "insights": [{"text": "i"}], "limitations": ["l"]})
    assert not result["ok"]
    assert seen and seen[0]["insights"] == [{"text": "i"}] and seen[0]["limitations"] == ["l"]


def test_cross_workspace_state_is_not_readable(runtime, monkeypatch):
    aid = _start()
    other = SimpleNamespace(workspace_id="other", metadata_db_ref=runtime[0].metadata_db_ref)
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: other)
    with pytest.raises(ValueError, match="not found"):
        task_store.get(aid)


@pytest.mark.asyncio
async def test_real_rail_tool_uses_bound_workspace_and_accounts_usage(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as rail_module

    rail = rail_module.AnalysisRuntimeRail("owner")
    rail._analysis_skill_loaded = True
    # The harness injects this attribute; it must not mask a callable method.
    rail.workspace = SimpleNamespace(root_path="workspace")
    monkeypatch.setattr(rail_module, "get_session_metadata", lambda sid: {"workspace_id": "ws"})
    monkeypatch.setattr(workspace_context, "set_current", lambda *_: None)
    monkeypatch.setattr(workspace_context, "reset", lambda *_: None)
    rail._agent = SimpleNamespace(deep_config=SimpleNamespace(model=SimpleNamespace(
        model_config=SimpleNamespace(max_tokens=4000))))
    initial = SimpleNamespace(inputs=SimpleNamespace(response=SimpleNamespace(content="intent", usage_metadata={
        "total_tokens": 75})), extra={})
    await rail.after_model_call(initial)
    result = await rail.invoke("start", {"entry_decision": {"answer_goal": "interpretation", "evidence_text": "test",
        "remaining_work": "interpret results", "input_basis": "needs_data"}, "question_raw": "test"})
    assert result["analysis_id"] == rail.analysis_id
    assert task_store.get(rail.analysis_id)["session_id"] == "owner"
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=[{"role": "user", "content": "test"}], tools=[]), extra={})
    await rail.before_model_call(ctx)
    ctx.inputs.response = SimpleNamespace(content="continue", tool_calls=[SimpleNamespace(name="analysis_task")],
                                         usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120})
    await rail.after_model_call(ctx)
    state = task_store.get(rail.analysis_id)
    assert state["usage"]["model_calls"] == 2
    assert state["usage"]["model_tokens"] == 195
    denied = await rail.invoke("status", {"analysis_id": "another"})
    assert denied["error"] == "PermissionError"
    with task_store.mutate(rail.analysis_id) as current:
        current["report"] = {"html_path": r"C:\report\analysis.html", "delivery_status": "rendered", "validation": "passed"}
    sent = SimpleNamespace(inputs=SimpleNamespace(tool_name="send_file_to_user", tool_result="成功发送 1 个文件",
        tool_args={"abs_file_path_list": r"C:\\report\\analysis.html"}))
    await rail.after_tool_call(sent)
    assert task_store.get(rail.analysis_id)["report"]["delivery_status"] == "sent"


@pytest.mark.asyncio
async def test_budget_input_includes_system_instructions(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as rail_module

    aid = _start()
    rail = rail_module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(rail_module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    config = SimpleNamespace(reasoning={"mode": "enabled"}, max_tokens=8192)
    react_config = SimpleNamespace(reasoning={"mode": "enabled"}, max_tokens=8192)
    rail._agent = SimpleNamespace(system_prompt_builder=SimpleNamespace(build=lambda: "required-system-boundary"),
        deep_config=SimpleNamespace(model=SimpleNamespace(model_config=config)),
        _react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=react_config)))
    inputs = []
    monkeypatch.setattr(budget, "model_ticket", lambda _aid, text, **kw: inputs.append(text) or "ticket")
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=[], tools=[]), extra={})
    await rail.before_model_call(ctx)
    assert "required-system-boundary" in inputs[0]
    assert config.reasoning == react_config.reasoning == {"mode": "enabled"}


@pytest.mark.asyncio
async def test_main_agent_can_compute_existing_csv_in_local_duckdb():
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    rail = AnalysisRuntimeRail("owner")
    rail.analysis_id = "analysis"
    ctx = SimpleNamespace(extra={}, inputs=SimpleNamespace(tool_name="code", tool_args={
        "code": "import duckdb; duckdb.connect().execute(\"SELECT SUM(v) FROM read_csv('evidence.csv')\")"}))
    await rail.before_tool_call(ctx)
    assert not ctx.extra.get("_skip_tool")


def test_chart_required_before_render_and_preserves_semantic_partial(runtime, monkeypatch, tmp_path):
    import subprocess

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, _folder(tmp_path / aid / "t1"))
    spec = {"status": "partial", "title": "已有证据", "limitations": ["解释仍未得到验证"],
            "sections": [{"title": "已知事实", "conclusion": "east金额30，原因待验证", "evidence_refs": ["e"]}]}
    assert fetch.finish({"analysis_id": aid, "report_spec": spec})["status"] == "partial"
    monkeypatch.setattr(fetch, "get_user_workspace_dir", lambda: tmp_path)
    commands = []
    original_run = subprocess.run

    def capture(command, **kwargs):
        commands.append(command)
        return original_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", capture)
    with pytest.raises(ValueError, match="至少需要1张"):
        fetch.render_report(aid, spec)
    spec["sections"][0]["chart"] = {"type": "bar", "x": "region", "y": "total"}
    rendered = fetch.render_report(aid, spec)
    assert rendered["validation"] == "passed" and rendered["status"] == "partial"
    assert task_store.get(aid)["status"] == "partial"
    assert Path(rendered["html_path"]).is_file() and Path(rendered["md_path"]).is_file()
    assert len(commands) == 1 and "render" in commands[0]


@pytest.mark.asyncio
async def test_validated_report_is_sent_without_another_model_call(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as rail_module

    aid = _start()
    with task_store.mutate(aid) as state:
        state["status"] = "completed"
        state["report"] = {"status": "completed", "validation": "passed", "delivery_status": "rendered",
                           "answer_summary": "Rock销售额826.65美元，占比35.5%。",
                           "html_path": "C:/artifacts/report.html", "md_path": "C:/artifacts/report.md"}
    rail = rail_module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(rail_module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    calls, final = [], []

    async def execute(**kwargs):
        calls.append(kwargs["tool_call"])
        return [("成功发送 2 个文件", None)]

    rail._agent = SimpleNamespace(ability_manager=SimpleNamespace(execute=execute))
    monkeypatch.setattr(budget, "model_ticket", lambda *_a, **_kw: pytest.fail("delivery must not infer again"))
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=[], tools=[]), extra={}, session=object(),
                          request_force_finish=final.append)
    await rail.before_model_call(ctx)
    assert len(calls) == 1 and calls[0].name == "send_file_to_user"
    import json

    assert json.loads(calls[0].arguments)["abs_file_path_list"] == ["C:/artifacts/report.html", "C:/artifacts/report.md"]
    assert final and "已生成、校验并发送" in final[0]["output"]
    assert "826.65" in final[0]["output"] and "C:/artifacts" not in final[0]["output"]
    assert task_store.get(aid)["report"]["status"] == "completed"
    assert task_store.get(aid)["report"]["delivery_status"] == "sent"


@pytest.mark.asyncio
async def test_text_response_cannot_finish_running_analysis_and_continuation_is_bounded(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(budget, "settle", lambda *args: None)
    continued, finished = [], []
    for _ in range(3):
        ctx = SimpleNamespace(inputs=SimpleNamespace(response=SimpleNamespace(content="稍后完成", tool_calls=[], usage_metadata={"total_tokens": 10})),
            extra={"analysis_model_ticket": budget.model_ticket(aid, "test request", 10, delivery=True)}, request_model_continue=lambda: continued.append(True),
            request_force_finish=finished.append)
        await rail.after_model_call(ctx)
    assert len(continued) == 2 and len(finished) == 1
    assert task_store.get(aid)["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_summary_only_finish_resumes_same_analysis_to_render_and_send(runtime, monkeypatch, tmp_path, partial):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, _folder(tmp_path / aid / "t1"))
    if partial:
        with task_store.mutate(aid) as state:
            state["tasks"]["t1"]["completion"] = {"status": "partial", "remaining_questions": ["原因待验证"]}
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    rail._agent = SimpleNamespace()
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(fetch, "get_user_workspace_dir", lambda: tmp_path)
    result = await rail.invoke("finish", {"summary": "east金额30"})
    assert result["status"] == ("partial" if partial else "completed")
    before = task_store.get(aid)
    continued, finished, sent = [], [], []
    ctx = SimpleNamespace(inputs=SimpleNamespace(response=SimpleNamespace(tool_calls=[], usage_metadata={"total_tokens": 10})),
        extra={"analysis_model_ticket": budget.model_ticket(aid, "test request", 10, delivery=True)}, request_model_continue=lambda: continued.append(True),
        request_force_finish=finished.append)
    monkeypatch.setattr(budget, "settle", lambda *args: None)
    await rail.after_model_call(ctx)
    before["usage"] = task_store.get(aid)["usage"]
    assert continued == [True] and not finished
    from openjiuwen.core.foundation.llm import UserMessage

    messages = [UserMessage(content="比较金额")]
    ctx.inputs.messages, ctx.inputs.tools = messages, []
    ctx.inputs.model_context = SimpleNamespace(get_messages=lambda: messages, _window_mutators=[])
    monkeypatch.setattr(budget, "model_ticket", lambda *_a, **_kw: "ticket")
    await rail.before_model_call(ctx)
    assert "report_spec" in ctx.inputs.messages[-1].content
    assert aid in ctx.inputs.messages[-1].content
    spec = {
        "title": "地区金额",
        "sections": [
            {
                "title": "金额",
                "conclusion": "east金额30",
                "evidence_refs": ["e"],
                "chart": {"type": "bar", "x": "region", "y": "total"},
            }
        ],
    }
    if partial:
        spec.update(status="partial", limitations=["原因待验证"])
    rendered = await rail.invoke("finish", {"report_spec": spec})
    assert rendered["validation"] == "passed"
    assert Path(rendered["html_path"]).is_file() and Path(rendered["md_path"]).is_file()

    async def execute(**kwargs):
        sent.append(kwargs["tool_call"])
        return [("成功发送 2 个文件", None)]

    rail._agent = SimpleNamespace(ability_manager=SimpleNamespace(execute=execute))
    ctx.session = object()
    await rail.before_model_call(ctx)
    assert len(sent) == 1 and sent[0].name == "send_file_to_user"
    assert "已生成、校验并发送" in finished[0]["output"]
    after = task_store.get(aid)
    assert rail.analysis_id == aid and after["report"]["delivery_status"] == "sent"
    assert after["usage"] == before["usage"] and after["deadline"] == before["deadline"]
    assert after["tasks"] == before["tasks"]


@pytest.mark.asyncio
@pytest.mark.parametrize("report_state", ["missing", "sent", "generation_error", "invalidated"])
async def test_terminal_report_continuation_is_bounded_and_skips_finished_delivery(runtime, monkeypatch, tmp_path, report_state):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, _folder(tmp_path / aid / "t1"))
    fetch.finish({"analysis_id": aid, "summary": "east金额30"})
    with task_store.mutate(aid) as state:
        if report_state == "sent":
            state["report"]["delivery_status"] = "sent"
        elif report_state == "generation_error":
            state["report"]["generation_error"] = "model_returned_no_deliverable"
        elif report_state == "invalidated":
            state["report"]["validation"] = "invalidated"
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(budget, "settle", lambda *args: None)
    continued, finished = [], []
    for _ in range(4):
        ctx = SimpleNamespace(inputs=SimpleNamespace(response=SimpleNamespace(tool_calls=[], usage_metadata={"total_tokens": 10})),
            extra={"analysis_model_ticket": budget.model_ticket(aid, "test request", 10, delivery=True)}, request_model_continue=lambda: continued.append(True),
            request_force_finish=finished.append)
        await rail.after_model_call(ctx)
    if report_state == "missing":
        assert len(continued) == 2 and len(finished) == 1
        assert "尚未生成可交付报告" in finished[0]["output"]
        assert task_store.get(aid)["report"]["generation_error"] == "model_returned_no_deliverable"
    else:
        assert not continued and not finished


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
async def test_analysis_delivery_requires_validated_report_and_exact_paths(runtime, monkeypatch, wrapped):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    def context(path):
        args = {"abs_file_path_list": [path]}
        return SimpleNamespace(extra={}, inputs=SimpleNamespace(
            tool_name="tool_call" if wrapped else "send_file_to_user",
            tool_args={"name": "send_file_to_user", "arguments": args} if wrapped else args))
    early = context("C:/artifacts/report.md")
    await rail.before_tool_call(early)
    assert early.extra["_skip_tool"]
    with task_store.mutate(aid) as state:
        state["report"] = {"validation": "passed", "html_path": "C:/artifacts/report.html",
                           "md_path": "C:/artifacts/report.md"}
    forged = context("C:/artifacts/unreviewed.md")
    await rail.before_tool_call(forged)
    assert forged.extra["_skip_tool"]
    valid = context("C:/artifacts/report.md")
    await rail.before_tool_call(valid)
    assert not valid.extra.get("_skip_tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
async def test_active_analysis_blocks_specialist_metric_query_bypass(runtime, wrapped):
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    rail = AnalysisRuntimeRail("owner")
    rail.analysis_id = "analysis"
    args = {"command": "python metric_query.py query --key sales"}
    ctx = SimpleNamespace(extra={}, inputs=SimpleNamespace(
        tool_name="tool_call" if wrapped else "bash",
        tool_args={"name": "bash", "arguments": args} if wrapped else args))
    await rail.before_tool_call(ctx)
    assert ctx.extra["_skip_tool"]


@pytest.mark.asyncio
async def test_reading_analysis_keeps_specialist_tools_before_start():
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    rail = AnalysisRuntimeRail("owner")
    config = SimpleNamespace(max_tokens=32768, reasoning=None)
    rail.init(SimpleNamespace(ability_manager=SimpleNamespace(add_ability=lambda *a: None),
        deep_config=SimpleNamespace(model=SimpleNamespace(model_config=config))))
    await rail.after_tool_call(SimpleNamespace(inputs=SimpleNamespace(tool_name="skill_tool",
        tool_args={"skill_name": "dw-analysis"}, tool_result={"success": True, "data": {
            "skill_directory": "skills/dw-analysis", "skill_content": "# dw-analysis"}})))
    ctx = SimpleNamespace(inputs=SimpleNamespace(tools=[SimpleNamespace(name="analysis_task"),
        SimpleNamespace(name="unrelated_tool")]), extra={})
    await rail.before_model_call(ctx)
    assert [tool.name for tool in ctx.inputs.tools] == ["analysis_task", "unrelated_tool"]
    assert config.max_tokens == 32768
    assert rail._model_output_budget() == 32768
    assert config.reasoning is None


def test_planning_tool_exposes_only_planning_fields():
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    class Abilities:
        def add_ability(self, card, tool):
            self.card = card

    agent = SimpleNamespace(ability_manager=Abilities())
    rail = AnalysisRuntimeRail("owner")
    rail.init(agent)
    original = rail._tool_info.parameters
    start = rail._phase_tool_info()
    assert start.parameters["properties"]["action"]["enum"] == ["start"]
    rail.analysis_id = "analysis"
    planning = rail._phase_tool_info({"tasks": {}})
    fields = planning.parameters["properties"]["payload"]["properties"]
    assert set(fields) == {"analysis_id", "intent", "tasks", "assumptions", "summary", "perspectives", "data_products", "current_answer"}
    assert planning.parameters["properties"]["payload"]["additionalProperties"] is False
    assert "proposal" in original["properties"]["payload"]["properties"]
    retrieval = rail._phase_tool_info({"tasks": {}, "context": None})
    payload = retrieval.parameters["properties"]["payload"]
    assert retrieval.parameters["properties"]["action"]["enum"] == ["context", "status"]
    assert "attempt_id" in payload["required"]
    assert "source_ids" in payload["properties"]
    fetching = rail._phase_tool_info({"tasks": {"t1": {"status": "running", "context": {}, "spec": {"execution_hint": "direct"}}}})
    assert set(fetching.parameters["properties"]["action"]["enum"]) == {"fetch-run", "dispatch", "submit-plan", "finish", "status", "review-core", "read-results"}
    assert "proposal" not in fetching.parameters["properties"]["payload"]["properties"]
    pending = rail._phase_tool_info({"tasks": {"t1": {"status": "planned"}}})
    assert set(pending.parameters["properties"]["action"]["enum"]) == {"dispatch", "submit-plan", "finish", "status", "review-core", "read-results"}
    assert "report_spec" in pending.parameters["properties"]["payload"]["properties"]
    branches = pending.parameters["allOf"]
    dispatch = next(branch["then"]["properties"]["payload"] for branch in branches
                    if branch["if"]["properties"]["action"]["const"] == "dispatch")
    assert set(dispatch["properties"]) == {"analysis_id", "include_optional", "current_answer"} and dispatch["additionalProperties"] is False
    finish = next(branch["then"]["properties"]["payload"] for branch in branches
                  if branch["if"]["properties"]["action"]["const"] == "finish")
    assert "tasks" not in finish["properties"] and "perspectives" not in finish["properties"]


def test_trace_exposes_owned_identity_for_read_only_progress(runtime):
    from dataswarm.knowledge.engine.analysis.trace_view import detail

    aid = _historical_start({"intent": {"question_raw": "销售", "question_std": "销售", "intent": "analysis",
                                  "goals": ["销售"]}, "session_id": "owner"})["analysis_id"]
    trace = detail(task_store.get(aid))
    assert trace["session_id"] == "owner" and trace["workspace_id"] == "ws"


@pytest.mark.asyncio
async def test_status_does_not_claim_failed_retrieval_is_complete(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    result = await rail.invoke("status", {"analysis_id": aid})
    assert "尚未成功" in result["next_action"]
    assert "context" not in result


def test_attempt_identifier_cannot_hide_changed_sql(runtime):
    aid = _start()
    budget.reserve(aid, "same", payload={"sql": "SELECT 1"})
    with pytest.raises(ValueError, match="different action"):
        budget.reserve(aid, "same", payload={"sql": "SELECT 2"})


@pytest.mark.parametrize("error", ["parse", "unexpected"])
def test_failed_sql_action_releases_reservation_for_corrected_query(runtime, monkeypatch, error):
    from sqlglot.errors import ParseError
    aid = _start()
    body = _plan(aid)
    def broken(*args):
        raise ParseError("invalid dialect quote") if error == "parse" else OSError("driver unavailable")
    monkeypatch.setattr(fetch, "_step", broken)
    if error == "parse":
        result = fetch.step({**body, "attempt_id": "bad", "proposal": {"action": "propose_query", "sql": "SELECT `Ship Mode`"}})
        assert result["reason"] == "query_error"
    else:
        with pytest.raises(OSError):
            fetch.step({**body, "attempt_id": "bad", "proposal": {"action": "propose_query", "sql": "SELECT 1"}})
    assert task_store.get(aid)["attempts"]["bad"]["status"] == "completed"
    monkeypatch.setattr(fetch, "_step", lambda *args: {"ok": True})
    assert fetch.step({**body, "attempt_id": "corrected", "proposal": {"action": "propose_query", "sql": 'SELECT "Ship Mode"'}})["ok"]


def test_invalid_assumption_does_not_poison_unexecuted_sql_as_no_progress(runtime, monkeypatch):
    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    decision = {"decision_id": "d1", "issue": "caliber", "candidates": ["A", "B"], "selected": "A",
                "basis_refs": ["orders.amount"], "reason": "Known field", "affected_tasks": ["t1"],
                "impact": "Amount scope", "unverified": True}
    with task_store.mutate(aid) as state:
        state["assumptions"]["d1"] = decision
    sql = "SELECT SUM(amount) FROM orders"
    rejected = fetch.step({**body, "attempt_id": "bad", "proposal": {
        "action": "propose_query", "sql": sql, "assumptions": [{**decision, "selected": "B"}]}})
    assert rejected["reason"] == "query_error"
    assert not task_store.get(aid)["tasks"]["t1"].get("query_hashes")
    monkeypatch.setattr(fetch.checks, "check_request", lambda _: {"checks": []})
    monkeypatch.setattr(fetch, "_execute_with_retry", lambda _: {"ok": True})
    monkeypatch.setattr(fetch, "_execution_result", lambda *args, **kwargs: {"ok": True, "status": "completed"})
    assert fetch.step({**body, "attempt_id": "fixed", "proposal": {
        "action": "propose_query", "sql": sql, "assumptions": [decision]}})["ok"]


def test_public_retrieval_failure_settles_attempt_and_can_retry(runtime, monkeypatch):
    aid = _start()
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise ConnectionError("connection reset")

    original = fetch.service.build_context
    monkeypatch.setattr(fetch.service, "build_context", broken)
    with pytest.raises(ConnectionError):
        fetch.context({"analysis_id": aid, "attempt_id": "first"})
    assert len(calls) == 2
    assert task_store.get(aid)["attempts"]["first"]["status"] == "completed"
    monkeypatch.setattr(fetch.service, "build_context", original)
    result = fetch.context({"analysis_id": aid, "attempt_id": "retry"})
    assert result["packs"]
    assert fetch.context({"analysis_id": aid, "attempt_id": "retry"}) == result
    assert "packs" not in task_store.get(aid)["attempts"]["retry"]["response"]


def test_deterministic_public_retrieval_failure_does_not_loop_new_attempts(runtime, monkeypatch):
    aid = _start()
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise ValueError("invalid metadata")

    monkeypatch.setattr(fetch.service, "build_context", broken)
    first = fetch.context({"analysis_id": aid, "attempt_id": "first"})
    assert first["retryable"] is False
    assert fetch.model_materials(first)["retryable"] is False
    for index in range(3):
        assert fetch.context({"analysis_id": aid, "attempt_id": f"repeat-{index}"})["phase"] == "closing"
    assert len(calls) == 1
    assert len(task_store.get(aid)["attempts"]) == 1


def test_optional_goal_not_answered_does_not_force_partial(runtime):
    aid = _historical_start({"intent": {"question_raw": "金额", "question_std": "金额", "intent": "analysis",
                                "goals": ["金额", "可选趋势"], "optional_goal_ids": ["g2"]}})["analysis_id"]
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    _plan(aid)
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"].update(status="succeeded", result={"quality": "usable", "evidence_id": "e"})
    assert fetch.finish({"analysis_id": aid})["status"] == "completed"


def test_empty_terminal_analysis_budget_report_is_repeatable(runtime):
    aid = _start()
    with task_store.mutate(aid) as state:
        state.update(status="failed", report=None)
    assert fetch.budget_report(aid, "deadline_exhausted")["status"] == "failed"
    assert fetch.budget_report(aid, "deadline_exhausted")["status"] == "failed"


def test_corrected_report_recomputes_coverage_after_failed_render(runtime, tmp_path):
    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["perspectives"] = {"p": {"perspective_id": "p", "question": "地区金额", "goal_ids": ["g1"],
                                         "required": True, "rationale": "比较"}}
        state["tasks"]["t1"]["spec"]["perspective_ids"] = ["p"]
    assert fetch.finish({"analysis_id": aid})["status"] == "completed"
    revised = fetch.finish({"analysis_id": aid, "report_spec": {
        "sections": [{"conclusion": "east金额30", "perspective_ids": ["p"], "evidence_refs": ["e"]}]}})
    assert revised["status"] == "completed"
    assert revised["perspectives"]["answered"] == 1


def test_interpretation_goal_requires_answered_view_with_valid_task_evidence(runtime, tmp_path):
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate
    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["intent"]["goals"].append("给出建议")
        state["perspectives"] = {"p": {"perspective_id": "p", "question": "建议是什么", "goal_ids": ["g2"],
                                         "required": True, "rationale": "基于地区金额"}}
        state["tasks"]["t1"]["spec"]["perspective_ids"] = ["p"]
    spec = {"analysis_id": aid, "sections": [{"conclusion": "east金额30，优先复核该地区", "perspective_ids": ["p"], "evidence_refs": ["e"]}]}
    assert report_gate(spec, task_store.get(aid))["ok"]
    assert fetch.finish({"analysis_id": aid, "report_spec": spec})["status"] == "completed"
    spec["sections"][0]["evidence_refs"] = ["unrelated"]
    assert not report_gate(spec, task_store.get(aid))["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("effort_name", ["quick", "standard", "deep"])
async def test_analysis_key_snapshots_preserve_history_and_provider_prefix(runtime, monkeypatch, effort_name):
    from copy import deepcopy
    from dataswarm.knowledge.client import analysis_rail as module
    from openjiuwen.core.foundation.llm import UserMessage, AssistantMessage, ToolMessage, ToolCall
    from openjiuwen.core.context_engine.context.context import SessionModelContext
    from openjiuwen.core.context_engine.schema.config import ContextEngineConfig

    aid = _start()
    with task_store.mutate(aid) as state:
        state["analysis_effort"] = effort_name
    messages = [UserMessage(content="前轮补充：排除取消订单"), AssistantMessage(content="初步结论需验证"),
                UserMessage(content="继续比较")]
    from dataswarm.knowledge.engine.analysis import behavior_policy
    import json

    policy_receipt = json.dumps({"behavior_policy": behavior_policy.receipt(task_store.get(aid))}, ensure_ascii=False)
    for index, result in enumerate(["总增量84879.84", "SP贡献18370.11", "日均增长14.66%"]):
        messages.extend([
            AssistantMessage(content="", tool_calls=[ToolCall(id=f"calc{index}", type="function", name="bash", arguments="{}")]),
            ToolMessage(content=result + (policy_receipt if index == 0 else ""), tool_call_id=f"calc{index}"),
        ])
    model_context = SessionModelContext("analysis", "owner", ContextEngineConfig(),
                                        history_messages=messages, processors=[])
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    rail._agent = SimpleNamespace()
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(budget, "model_ticket", lambda *a, **k: "ticket")
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=messages, tools=[], model_context=model_context), extra={})
    await rail.before_model_call(ctx)
    assert "排除取消订单" in str(ctx.inputs.messages)
    assert "初步结论需验证" in str(ctx.inputs.messages)
    assert len(model_context.get_messages()) == 10
    assert len(messages) == 9
    for result in ["总增量84879.84", "SP贡献18370.11", "日均增长14.66%"]:
        assert result in str(ctx.inputs.messages)
    window = SimpleNamespace(context_messages=model_context.get_messages(), tools=[])
    rail._tool_info = SimpleNamespace(name="analysis_task")
    rail._phase_tool_info = lambda _: rail._tool_info
    for mutate in model_context._window_mutators:
        window = await mutate(model_context, window)
    assert "当前分析执行状态" in str(window.context_messages)
    first_prefix = deepcopy(window.context_messages)
    first_tail = window.context_messages[-1].content
    assert window.context_messages[-1].role == "user"  # Never hoisted to provider system instructions.
    assert window.context_messages[-1].metadata["analysis_snapshot"] == aid
    assert not window.context_messages[-1].metadata.get("transient")
    selected = json.loads(first_tail.split("当前分析执行状态：", 1)[1])
    assert selected["analysis_effort"] == effort_name
    assert selected["behavior_policy_version"] == "effort-behavior-v1"
    assert "behavior_policy" not in selected  # Rule receipts stay in their original history position.
    with task_store.mutate(aid) as state:
        state["usage"]["model_calls"] += 1
        state["deadline"] -= 1
    await model_context.add_messages(AssistantMessage(content="继续核实"))
    await rail.before_model_call(ctx)
    # No budget reminder for ordinary model-call consumption or ticking clocks.
    assert ctx.inputs.messages[:len(first_prefix)] == first_prefix
    assert ctx.inputs.messages[-1].content == "继续核实"
    assert len([m for m in model_context.get_messages() if m.metadata.get("analysis_snapshot")]) == 1
    with task_store.mutate(aid) as state:
        state["phase"] = "closing"
    await model_context.add_messages(UserMessage(content="追加的用户条件"))
    await rail.before_model_call(ctx)
    assert ctx.inputs.messages[:len(first_prefix)] == first_prefix
    assert ctx.inputs.messages[-2].content == "追加的用户条件"
    assert ctx.inputs.messages[-1].content != first_tail
    assert ctx.inputs.messages[len(first_prefix) - 1].content == first_tail
    assert len([m for m in model_context.get_messages() if m.metadata.get("analysis_snapshot")]) == 2
    assert json.loads(ctx.inputs.messages[-1].content.split("：", 1)[1])["sequence"] == 2
    from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import _convert_message_schemas

    def wire(items):
        return _convert_message_schemas([m.model_dump(exclude_none=True) for m in items])

    system1, sent1 = wire(first_prefix)
    system2, sent2 = wire(ctx.inputs.messages)
    assert system1 == system2
    assert "当前分析执行状态" not in str(system2)
    assert sent1 == sent2[:len(sent1)]
    assert "当前分析执行状态" in str(sent2[-1])
    from openjiuwen.core.foundation.llm.model_clients.base_model_client import BaseModelClient

    openai1 = BaseModelClient._convert_messages_to_dict(first_prefix)
    openai2 = BaseModelClient._convert_messages_to_dict(ctx.inputs.messages)
    assert openai1 == openai2[:len(openai1)]
    assert all(m["role"] == "user" for m in openai2 if "当前分析执行状态" in str(m.get("content")))
    # Core context serialization retains snapshots; a fresh rail does not emit
    # duplicates merely because its in-memory fields have been recreated.
    recreated = module.AnalysisRuntimeRail("owner")
    recreated.analysis_id, recreated._agent = aid, SimpleNamespace()
    recreated._tool_info = rail._tool_info
    restored = SessionModelContext("analysis", "owner", ContextEngineConfig(), history_messages=[
        type(m).model_validate(m.model_dump()) for m in model_context.get_messages()], processors=[])
    ctx.inputs.model_context = restored
    before = deepcopy(restored.get_messages())
    await recreated.before_model_call(ctx)
    assert restored.get_messages() == before


@pytest.mark.asyncio
async def test_parent_snapshot_only_appends_at_budget_pressure_and_control_changes(runtime, monkeypatch):
    import json
    from copy import deepcopy
    from dataswarm.knowledge.client import analysis_rail as module
    from openjiuwen.core.context_engine.context.context import SessionModelContext
    from openjiuwen.core.context_engine.schema.config import ContextEngineConfig
    from openjiuwen.core.foundation.llm import UserMessage

    aid = _start({"max_query_attempts": 16})
    _plan(aid)
    context = SessionModelContext("analysis", "owner", ContextEngineConfig(),
                                  history_messages=[UserMessage(content="分析金额")], processors=[])
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id, rail._agent = aid, SimpleNamespace()
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(budget, "model_ticket", lambda *_a, **_kw: "ticket")
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=context.get_messages(), tools=[], model_context=context), extra={})
    await rail.before_model_call(ctx)
    initial = deepcopy(context.get_messages())
    for _ in range(2):
        with task_store.mutate(aid) as state:
            state["usage"]["model_calls"] += 1
            state["deadline"] -= 1
        await rail.before_model_call(ctx)
    assert context.get_messages() == initial
    with task_store.mutate(aid) as state:
        state["usage"]["query_attempts"] = 12  # Existing 25% threshold, still exploring.
    await rail.before_model_call(ctx)
    pressure = deepcopy(context.get_messages())
    assert pressure[:len(initial)] == initial and len(pressure) == len(initial) + 1
    latest = json.loads(pressure[-1].content.split("：", 1)[1])
    assert latest["resources"]["remaining_query_attempts"] == 4
    assert latest["resources"]["close_optional_exploration"]
    assert "recovery" not in latest and "behavior_policy" not in latest
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["status"] = "interrupted"
        state["tasks"]["t1"]["last_error"] = {"reason": "worker_interrupted"}
    await rail.before_model_call(ctx)
    changed = deepcopy(context.get_messages())
    assert changed[:len(pressure)] == pressure and len(changed) == len(pressure) + 1
    assert "worker_interrupted" in changed[-1].content
    # Analysis window mutators must not replace a window compacted by the base.
    marker = UserMessage(content="基座已压缩的历史窗口")
    window = SimpleNamespace(context_messages=[marker], tools=[])
    for mutate in context._window_mutators:
        window = await mutate(context, window)
    assert window.context_messages == [marker]
    assert "当前分析执行状态" not in rail._entry_source_text


@pytest.mark.asyncio
async def test_parent_budget_rejection_appends_closing_snapshot_and_accounts_updated_request(runtime, monkeypatch):
    import json
    from copy import deepcopy
    from dataswarm.knowledge.client import analysis_rail as module
    from openjiuwen.core.context_engine.context.context import SessionModelContext
    from openjiuwen.core.context_engine.schema.config import ContextEngineConfig
    from openjiuwen.core.foundation.llm import UserMessage

    aid = _start()
    _plan(aid)
    context = SessionModelContext("analysis", "owner", ContextEngineConfig(),
                                  history_messages=[UserMessage(content="分析金额")], processors=[])
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id, rail._agent = aid, SimpleNamespace()
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    requests = []

    def ticket(_aid, text, **kwargs):
        requests.append((text, kwargs))
        if len(requests) == 1:
            raise budget.BudgetExceeded("model_tokens_exhausted")
        return "closing-ticket"

    monkeypatch.setattr(budget, "model_ticket", ticket)
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=context.get_messages(), tools=[], model_context=context), extra={})
    await rail.before_model_call(ctx)
    history = deepcopy(context.get_messages())
    snapshots = [m for m in history if m.metadata.get("analysis_snapshot")]
    assert len(snapshots) == 2
    values = [json.loads(m.content.split("：", 1)[1]) for m in snapshots]
    assert [v["phase"] for v in values] == ["exploring", "closing"]
    assert values[-1]["closing_reason"] == "model_tokens_exhausted"
    assert requests[-1][1]["delivery"] is True
    assert "model_tokens_exhausted" in requests[-1][0]
    assert requests[0][0] != requests[-1][0]
    assert ctx.extra["analysis_model_ticket"] == "closing-ticket"
    await rail.before_model_call(ctx)
    assert context.get_messages() == history


@pytest.mark.asyncio
async def test_active_fetch_keeps_business_brief_without_copying_worker_materials(runtime, monkeypatch):
    import json
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    rail._agent = SimpleNamespace()
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(budget, "model_ticket", lambda *a, **k: "ticket")
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=[], tools=[],
        model_context=SimpleNamespace(get_messages=lambda: [], _window_mutators=[])), extra={})
    await rail.before_model_call(ctx)
    snapshot = json.loads(ctx.inputs.messages[0].content.split("：", 1)[1])
    assert "materials" not in snapshot["tasks"]["t1"]
    assert snapshot["recovery"]["t1"]["spec"]["query_text"] == "按客户地区汇总订单金额"
    assert "spec" not in snapshot["tasks"]["t1"]
    assert "lease" not in snapshot["tasks"]["t1"]
    assert "fetch-run" in snapshot["next_action"]


@pytest.mark.asyncio
async def test_session_tool_resolves_owned_active_task_lease_but_preserves_invalid_echo(runtime, monkeypatch, tmp_path):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    body = _plan(aid)
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    captured = []
    monkeypatch.setattr(module.runtime_api, "handle", lambda action, payload: captured.append(payload) or {"ok": True})
    await rail.invoke("fetch-step", {"attempt_id": "a", "proposal": {"action": "propose_query", "sql": "SELECT 1"}})
    assert captured[-1]["task_id"] == "t1" and captured[-1]["lease"] == body["lease"]
    await rail.invoke("fetch-step", {"task_id": "t1", "lease": "invalid", "attempt_id": "b", "proposal": {"action": "propose_query", "sql": "SELECT 1"}})
    assert captured[-1]["lease"] == "invalid"
    await rail.invoke("fetch-step", {"attempt_id": "c", "proposal": {"action": "propose_query", "sql": "SELECT 1"}}, task_id="t1")
    assert captured[-1]["task_id"] == "t1"
    assert (await rail.invoke("fetch-step", {"task_id": "other"}, task_id="t1"))["ok"] is False
    _seed_delivery_evidence(aid, tmp_path)
    calls = len(captured)
    repeated = await rail.invoke("fetch-step", {"task_id": "t1", "attempt_id": "repeated",
        "proposal": {"action": "propose_query", "sql": "SELECT 2"}})
    assert repeated["status"] == "completed" and repeated["result"]["evidence_id"] == "e"
    assert len(captured) == calls


@pytest.mark.asyncio
async def test_final_tool_window_keeps_tools_unchanged_across_phases(runtime, monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    _plan(aid)
    rail = module.AnalysisRuntimeRail("owner")
    rail.init(SimpleNamespace(ability_manager=SimpleNamespace(add_ability=lambda *a: None)))
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    mutators = []
    ctx = SimpleNamespace(inputs=SimpleNamespace(tools=[], model_context=SimpleNamespace(_window_mutators=mutators)))
    rail._configure_analysis_request(ctx)
    window = SimpleNamespace(tools=[rail._tool_info, SimpleNamespace(name="unrelated")])
    await mutators[-1](None, window)
    assert [t.name for t in window.tools] == ["analysis_task", "unrelated"]
    from copy import deepcopy

    before = deepcopy(window.tools[0].parameters)
    assert "finish" in before["properties"]["action"]["enum"]
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"].update(status="succeeded", result={"quality": "usable"})
    await mutators[-1](None, window)
    assert window.tools[0].parameters == before


@pytest.mark.asyncio
async def test_analysis_start_keeps_the_final_window_not_intermediate_input_tools(runtime, monkeypatch):
    from copy import deepcopy
    from dataswarm.knowledge.client import analysis_rail as module

    rail = module.AnalysisRuntimeRail("owner")
    rail.init(SimpleNamespace(ability_manager=SimpleNamespace(add_ability=lambda *a: None)))
    rail._analysis_skill_loaded = True
    context = SimpleNamespace(_window_mutators=[])
    ctx = SimpleNamespace(inputs=SimpleNamespace(tools=[SimpleNamespace(name="intermediate")],
        messages=[], model_context=context), extra={})
    await rail.before_model_call(ctx)
    window = SimpleNamespace(tools=[SimpleNamespace(name="read_file"), rail._tool_info])
    for mutate in context._window_mutators:
        window = await mutate(context, window)
    frozen = deepcopy(window.tools)
    rail.analysis_id = "created-analysis"
    rail._configure_analysis_request(ctx)
    window.tools = [SimpleNamespace(name="different-stage-tool")]
    for mutate in context._window_mutators:
        window = await mutate(context, window)
    assert [t.name for t in window.tools] == ["read_file", "analysis_task"]
    assert window.tools[1].parameters == frozen[1].parameters


@pytest.mark.asyncio
async def test_report_file_input_stays_owned_and_uses_the_same_gate(runtime, monkeypatch, tmp_path):
    import json
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr("dataswarm.knowledge.engine.analysis.session_runtime.get_user_workspace_dir", lambda: tmp_path)
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    folder = tmp_path / "artifact" / "analysis" / aid
    folder.mkdir(parents=True)
    draft = folder / "draft.json"
    draft.write_text(
        json.dumps(
            {
                "sections": [
                    {
                        "title": "Scale",
                        "conclusion": "30",
                        "evidence_refs": ["e"],
                        "chart": {"type": "bar", "x": "region", "y": "total"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rendered = []
    monkeypatch.setattr(fetch, "render_report", lambda _aid, spec: rendered.append(spec) or {"validation": "passed"})
    result = await rail.invoke("finish", {"report_spec_path": str(draft)})
    assert result["validation"] == "passed" and rendered[0]["sections"][0]["conclusion"] == "30"
    assert (await rail.invoke("finish", {"report_spec_path": str(tmp_path / "outside.json")}))["ok"] is False
    draft.write_text(json.dumps({"sections": [{"evidence_refs": ["invented"]}]}))
    assert (await rail.invoke("finish", {"report_spec_path": str(draft)}))["reason"] == "report_validation"
    draft.write_text('{"title": "bad" "sections": []}', encoding="utf-8")
    # Keep this test on the JSON-error branch; repair behavior is covered separately.
    monkeypatch.setattr("dataswarm.knowledge.engine.analysis.session_runtime.repair_json_arguments", lambda _: (None, None))
    rejected = await rail.invoke("finish", {"report_spec_path": str(draft)})
    assert rejected["reason"] == "invalid_json"
    assert rejected["errors"][0]["line"] == 1 and rejected["errors"][0]["column"] > 1
    assert rejected["errors"][0]["path"] == "report_spec_path"
    rejected = await rail.invoke("finish", {"report_spec": {"sections": [{
        "title": "Scale", "conclusion": "30", "evidence_refs": ["e"],
        "chart": {"type": "line", "x": ["month"], "y": "amount"}}]}})
    assert rejected["reason"] == "report_validation"
    assert "sections[0]" in str(rejected["errors"]) and "chart.x" in str(rejected["errors"])
    assert rejected["available_evidence"] == ["e"]


def test_rule_requires_actual_predicate_not_column_mention_or_or():
    import sqlglot
    from dataswarm.knowledge.engine.analysis.rule_checks import _filter_present

    rule = {"field": "orders.status", "operator": "=", "value": "paid"}
    assert _filter_present(sqlglot.parse_one("SELECT amount FROM orders WHERE status='paid' AND amount>0"), rule, "mysql")
    assert not _filter_present(sqlglot.parse_one("SELECT status FROM orders"), rule, "mysql")
    assert not _filter_present(sqlglot.parse_one("SELECT amount FROM orders WHERE status='paid' OR amount>0"), rule, "mysql")


def test_trace_is_read_only_and_redacts_connection_details(runtime):
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis import trace_view

    aid = _start()
    state = task_store.get(aid)
    state["context"] = {"db_ref": "mysql://secret:password@host/db", "comment": "mysql://secret:password@host/db"}
    before = deepcopy(state)
    result = trace_view.detail(state)
    assert state == before
    assert "secret" not in str(result)
    assert "db_ref" not in result["context"]


def test_report_gate_returns_independent_structural_errors_in_one_pass(runtime, tmp_path):
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    spec = {"analysis_id": aid, "summary": "这是一段字符串，不是对象数组",
            "sections": [{"title": "结构错误", "evidence_refs": ["e"], "data_evidence_ref": "other"}]}
    errors = report_gate(spec, task_store.get(aid))["errors"]
    assert any(error.startswith("summary") for error in errors)
    assert any("data_evidence_ref 必须是 evidence_refs 之一" in error for error in errors)
    assert len(errors) == len(set(errors))


def test_report_gate_returns_identity_and_structure_errors_together(runtime):
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    aid = _start()
    spec = {"analysis_id": "other-analysis", "summary": "这是一段字符串，不是对象数组",
            "sections": [{"title": "x", "evidence_refs": []}]}
    errors = report_gate(spec, task_store.get(aid))["errors"]
    assert any("analysis_id" in error for error in errors)
    assert any(error.startswith("summary") for error in errors)


def test_report_recovery_returns_chart_and_evidence_errors_together(runtime, tmp_path):
    from dataswarm.knowledge.engine.analysis.report_recovery import prepare

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    spec = {"analysis_id": aid, "sections": [{"title": "结构合法但证据不可用", "evidence_refs": ["missing"]}]}
    response = prepare(aid, spec)
    assert not response["ok"]
    joined = "\n".join(response["errors"])
    assert "至少需要1张" in joined
    assert "证据不可用" in joined


def test_report_recovery_reports_each_structural_error_once(runtime, tmp_path):
    from dataswarm.knowledge.engine.analysis.report_recovery import prepare

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    spec = {"analysis_id": aid, "summary": "这是一段字符串，不是对象数组",
            "sections": [{"title": "结构错误", "evidence_refs": ["e"], "data_evidence_ref": "other"}]}
    response = prepare(aid, spec)
    assert not response["ok"]
    assert len(response["errors"]) == len(set(response["errors"]))


def test_report_rejects_failed_or_unknown_evidence(runtime):
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    aid = _start()
    _plan(aid)
    spec = {"analysis_id": aid, "sections": [{"title": "test", "evidence_refs": ["made-up"]}]}
    assert not report_gate(spec, task_store.get(aid))["ok"]


def test_report_ignores_currency_of_unrelated_recall_candidates(runtime):
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    aid = _start()
    state = task_store.get(aid)
    state["context"] = {"packs": {"metrics_candidates": [{"definition": {"unit": "USD"}}]}}
    spec = {"analysis_id": aid, "summary": [{"text": "销售额100元", "evidence_refs": ["test"]}],
            "sections": [{"title": "金额", "evidence_refs": ["test"]}]}
    gate = report_gate(spec, state)
    assert not any("USD" in error for error in gate["errors"])
    spec["summary"][0]["text"] = "销售额100美元"
    assert not any("USD" in error for error in report_gate(spec, state)["errors"])


def test_finish_counts_report_advice_goal_without_new_fetch(runtime, tmp_path):
    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["intent"]["goals"].append("给出建议")
    report = fetch.finish({"analysis_id": aid, "report_spec": {
        "sections": [{"conclusion": "东部金额30", "evidence_refs": ["e"]}],
        "actions": [{"text": "核对东部增长来源", "goal_ids": ["g2"], "evidence_refs": ["e"]}]}})
    assert report["status"] == "completed" and report["missing_goals"] == []


@pytest.mark.parametrize("references", ["e-1", ["e_1"], ["e-1"]])
def test_finish_normalizes_report_goals_and_rebuild_keeps_links(runtime, tmp_path, references):
    from dataswarm.knowledge.engine.analysis.report_validation import report_gate

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["intent"]["goals"].append("给出建议")
        state["tasks"]["t1"]["result"]["evidence_id"] = "e-1"
    spec = {"analysis_id": aid, "sections": [{"title": "金额", "conclusion": "30", "evidence_refs": ["e-1"]}],
            "actions": {"text": "核对地区差异", "goal_ids": "g2", "evidence_refs": references}}
    gate = report_gate(spec, task_store.get(aid))
    assert gate["ok"] and gate["status"] == "completed"
    assert fetch.finish({"analysis_id": aid, "report_spec": spec})["status"] == "completed"
    assert task_store.get(aid)["report_spec"]["actions"][0]["evidence_refs"] == ["e-1"]
    assert fetch._refresh_finished_report(aid)["status"] == "completed"


def test_report_rebuild_keeps_goals_only_while_their_evidence_is_valid(runtime, tmp_path):
    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["intent"]["goals"].append("Advice")
    spec = {"sections": [{"title": "Amount", "conclusion": "30", "evidence_refs": ["e"]}],
            "actions": [{"text": "Review difference", "goal_ids": ["g2"], "evidence_refs": ["e"]}]}
    assert fetch.finish({"analysis_id": aid, "report_spec": spec})["status"] == "completed"
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["result"]["quality"] = "stale"
    rebuilt = fetch._refresh_finished_report(aid)
    assert rebuilt["status"] == "failed" and rebuilt["missing_goals"] == ["g1", "g2"]


def test_legacy_report_rebuild_reads_owned_renderer_input(runtime, tmp_path):
    import json

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["intent"]["goals"].append("Advice")
    spec = {"actions": [{"text": "Review difference", "goal_ids": ["g2"], "evidence_refs": ["e"]}]}
    fetch.finish({"analysis_id": aid, "report_spec": spec})
    folder = fetch._artifact_dir(aid, "report").parent
    (folder / "report_input.json").write_text(json.dumps(spec), encoding="utf-8")
    with task_store.mutate(aid) as state:
        state.pop("report_spec")
    assert fetch._refresh_finished_report(aid)["status"] == "completed"


@pytest.mark.parametrize("provided,expected", [(None, "completed"), ({"status": "partial"}, "partial"), ({}, "partial")])
def test_finish_recompute_uses_saved_spec_only_when_field_is_absent(runtime, tmp_path, provided, expected):
    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    with task_store.mutate(aid) as state:
        state["intent"]["goals"].append("Advice")
    spec = {"actions": [{"text": "Review difference", "goal_ids": ["g2"], "evidence_refs": ["e"]}]}
    fetch.finish({"analysis_id": aid, "report_spec": spec})
    with task_store.mutate(aid) as state:
        state["report"]["validation"] = "invalidated"
    payload = {"analysis_id": aid}
    if provided is not None:
        payload["report_spec"] = provided
    report = fetch.finish(payload)
    assert report["status"] == expected
    assert ("g2" in report["missing_goals"]) == (provided is not None)


def test_duplicate_compiler_tasks_share_execution_and_goal_coverage(runtime):
    aid = _start()
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    task = {"task_id": "one", "query_text": "same", "purpose": "same", "goal_ids": ["g1"],
            "source_id": "src", "expected_output": "same"}
    result = fetch.submit_plan({"analysis_id": aid, "tasks": [task, {**task, "task_id": "two"}]})
    assert len(result["tasks"]) == 1
    assert result["reused_tasks"] == {"two": "one"}
    assert len(task_store.get(aid)["tasks"]) == 1


def test_sql_examples_require_same_source_definition_and_structure():
    import json
    from dataswarm.knowledge.engine.analysis.sql_examples import features, match

    sql = "SELECT region,SUM(amount) FROM orders GROUP BY region"
    task = {"source_id": "src", "reference_metrics": ["sales"]}
    record = {"validated_status": "verified", "source_id": "src", "dialect": "mysql",
              "schema_snapshot_id": "s1", "metric_keys_json": '["sales"]', "revision_ids_json": '["r1"]',
              "verified_id": "sample", "sql_text": sql, "feature_json": json.dumps(features(sql))}
    kwargs = {"dialect": "mysql", "revision_ids": ["r1"], "snapshot_id": "s1", "requirements": features(sql)}
    assert match(task, [record], **kwargs)[0]["sample_id"] == "sample"
    assert not match(task, [{**record, "source_id": "other"}], **kwargs)
    assert not match(task, [record], **{**kwargs, "revision_ids": ["r2"]})
    assert not match({**task, "selected_metrics": ["sales"]}, [record], **kwargs)


def test_delegated_task_gets_lease_and_isolated_context(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import worker
    from dataswarm.knowledge.engine.analysis.contracts import FetchAction

    aid = _start()
    body = _plan(aid, execution_hint="delegate")
    observed = []

    class Provider(_WorkerProviderStub):
        output_budget = max_tokens = 4000
        timeout_s = 60

        def generate_typed(self, prompt, schema, **kwargs):
            self.before_request(prompt)
            observed.append(prompt)
            self.last_completion = SimpleNamespace(input_tokens=100, output_tokens=20)
            return FetchAction(action="cannot_execute", reason="已核对材料，缺少可用口径")

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    result = worker.run(body)
    assert result["status"] == "failed"
    assert "按客户地区汇总订单金额" in observed[0]
    assert "chat_history" not in observed[0]
    assert task_store.get(aid)["usage"]["model_calls"] == 1
    assert task_store.get(aid)["usage"]["model_tokens"] == 120


@pytest.mark.asyncio
@pytest.mark.parametrize("has_verified", [True, False])
async def test_two_report_repairs_then_real_partial_artifacts(runtime, monkeypatch, tmp_path, has_verified):
    from dataswarm.knowledge.client import analysis_rail as module

    aid = _start()
    _plan(aid)
    _seed_delivery_evidence(aid, tmp_path)
    # Put the owned CSV inside the analysis folder, matching live storage.
    from shutil import copy2

    folder = Path(fetch._artifact_dir(aid, "report")).parent
    folder.mkdir(parents=True, exist_ok=True)
    copy2(tmp_path / "evidence.csv", folder / "evidence.csv")
    with task_store.mutate(aid) as current:
        current["tasks"]["t1"]["result"]["artifact"] = str(folder / "evidence.csv")
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(module, "get_session_metadata", lambda _: {})
    monkeypatch.setattr(workspace_context, "set_current", lambda _: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _: None)
    monkeypatch.setattr(fetch, "get_user_workspace_dir", lambda: tmp_path)
    spec = {
        "title": "部分交付",
        "sections": [
            {
                "title": "已核验",
                "conclusion": "east金额30",
                "evidence_refs": ["e"],
                "chart": {"type": "bar", "x": "region", "y": "total"},
            },
            {"title": "缺少关联", "conclusion": "待确认的金额99", "evidence_refs": ["unknown"]},
        ],
    }
    if not has_verified:
        spec["sections"] = spec["sections"][1:]
    for number in (1, 2):
        result = await rail.invoke("finish", {"report_spec": spec})
        assert not result["ok"] and result["revision"] == number
    # Recreating the rail does not reset the durable limit.
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    result = await rail.invoke("finish", {"report_spec": spec})
    assert result.get("validation") == "passed", result
    assert result["status"] == "partial"
    for name in ("html_path", "md_path"):
        text = Path(result[name]).read_text("utf-8")
        assert "待核验" in text and "待确认的金额99" in text
        assert ("east金额30" in text) == has_verified
    state = task_store.get(aid)
    assert state["report_recovery"]["failed_submissions"] == 3
    assert state["report"]["recovery"]["exhausted"]
