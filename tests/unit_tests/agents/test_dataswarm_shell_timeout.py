# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from __future__ import annotations
import subprocess
import time
from pathlib import Path
import pytest
from jiuwenswarm.agents.harness.common.tools.command_tools import _run_command_sync


def test_sync_command_timeout_is_bounded() -> None:
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        _run_command_sync("sleep 30", 1, Path("."), "bash", session_id="sess_timeout")
    assert time.monotonic() - started < 6
