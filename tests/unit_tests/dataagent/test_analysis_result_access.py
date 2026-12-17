# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real evidence-file paging, cross-task citation and partial answer regressions."""
from copy import deepcopy
import json

import pytest

from dataswarm.knowledge.engine.analysis import evidence, fetch_service as fetch, runtime_api, task_store
from dataswarm.knowledge.engine.analysis.contracts import TaskSpec
from tests.unit_tests.dataagent.test_analysis_task_execution import (  # noqa: F401
    runtime, _start, _plan, _worker_wire_provider,
)


def _save(body, rows, columns=None, name="saved"):
    spec = TaskSpec.model_validate(task_store.get(body["analysis_id"])["tasks"][body["task_id"]]["spec"])
    return fetch._complete({**body, "attempt_id": name}, spec, "SELECT saved",
        {"columns": columns or ["account", "value"], "rows": rows, "row_count": len(rows)}, "usable")["result"]


def _setup():
    aid = _start()
    body = _plan(aid)
    fetch.prepare({**body, "attempt_id": "prepare"})
    return aid, body


def test_parent_and_worker_read_full_files_in_pages_without_new_queries(runtime):  # noqa: F811
    aid, body = _setup()
    first = _save(body, [[f"a{i}", i] for i in range(48)], name="first")
    second = _save(body, [[f"b{i}", i + 10] for i in range(10)], name="second")
    before = task_store.get(aid)
    request = {"analysis_id": aid, "read_requests": [
        {"evidence_id": first["evidence_id"], "columns": ["account"], "offset": 5, "limit": 20},
        {"evidence_id": second["evidence_id"]}]}
    answer = runtime_api.handle("read-results", request)
    assert task_store.get(aid) == before  # Parent read is read-only, also after delivery.
    page = answer["inputs"][0]
    assert page["rows"] == [{"account": f"a{i}"} for i in range(5, 25)]
    assert page["next_offset"] == 25 and page["read_truncation"]["reasons"] == ["row_limit"]
    assert len(answer["inputs"][1]["rows"]) == 10 and answer["inputs"][1]["next_offset"] is None
    rest = fetch.step({**body, "attempt_id": "inspect", "proposal": {"action": "inspect_result",
        "read_requests": [{"evidence_id": first["evidence_id"], "offset": 25, "limit": 30}]}})
    assert len(rest["inputs"][0]["rows"]) == 23 and not rest["inputs"][0]["has_more"]
    assert task_store.get(aid)["usage"]["sql"] == before["usage"]["sql"]
    assert task_store.get(aid)["usage"]["query_attempts"] == before["usage"]["query_attempts"]
    with task_store.mutate(aid) as state:
        state.update(status="partial", phase="delivered")
    assert runtime_api.handle("read-results", request)["inputs"][0]["next_offset"] == 25


def test_read_default_twenty_rows_preserves_long_cells_and_can_continue(runtime):  # noqa: F811
    aid, body = _setup()
    text = 'x' * 6500
    record = _save(body, [[f'a{i}', text] for i in range(25)])
    reply = runtime_api.handle('read-results', {'analysis_id': aid, 'read_requests': [
        {'evidence_id': record['evidence_id']}]})['inputs'][0]
    assert len(reply['rows']) == 20 and reply['next_offset'] == 20
    assert all(row['value'] == text for row in reply['rows'])
    rest = runtime_api.handle('read-results', {'analysis_id': aid, 'read_requests': [
        {'evidence_id': record['evidence_id'], 'offset': reply['next_offset']}]})['inputs'][0]
    assert len(rest['rows']) == 5 and rest['next_offset'] is None
    assert rest['rows'][-1] == {'account': 'a24', 'value': text}


@pytest.mark.parametrize("change", ["hash", "version", "unknown", "column", "offset", "workspace"])
def test_read_rejects_invalid_evidence_and_request(runtime, monkeypatch, change):  # noqa: F811
    from dataswarm.knowledge.engine.common import workspace_context

    aid, body = _setup()
    record = _save(body, [["a", 1]])
    request = {"evidence_id": record["evidence_id"]}
    if change == "hash":
        from pathlib import Path
        Path(record["artifact"]).write_text("account,value\na,9\n", encoding="utf-8")
    elif change == "version":
        monkeypatch.setattr(evidence, "version_issues", lambda *_: ["revoked"])
    elif change == "unknown":
        request["evidence_id"] = "other-analysis-result"
    elif change == "column":
        request["columns"] = ["missing"]
    elif change == "offset":
        request["offset"] = 3
    else:
        ctx = deepcopy(runtime[0])
        ctx.workspace_id = "other"
        monkeypatch.setattr(workspace_context, "current_workspace", lambda: ctx)
    with pytest.raises(ValueError):
        runtime_api.handle("read-results", {"analysis_id": aid, "read_requests": [request]})


def test_cross_task_citation_binds_without_query_and_invalidates_with_source(runtime):  # noqa: F811
    aid, body = _setup()
    source = _save(body, [["a", 30]])
    with task_store.mutate(aid) as state:
        sibling = deepcopy(state["tasks"]["t1"])
        sibling.update(results=[], result={}, findings=[], rounds=0)
        sibling["spec"].update(task_id="consumer", required_outputs=[{"output_id": "total", "description": "金额",
            "checks": [{"kind": "nonempty"}]}])
        state["tasks"]["consumer"] = sibling
    consumer = {**body, "task_id": "consumer"}
    before = task_store.get(aid)["usage"].copy()
    read = fetch.step({**consumer, "attempt_id": "inspect-source", "proposal": {"action": "inspect_result",
        "evidence_refs": [source["evidence_id"]]}})
    assert read["inputs"][0]["rows"] == [{"account": "a", "value": "30"}]
    done = fetch.step({**consumer, "attempt_id": "cite", "proposal": {"action": "complete_task",
        "reason": "已核实金额30", "evidence_refs": [source["evidence_id"]], "deliverable_bindings": [
            {"output_id": "total", "evidence_id": source["evidence_id"], "fields": {}}]}})
    assert done["status"] == "completed" and done["completion"]["status"] == "completed"
    state = task_store.get(aid)
    task = state["tasks"]["consumer"]
    assert evidence.usable(task) and task["completion"]["summary"] == "已核实金额30"
    alias = task["results"][0]
    assert alias["artifact"] == source["artifact"] and alias["input_evidence_refs"] == [source["evidence_id"]]
    assert alias["computation"]["input_hashes"] == {source["evidence_id"]: source["artifact_hash"]}
    assert task["deliverable_bindings"][0]["evidence_id"] == alias["evidence_id"]
    assert state["usage"]["query_attempts"] == before["query_attempts"]
    with task_store.mutate(aid) as state:
        state["tasks"]["t1"]["results"][0]["quality"] = "stale"
    assert alias["evidence_id"] not in evidence.available(task_store.get(aid))


def test_worker_can_read_cross_source_but_cite_stays_task_scoped(runtime):  # noqa: F811
    """多源开放探索：worker 跨源读（inspect_result）不再按源过滤而失败；
    但 complete_task 的 evidence_refs 仍受任务边界约束（仅本任务证据可 cite）。"""
    aid, body = _setup()
    source = _save(body, [["a", 30]])
    with task_store.mutate(aid) as state:
        sibling = deepcopy(state["tasks"]["t1"])
        sibling.update(results=[], result={}, findings=[], rounds=0)
        sibling["spec"].update(task_id="other", source_id="different-source")
        state["tasks"]["other"] = sibling
    other = {**body, "task_id": "other"}
    read = fetch.step({**other, "attempt_id": "read-cross-source", "proposal": {
        "action": "inspect_result", "evidence_refs": [source["evidence_id"]]}})
    assert read["inputs"][0]["rows"] == [{"account": "a", "value": "30"}]
    done = fetch.step({**other, "attempt_id": "cite-cross-task", "proposal": {"action": "complete_task",
        "reason": "引用其他任务证据", "evidence_refs": [source["evidence_id"]]}})
    assert done["invalid_evidence_refs"] == [source["evidence_id"]]
    assert not task_store.get(aid)["tasks"]["other"]["results"]


def test_partial_completion_keeps_business_answer_and_findings_in_parent_receipt(runtime):  # noqa: F811
    from dataswarm.knowledge.engine.analysis.handoff import parent_task_feedback, task_summary

    aid, body = _setup()
    record = _save(body, [["a", 30]])
    finding = {"text": "已核实金额30", "evidence_refs": [record["evidence_id"]], "kind": "fact"}
    proposal = {"action": "complete_task", "reason": "已核实金额30，但另一条引用待核验",
                "evidence_refs": [record["evidence_id"], "missing"], "findings": [finding]}
    first = fetch.step({**body, "attempt_id": "first-complete", "proposal": proposal})
    assert first["status"] == "revise_completion"
    state = task_store.get(aid)
    assert state["tasks"]["t1"]["completion_candidate"]["summary"] == proposal["reason"]
    interrupted = parent_task_feedback(state, {"task_id": "t1", "status": "interrupted"})
    assert interrupted["completion_candidate"]["summary"] == proposal["reason"]
    done = fetch.step({**body, "attempt_id": "second-complete", "proposal": proposal})
    state = task_store.get(aid)
    receipt = parent_task_feedback(state, {"task_id": "t1", **done})
    assert receipt["completion"]["status"] == "partial"
    assert receipt["completion"]["summary"] == proposal["reason"]
    assert receipt["completion"]["unverified_evidence_refs"] == ["missing"]
    assert receipt["completion"]["evidence_refs"] == [record["evidence_id"]]
    assert receipt["findings"] == [finding] and task_summary(state["tasks"]["t1"])["findings"] == [finding]
    assert "sql" not in receipt["results"][0] and "preview_rows" not in receipt["results"][0]


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_worker_full_read_reaches_actual_provider_and_history_only_appends(runtime, monkeypatch, protocol):  # noqa: F811
    from dataswarm.knowledge.engine.analysis.contracts import FetchAction
    from tests.unit_tests.dataagent import scripted_worker as worker

    aid, body = _setup()
    record = _save(body, [[f"a{i}", i] for i in range(48)])
    wires = _worker_wire_provider(monkeypatch, [
        FetchAction(action="inspect_result", read_requests=[{
            "evidence_id": record["evidence_id"], "columns": ["account"], "offset": 5, "limit": 43}]),
        FetchAction(action="complete_task", reason="已读取余下43行", evidence_refs=[record["evidence_id"]]),
    ], protocol)
    assert worker.run(body)["status"] == "completed"
    assert wires[1]["messages"][:len(wires[0]["messages"])] == wires[0]["messages"]
    assert wires[1].get("system") == wires[0].get("system")
    replies = [json.loads(m["content"])["action_feedback"] for m in wires[1]["messages"]
               if m["role"] == "user" and m["content"].startswith('{"action_feedback":')]
    assert len(replies[0]["inputs"][0]["rows"]) == 43
    assert replies[0]["inputs"][0]["rows"][-1] == {"account": "a47"}
    assert task_store.get(aid)["usage"]["query_attempts"] == 0
