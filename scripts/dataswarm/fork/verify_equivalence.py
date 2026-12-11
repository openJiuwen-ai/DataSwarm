#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify a patch-only archive without comparing or replacing public product files."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fork_lib import (  # noqa: E402
    PATCH_FILE,
    ForkError,
    apply_patch_tree,
    archive_branch,
    base_tree,
    ensure_baseline_tag,
    git,
    load_config,
    parse_archive_trailers,
    rev,
    tree_diff_paths,
    verify_patch_only,
)


def main() -> int:
    """Check patch replay and the archive's non-patch-file preservation contract."""
    parser = argparse.ArgumentParser(description="验证基座子树和 patch-only MR 边界")
    parser.add_argument("--archive-ref", default=None)
    parser.add_argument("--baseline", default=None)
    parser.add_argument("--target-ref", default=None, help="目标 tip，默认 Archive-target")
    args = parser.parse_args()
    cfg = load_config()
    archive = args.archive_ref or archive_branch(cfg)
    if not rev(archive):
        raise ForkError(f"归档 ref 不存在: {archive}")
    trailers = parse_archive_trailers(archive)
    # Ordinary product MRs may advance the public branch after a patch archive.
    # Find the archive that installed the current patch, without requiring product files to stand still.
    if trailers.get("archive-format") != "6":
        candidates = git("log", "--format=%H", archive, "--", PATCH_FILE).stdout.decode().splitlines()
        for candidate in candidates:
            info = parse_archive_trailers(candidate)
            if info.get("archive-format") == "6":
                current_blob = rev(f"{archive}:{PATCH_FILE}")
                if current_blob == rev(f"{candidate}:{PATCH_FILE}"):
                    archive, trailers = candidate, info
                    break
        else:
            raise ForkError("未找到 V6 patch 归档；V5 历史请使用历史工具回放")
    baseline = args.baseline or trailers.get("baseline-tag")
    if not baseline:
        raise ForkError("缺 Baseline-Tag")
    ensure_baseline_tag(baseline)
    baseline_commit = rev(f"{baseline}^{{commit}}")
    if trailers.get("baseline-commit") != baseline_commit:
        raise ForkError("基线 commit 与归档锁定版本不一致")
    anchor = trailers.get("archive-from")
    target = args.target_ref or trailers.get("archive-target")
    if not anchor or not rev(anchor):
        raise ForkError(f"来源锚点不可达: {anchor}")
    if not target or not rev(target):
        raise ForkError(f"归档目标 tip 不可达: {target}")
    if rev(f"{archive}^") != rev(target):
        raise ForkError("归档 parent 与目标 tip 不一致")
    verify_patch_only(archive, target)
    patch = git("cat-file", "blob", f"{archive}:{PATCH_FILE}").stdout
    composed = apply_patch_tree(baseline, patch)
    diffs = tree_diff_paths(composed, base_tree(anchor))
    if diffs:
        raise ForkError("基座子树还原不等价:\n  " + "\n  ".join(diffs[:30]))
    print("[OK] 基座子树等价；非 patch 文件与开源目标一致（含文档及文件模式）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ForkError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        sys.exit(1)
