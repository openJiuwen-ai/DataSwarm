# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Long completed replies must remain distinct from permission interactions."""

from jiuwenswarm.agents.harness.common.rails.permissions.permission_interaction import (
    contains_permission_interaction,
)


def test_long_text_result_is_fully_checked():
    rows = [{"index": i, "content": f"step {i}"} for i in range(160)]
    reply = {"output": "report delivered", "steps": rows}
    assert not contains_permission_interaction(reply)
    rows[0]["metadata"] = {"manual_approval_supported": True}
    assert contains_permission_interaction(reply)
    rows[0] = {"payload": {"tool_invocation_key": {}}}
    assert contains_permission_interaction(reply)


def test_interruption_and_unfinished_scans_remain_conservative():
    values = list(range(200))
    assert contains_permission_interaction({"result_type": "interrupt", "output": "", "state": values})
    assert contains_permission_interaction({"payload": values})
    assert contains_permission_interaction({"output": "done", "steps": list(range(5000))})
