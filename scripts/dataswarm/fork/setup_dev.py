#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare dependencies beside live product code, restoring ignored base source in public checkouts."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]


def main() -> int:
    """Install against the complete source tree, never an incomplete public product checkout."""
    parser = argparse.ArgumentParser(description="开发环境准备：基座恢复、uv sync 与前端依赖")
    parser.add_argument("--skip-frontend", action="store_true")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    uv, npm = shutil.which("uv"), shutil.which("npm")
    if not uv or (not args.skip_frontend and not npm):
        print("[FAIL] 需要 uv 及 npm（--skip-frontend 可跳过 npm）", file=sys.stderr)
        return 2
    if args.check_only:
        print(f"[OK] uv={uv}, npm={npm}")
        return 0
    root = REPO_ROOT
    git = shutil.which("git") or "git"
    tracked = subprocess.run(
        [git, "ls-files", "-z", "--", "jiuwenswarm/", "jiuwenbox/"], cwd=root, capture_output=True, check=True
    ).stdout
    if not tracked:
        result = subprocess.run(
            [sys.executable, str(root / "scripts/dataswarm/fork/dev_workspace.py"), "restore"], cwd=root
        )
        if result.returncode:
            return result.returncode
    commands: list[tuple[list[str], Path]] = [([uv, "sync", "--locked"], root)]
    if not args.skip_frontend:
        assert npm is not None
        commands.append(([npm, "ci"], root / "jiuwenswarm/channels/web/frontend"))
    for command, cwd in commands:
        code = subprocess.run(command, cwd=cwd).returncode
        if code:
            return code
    print(f"[OK] 完整开发工程: {root}")
    print("产品源码通过普通 MR；直接修改基座的代码另生成 patch MR。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
