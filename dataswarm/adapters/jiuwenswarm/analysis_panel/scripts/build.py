# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build the analysis-panel page into the plugin assets directory."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def main() -> int:
    """Run the frontend build that writes ``plugin/assets``."""
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    npm = shutil.which("npm")
    if npm is None:
        raise RuntimeError("npm is required to build the analysis panel frontend")
    subprocess.run([npm, "run", "build"], cwd=frontend, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
