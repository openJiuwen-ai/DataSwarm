# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify argument failures through the real registered SDK tool boundary."""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from openjiuwen.core.foundation.tool import LocalFunction
import pytest

from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import AnalysisRuntimeRail


def registered_tool():
    rail = AnalysisRuntimeRail("validation-test")
    handler = AsyncMock(return_value={"ok": True})

    async def invoke(action, payload, task_id=None):
        return await handler(action=action, payload=payload, task_id=task_id)

    rail.invoke = invoke
    registered = []
    rail.init(SimpleNamespace(ability_manager=SimpleNamespace(
        add_ability=lambda card, function: registered.append(function))))
    return registered[0], handler


@pytest.mark.asyncio
async def test_misplaced_plan_returns_field_errors_without_input_and_can_be_corrected():
    tool, handler = registered_tool()
    tasks = [{"task_id": "draft", "query_text": "private-input-" * 1000}]
    inputs = {"action": "submit-plan", "payload": {"analysis_id": "owned"},
              "tasks": tasks, "entry_decision": {"evidence_text": "private-input"}}
    before = deepcopy(inputs)
    result = await tool.invoke(inputs)
    handler.assert_not_awaited()
    assert not result["ok"] and result["reason"] == "validation"
    errors = {issue["path"]: issue["message"] for issue in result["errors"]}
    assert errors["tasks"] == "应放在payload.tasks内"
    assert "仅用于start" in errors["entry_decision"]
    encoded = json.dumps(result, ensure_ascii=False)
    assert not any(text in encoded for text in ("private-input", "input_value", "errors.pydantic.dev"))
    assert inputs == before
    corrected = {"action": inputs["action"], "payload": {**inputs["payload"], "tasks": tasks}}
    assert await tool.invoke(corrected) == {"ok": True}
    assert handler.await_args.kwargs["payload"]["tasks"] == tasks


@pytest.mark.asyncio
async def test_all_errors_and_full_reasons_are_preserved_without_count_or_character_cutoff():
    tool, handler = registered_tool()
    names = [f"unexpected_{i}_" + "x" * 150 for i in range(12)]
    result = await tool.invoke({"action": "status", "payload": {},
                                **{name: "private-input" for name in names}})
    handler.assert_not_awaited()
    assert [issue["path"] for issue in result["errors"]] == names
    assert all(issue["message"] == "Extra inputs are not permitted" for issue in result["errors"])
    assert len(json.dumps(result)) > 1200


@pytest.mark.asyncio
async def test_success_response_and_formatted_arguments_match_unadapted_sdk_tool():
    tool, handler = registered_tool()
    response = {"status": "completed", "results": [{"evidence_id": "e", "rows": [[1]]}],
                "details": "retain the entire successful receipt"}
    handler.return_value = response
    inputs = {"action": "status", "payload": {"analysis_id": "owned"}}
    adapted = await tool.invoke(inputs)
    adapted_args = deepcopy(handler.await_args.kwargs)
    plain = LocalFunction(card=tool.card, func=tool._func)
    assert await plain.invoke(inputs) is adapted is response
    assert handler.await_args.kwargs == adapted_args


@pytest.mark.asyncio
async def test_missing_action_has_location_and_execution_errors_still_propagate():
    tool, handler = registered_tool()
    result = await tool.invoke({"payload": {"summary": "private-input"}})
    handler.assert_not_awaited()
    assert any(issue["path"] == "action" for issue in result["errors"])
    assert "private-input" not in json.dumps(result)
    handler.side_effect = RuntimeError("execution failed")
    with pytest.raises(RuntimeError, match="execution failed"):
        await tool.invoke({"action": "status", "payload": {"analysis_id": "owned"}})


@pytest.mark.asyncio
async def test_parent_batch_read_reaches_registered_tool_with_valid_nested_schema():
    tool, handler = registered_tool()
    request = {"action": "read-results", "payload": {"analysis_id": "owned", "read_requests": [
        {"evidence_id": "first", "columns": ["month", "amount"], "offset": 5, "limit": 20},
        {"evidence_id": "second", "columns": ["account"], "limit": 10}]}}
    assert await tool.invoke(request) == {"ok": True}
    assert handler.await_args.kwargs["payload"] == request["payload"]
