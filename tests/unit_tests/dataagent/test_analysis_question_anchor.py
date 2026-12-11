# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Semantic-first interpretation, immutable intent and bounded question reminders."""
from copy import deepcopy
from contextlib import nullcontext
from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import contracts, fetch_service as fetch, runtime_api, task_store, trace_view
from dataswarm.knowledge.engine.analysis.handoff import acceptance_ledger, question_anchor, runtime_status
from tests.unit_tests.dataagent import test_analysis_task_execution as execution_tests

runtime = execution_tests.runtime


def _intent(question="比较金额"):
    return {"question_raw": question, "question_std": "按发布定义比较金额", "intent": "analysis",
            "goals": ["比较金额"], "unknowns": ["金额单位与时间归属待确认"]}


def _task(**changes):
    return {"task_id": "t1", "query_text": "比较金额", "purpose": "回答金额比较", "goal_ids": ["g1"],
            "source_id": "src", "expected_output": "可比金额", **changes}


def test_retrieve_original_question_before_any_intent_or_plan(runtime):
    aid = runtime_api.handle("start", {"question_raw": "比较金额"})["analysis_id"]
    state = task_store.get(aid)
    assert state["intent"] is None and state["tasks"] == {}
    trace = trace_view.detail(state)
    assert trace["intent"] is None and trace["question"] == "比较金额"
    assert question_anchor(state) == {"question_raw": "比较金额"}
    assert "question_anchor" not in runtime_status(state)
    with pytest.raises(ValueError, match="public context"):
        fetch.submit_plan({"analysis_id": aid, "intent": _intent(), "tasks": [_task()]})
    runtime_api.handle("context", {"analysis_id": aid, "attempt_id": "public"})
    assert runtime[1][0][0] == "比较金额"
    assert task_store.get(aid)["intent"] is None
    runtime_api.handle("submit-plan", {"analysis_id": aid, "intent": _intent(), "tasks": [_task()]})
    state = task_store.get(aid)
    assert state["intent"]["question_std"] == "按发布定义比较金额"
    stages = [event["stage"] for event in state["events"]]
    assert stages.index("retrieval") < stages.index("intent") < stages.index("planning")
    assert len(state["tasks"]) == 1


def test_retrieval_failure_keeps_request_and_never_creates_an_intent(runtime, monkeypatch):
    aid = fetch.start({"question_raw": "比较金额"})["analysis_id"]

    def unavailable(*_args, **_kwargs):
        raise ValueError("invalid source context")

    monkeypatch.setattr(fetch.service, "build_context", unavailable)
    failed = fetch.context({"analysis_id": aid, "attempt_id": "failed"})
    assert failed["reason"] == "retrieval_failed" and failed["retryable"] is False
    state = task_store.get(aid)
    assert state["intent"] is None and state["context"] is None and state["phase"] == "closing"
    assert trace_view.detail(state)["question"] == "比较金额"
    assert fetch.finish({"analysis_id": aid})["status"] == "failed"


def test_intent_and_plan_commit_atomically_and_saved_intent_cannot_change(runtime):
    aid = fetch.start({"question_raw": "比较金额"})["analysis_id"]
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    initial = task_store.get(aid)
    with pytest.raises(ValueError, match="unknown goal"):
        fetch.submit_plan({"analysis_id": aid, "intent": _intent(), "tasks": [_task(goal_ids=["g99"])]})
    assert task_store.get(aid) == initial
    with pytest.raises(ValueError, match="首次submit-plan"):
        fetch.submit_plan({"analysis_id": aid, "tasks": [_task()]})
    with pytest.raises(ValueError, match="question_raw"):
        fetch.submit_plan({"analysis_id": aid, "intent": _intent("另一个问题"), "tasks": [_task()]})
    fetch.submit_plan({"analysis_id": aid, "intent": _intent(), "tasks": [_task()]})
    saved = task_store.get(aid)
    changed = {**_intent(), "goals": ["另一个目标"]}
    with pytest.raises(ValueError, match="不支持修改"):
        fetch.submit_plan({"analysis_id": aid, "intent": changed, "tasks": [_task()]})
    assert task_store.get(aid) == saved
    fetch.submit_plan({"analysis_id": aid, "intent": _intent(), "tasks": [_task()]})
    fetch.submit_plan({"analysis_id": aid, "tasks": [_task(acceptance=["给出可比金额"])]})
    assert task_store.get(aid)["usage"] == saved["usage"]
    assert task_store.get(aid)["deadline"] == saved["deadline"]
    assert len(task_store.get(aid)["tasks"]) == 1


def test_revision_conflict_does_not_publish_half_an_intent(runtime, monkeypatch):
    aid = fetch.start({"question_raw": "比较金额"})["analysis_id"]
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    before = task_store.get(aid)["usage"]["tools"]
    original = fetch._plan_candidate

    def concurrent_change(candidate, body):
        result = original(candidate, body)
        with task_store.mutate(aid) as current:
            current["usage"]["tools"] += 1
        return result

    monkeypatch.setattr(fetch, "_plan_candidate", concurrent_change)
    with pytest.raises(ValueError, match="changed during validation"):
        fetch.submit_plan({"analysis_id": aid, "intent": _intent(), "tasks": [_task()]})
    state = task_store.get(aid)
    assert state["intent"] is None and state["tasks"] == {}
    assert state["usage"]["tools"] == before + 1


def test_no_intent_can_close_and_historical_intent_can_still_be_read(runtime):
    from dataswarm.knowledge.engine.analysis import lifecycle

    aid = fetch.start({"question_raw": "比较金额"})["analysis_id"]
    with pytest.raises(ValueError, match="首次intent"):
        fetch.dispatch({"analysis_id": aid})
    with task_store.mutate(aid) as state:
        lifecycle.transition(state, "exploration_time_reserved")
    closed = runtime_api.handle("submit-plan", {"analysis_id": aid, "intent": _intent(), "tasks": [_task()]})
    assert closed["status"] == "closing" and closed["question_anchor"]["question_raw"] == "比较金额"
    assert fetch.finish({"analysis_id": aid})["status"] == "failed"
    state = task_store.get(aid)
    state.pop("request")
    state["intent"] = contracts.IntentSpec.model_validate(_intent()).model_dump()
    assert question_anchor(state) == {"question_raw": "比较金额"}
    assert trace_view.detail(state)["question"] == "比较金额"


def test_ledger_contains_only_current_necessary_work():
    state = {"intent": _intent(), "tasks": {"t1": {"spec": {**_task(), "acceptance": ["可比金额"]},
        "status": "succeeded", "completion": {"status": "completed", "remaining_questions": []},
        "results": [{"evidence_id": "e1", "quality": "usable", "checks": []}]}}}
    state["tasks"]["extra"] = deepcopy(state["tasks"]["t1"])
    state["tasks"]["extra"]["spec"]["scope"] = "exploration"
    state["tasks"]["old"] = {**deepcopy(state["tasks"]["t1"]), "replacement_id": "t1"}
    assert acceptance_ledger(state) == [{"task_id": "t1", "scope": "core", "status": "succeeded",
        "completion": "completed", "acceptance": ["可比金额"], "remaining_questions": []}]


@pytest.mark.asyncio
async def test_session_start_returns_semantics_and_question_before_intent(runtime, monkeypatch):
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    rail = AnalysisRuntimeRail("owner")
    rail._analysis_skill_loaded = True
    monkeypatch.setattr(rail, "_data_workspace_scope", nullcontext)
    result = await rail.invoke("start", {"question_raw": "比较金额"})
    assert result["context"]["packs"]["schema_tables"]
    assert result["question_anchor"] == {"question_raw": "比较金额"}
    assert task_store.get(rail.analysis_id)["intent"] is None
    before = task_store.get(rail.analysis_id)
    rejected = await rail.invoke("start", {"question_raw": "比较金额"})
    assert rejected["reason"] == "ENTRY_ALREADY_RUNNING"
    assert task_store.get(rail.analysis_id) == before
    monkeypatch.setattr(rail._fetch_batch, "submit", lambda *_a, **_k: None)
    monkeypatch.setattr(rail._fetch_batch, "collect", lambda *_a, **_k:
                        {"fetch_results": [], "pending_task_ids": []})
    planned = await rail.invoke("submit-plan", {"intent": _intent(), "tasks": [_task()]})
    assert planned["ok"] is True
    assert task_store.get(rail.analysis_id)["intent"]["goals"] == ["比较金额"]
    assert task_store.get(rail.analysis_id)["tasks"]["t1"]["status"] == "running"


def test_finish_preparation_has_one_owner(runtime, monkeypatch):
    from dataswarm.knowledge.engine.analysis import report_recovery

    aid = fetch.start({"question_raw": "比较金额"})["analysis_id"]
    calls = []
    monkeypatch.setattr(report_recovery, "prepare", lambda _aid, spec:
                        calls.append(spec) or {"ok": True, "spec": spec})
    monkeypatch.setattr(fetch, "finish", lambda body: {"ok": True})
    body = {"analysis_id": aid, "report_spec": {"sections": [{"conclusion": "已有结果"}]}}
    assert runtime_api.handle("finish", body)["ok"]
    assert len(calls) == 1
    assert runtime_api.handle("finish", body, prepare_report=False)["ok"]
    assert len(calls) == 1


def test_result_collection_reminds_but_status_does_not_repeat(runtime, monkeypatch):
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    aid = fetch.start({"question_raw": "比较金额"})["analysis_id"]
    fetch.context({"analysis_id": aid, "attempt_id": "public"})
    fetch.submit_plan({"analysis_id": aid, "intent": _intent(), "tasks": [_task()]})
    rail = AnalysisRuntimeRail("owner")
    rail.analysis_id = aid
    monkeypatch.setattr(rail._fetch_batch, "collect", lambda *_a, **_k:
                        {"fetch_results": [{"task_id": "t1", "status": "completed"}], "pending_task_ids": []})
    assert rail._collect_workers()["question_anchor"] == {"question_raw": "比较金额"}
    assert "question_anchor" not in runtime_status(task_store.get(aid))


@pytest.mark.asyncio
async def test_session_closing_before_first_plan_does_not_dispatch_or_invent_intent(runtime, monkeypatch):
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail
    from dataswarm.knowledge.engine.analysis import lifecycle

    rail = AnalysisRuntimeRail("owner")
    rail._analysis_skill_loaded = True
    monkeypatch.setattr(rail, "_data_workspace_scope", nullcontext)
    await rail.invoke("start", {"question_raw": "比较金额"})
    with task_store.mutate(rail.analysis_id) as state:
        lifecycle.transition(state, "exploration_time_reserved")
    monkeypatch.setattr(fetch, "dispatch", lambda *_a, **_k: pytest.fail("closing cannot dispatch"))
    result = await rail.invoke("submit-plan", {"intent": _intent(), "tasks": [_task()]})
    assert result["phase"] == "closing"
    assert result["question_anchor"] == {"question_raw": "比较金额"}
    state = task_store.get(rail.analysis_id)
    assert state["intent"] is None and state["tasks"] == {}


@pytest.mark.asyncio
async def test_session_retrieval_failure_keeps_failure_instead_of_prompting_plan(runtime, monkeypatch):
    from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail

    def unavailable(*_args, **_kwargs):
        raise ValueError("invalid source context")

    monkeypatch.setattr(fetch.service, "build_context", unavailable)
    rail = AnalysisRuntimeRail("owner")
    rail._analysis_skill_loaded = True
    monkeypatch.setattr(rail, "_data_workspace_scope", nullcontext)
    result = await rail.invoke("start", {"question_raw": "比较金额"})
    assert result["ok"] is False and result["retryable"] is False
    assert result["reason"] == "retrieval_failed"
    assert "submit-plan" not in result["next_action"]
    assert task_store.get(rail.analysis_id)["intent"] is None


def test_http_runtime_keeps_semantics_first_and_rejects_intent_updates(runtime):
    from dataswarm.knowledge.engine.analysis import api

    def post(action, payload):
        body = json.dumps({"action": action, "payload": payload}).encode("utf-8")
        responses = []
        handler = SimpleNamespace(headers={"Content-Length": str(len(body))}, rfile=BytesIO(body),
                                  _write_json=lambda status, result: responses.append((status, result)))
        api.handle_post(handler, SimpleNamespace(path="/api/dataagent/analysis/runtime"))
        return responses[0]

    status, started = post("start", {"question_raw": "比较金额"})
    assert status == 200
    aid = started["analysis_id"]
    status, trace = post("status", {"analysis_id": aid})
    assert status == 200 and trace["intent"] is None and trace["question"] == "比较金额"
    assert post("context", {"analysis_id": aid, "attempt_id": "public"})[0] == 200
    assert post("submit-plan", {"analysis_id": aid, "intent": _intent(), "tasks": [_task()]})[0] == 200
    saved = task_store.get(aid)
    for field, value in (("question_std", "改写后的理解"), ("conditions", {"time": "other"}),
                         ("unknowns", []), ("goals", ["另一个目标"])):
        changed = {**_intent(), field: value}
        status, rejected = post("submit-plan", {"analysis_id": aid, "intent": changed, "tasks": [_task()]})
        assert status == 400 and "不支持修改" in rejected["detail"]
        assert task_store.get(aid) == saved
    status, rejected = post("finish", {"analysis_id": aid, "prepare_report": False})
    assert status == 400 and "unsupported action fields" in rejected["detail"]
