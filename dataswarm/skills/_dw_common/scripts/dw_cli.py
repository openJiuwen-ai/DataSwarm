# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Locate the standalone dwcli without importing the agent or data engine."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys


def command(*args: str) -> list[str]:
    """Use an explicit executable, PATH, or the current Python's standalone package.

    DWCLI_BIN is a single executable path, never a shell command or argument string.
    Raises FileNotFoundError when the client has not been installed.
    """
    configured = os.environ.get("DWCLI_BIN", "").strip()
    executable = shutil.which(configured or "dwcli")
    if executable:
        return [executable, *args]
    if not configured and importlib.util.find_spec("dwcli") is not None:
        return [sys.executable, "-m", "dwcli", *args]
    raise FileNotFoundError("dwcli is not installed; install dataswarm-cli or set DWCLI_BIN to its executable")
