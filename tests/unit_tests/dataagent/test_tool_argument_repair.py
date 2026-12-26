# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""工具参数 JSON 格式错误的容错：修复后执行，只记 warning，不当作工具失败。"""
import json
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.common.json_arguments import repair_json_arguments

# 评测 da-ads-01 实测形态：report_spec 提前闭合，报告字段落到 payload 顶层，末尾多一个 }
_EARLY_CLOSED = ('{"action": "finish", "payload": {"analysis_id": "a1", "summary": "s", '
                 '"report_spec": {"title": "t", "sections": [{"title": "x", "conclusion": "c", '
                 '"evidence_refs": ["t1-a-b"]}]}, "insights": [{"text": "i"}], '
                 '"limitations": ["l"]}}}')
# 同一用例另一形态：合法对象之后还跟着 call_goal 字段
_TRAILING_KEY = ('{"action": "finish", "payload": {"analysis_id": "a1", "summary": "s"}}, '
                 '"call_goal": "出具报告"}')


def test_valid_arguments_are_left_untouched():
    assert repair_json_arguments('{"action": "status"}') == (None, "")
    assert repair_json_arguments({"action": "status"}) == (None, "")


@pytest.mark.parametrize("raw", [_EARLY_CLOSED, _TRAILING_KEY])
def test_malformed_arguments_are_repaired_to_an_object(raw):
    repaired, error = repair_json_arguments(raw)
    assert repaired is not None and error
    parsed = json.loads(repaired)
    assert parsed["action"] == "finish"
    assert parsed["payload"]["analysis_id"] == "a1"


def test_unrepairable_arguments_fall_back_to_framework_error():
    repaired, error = repair_json_arguments("not json at all")
    assert repaired is None
    assert error


@pytest.mark.asyncio
async def test_analysis_rail_writes_back_repaired_arguments(monkeypatch):
    from dataswarm.knowledge.client import analysis_rail as module

    warnings = []
    monkeypatch.setattr(module.logger, "warning", lambda msg, *args: warnings.append(msg % args))
    rail = module.AnalysisRuntimeRail("owner")
    rail.analysis_id = "analysis-x"
    call = SimpleNamespace(arguments=_EARLY_CLOSED, id="c1")
    inputs = SimpleNamespace(tool_name="analysis_task", tool_args=_EARLY_CLOSED, tool_call=call)
    ctx = SimpleNamespace(inputs=inputs, session=None, extra={})
    await rail.before_tool_call(ctx)
    assert json.loads(inputs.tool_args)["action"] == "finish"
    assert call.arguments == inputs.tool_args
    assert "_skip_tool" not in ctx.extra
    assert any("repaired malformed tool arguments" in w for w in warnings)
