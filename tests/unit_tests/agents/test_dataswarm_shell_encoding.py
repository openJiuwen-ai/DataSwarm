# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from __future__ import annotations
import pytest
from jiuwenswarm.agents.harness.common.tools.command_tools import _resolve_encoding


@pytest.mark.parametrize("shell", ["bash", "sh", "cmd", "powershell"])
def test_all_shells_decode_utf8(shell: str) -> None:
    assert _resolve_encoding(shell) == "utf-8"
