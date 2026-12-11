# Copyright (c) Huawei Technologies Co., Ltd. All rights reserved.
"""分析 rail 的工具调用检查：分析进行中限制直接取数和发送文件，分析结束后放行。"""
from types import SimpleNamespace

import pytest

DENIAL = "分析取数请使用 analysis_task"


def _rail(monkeypatch, status: str | None):
    """构造一个已启动过分析的 rail；``status`` 是引擎报告的分析状态，None 表示状态查不到。"""
    from dataswarm.knowledge.client import analysis_rail as module

    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = "analysis-x"
    asked: list[str] = []

    async def call(operation: str, **arguments):
        asked.append(operation)
        if operation == "view":
            if status is None:
                raise RuntimeError("knowledge service unavailable")
            return {"analysis_id": "analysis-x",
                    "state": {"status": status, "phase": "exploring" if status == "running" else "delivered"}}
        if operation == "delivery-check":
            return {"report": {"validation": None}}
        raise AssertionError(operation)

    monkeypatch.setattr(rail, "_call", call)
    return rail, asked


async def _run(rail, name: str, arguments: dict) -> tuple[SimpleNamespace, SimpleNamespace]:
    inputs = SimpleNamespace(tool_name=name, tool_args=arguments,
                             tool_call=SimpleNamespace(arguments=arguments, id="c1"))
    ctx = SimpleNamespace(inputs=inputs, session=None, extra={})
    await rail.before_tool_call(ctx)
    return inputs, ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["dwcli sql run --source-id s --sql 'SELECT 1'", "python skills/nl2sql/scripts/execute_sql.py"])
async def test_direct_queries_are_denied_while_the_analysis_is_running(monkeypatch, command):
    rail, _asked = _rail(monkeypatch, "running")
    inputs, ctx = await _run(rail, "bash", {"command": command})
    assert ctx.extra["_skip_tool"] is True
    assert DENIAL in inputs.tool_result


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "partial", "completed"])
async def test_direct_queries_are_allowed_once_the_analysis_has_ended(monkeypatch, status):
    rail, asked = _rail(monkeypatch, status)
    inputs, ctx = await _run(rail, "bash", {"command": "dwcli sql run --source-id s --sql 'SELECT 1'"})
    assert "_skip_tool" not in ctx.extra
    assert asked == ["view"]


@pytest.mark.asyncio
async def test_direct_queries_stay_denied_when_the_analysis_state_is_unknown(monkeypatch):
    rail, _asked = _rail(monkeypatch, None)
    inputs, ctx = await _run(rail, "bash", {"command": "dwcli sql run --source-id s --sql 'SELECT 1'"})
    assert ctx.extra["_skip_tool"] is True


@pytest.mark.asyncio
async def test_sending_files_still_requires_a_validated_report_while_running(monkeypatch):
    rail, _asked = _rail(monkeypatch, "running")
    inputs, ctx = await _run(rail, "send_file_to_user", {"abs_file_path_list": ["C:/out/report.html"]})
    assert ctx.extra["_skip_tool"] is True
    assert "finish" in inputs.tool_result


@pytest.mark.asyncio
async def test_sending_files_is_allowed_once_the_analysis_has_ended(monkeypatch):
    rail, asked = _rail(monkeypatch, "failed")
    _inputs, ctx = await _run(rail, "send_file_to_user", {"abs_file_path_list": ["C:/out/report.html"]})
    assert "_skip_tool" not in ctx.extra
    assert asked == ["view"]


@pytest.mark.asyncio
async def test_commands_without_data_access_are_never_checked(monkeypatch):
    rail, asked = _rail(monkeypatch, "running")
    _inputs, ctx = await _run(rail, "bash", {"command": "echo hello"})
    assert "_skip_tool" not in ctx.extra
    assert asked == []
