#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Record selected delivery endpoints locally without changing branches or remotes."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fork_lib import ForkError, REPO_ROOT, git  # noqa: E402


def main() -> int:
    """Dependency setup needs no delivery remote; only explicitly supplied choices are saved."""
    parser = argparse.ArgumentParser(description="准备开发依赖，可选保存本机 MR 目标配置")
    parser.add_argument("--skip-setup", action="store_true")
    parser.add_argument("--hub-remote", help="已有的 MR 合入仓 remote 名称")
    parser.add_argument("--hub-branch", help="明确选择的 MR 目标分支")
    parser.add_argument("--fork-remote", help="已有的贡献/归档推送 remote 名称")
    parser.add_argument("--archive-branch", help="归档输出分支名，默认 MR；生成物禁止手改")
    args = parser.parse_args()
    selected = {
        key: getattr(args, key.replace("-", "_"))
        for key in ("hub-remote", "hub-branch", "fork-remote", "archive-branch")
    }
    for key, value in selected.items():
        if not value:
            continue
        if key.endswith("remote"):
            if git("remote", "get-url", value, check=False).returncode:
                raise ForkError(f"remote {value} 不存在；请先核对 git remote -v，本工具不新增或覆盖远端")
        else:
            git("check-ref-format", "--branch", value)
    for key, value in selected.items():
        if value:
            git("config", "--local", "dataswarm.delivery." + key, value)
    print("已有远端、当前分支和跟踪关系保持不变；未提交、推送或创建 MR")
    if any(selected.values()):
        print("已保存本地 dataswarm.delivery 配置；同仓 linked worktree 共用，归档前请核对")
    if not args.skip_setup:
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts/dataswarm/fork/setup_dev.py")], cwd=REPO_ROOT
        ).returncode
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ForkError as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        sys.exit(1)
