# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
from jiuwenswarm.agents.harness.code.rails.code_agent_mode_rail import CodeAgentModeRail


@pytest.mark.asyncio
async def test_after_enter_does_not_register_disallowed_task_tool() -> None:
    rail = CodeAgentModeRail(allowed_tools=["exit_plan_mode"])
    rail._agent = MagicMock()
    rail._register_task_tool = MagicMock()
    ctx = SimpleNamespace(inputs=SimpleNamespace(tool_name="enter_plan_mode", tool_result=None), extra={})
    await rail.after_tool_call(ctx)
    rail._register_task_tool.assert_not_called()


@pytest.mark.asyncio
async def test_after_enter_registers_allowed_task_tool() -> None:
    rail = CodeAgentModeRail(allowed_tools=["task_tool"])
    rail._agent = MagicMock()
    rail._register_task_tool = MagicMock()
    ctx = SimpleNamespace(inputs=SimpleNamespace(tool_name="enter_plan_mode", tool_result=None), extra={})
    await rail.after_tool_call(ctx)
    rail._register_task_tool.assert_called_once_with(rail._agent)
