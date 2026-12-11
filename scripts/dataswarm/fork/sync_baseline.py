#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Merge retained upstream jiuwenswarm/ and jiuwenbox/ into a separate upgrade branch; never replace public product files."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fork_lib import (  # noqa: E402
    BASE_SOURCE_PATHS,
    BASELINE_FILE,
    ForkError,
    base_tree,
    ensure_baseline_tag,
    git,
    hash_blob,
    list_tree,
    load_config,
    rev,
    write_tree,
    is_patch_scope,
    is_base_agent_guide,
)


def merge_tree(base: str, ours: str, theirs: str) -> tuple[str | None, int, str]:
    """Merge subtree-only trees using temporary commits, without moving any source refs."""
    commits = [
        git(
            "-c",
            "user.name=DataSwarm",
            "-c",
            "user.email=tools@dataswarm.invalid",
            "commit-tree",
            base_tree(ref),
            "-m",
            "subtree merge input",
        )
        .stdout.decode()
        .strip()
        for ref in (base, ours, theirs)
    ]
    proc = git("merge-tree", "--write-tree", f"--merge-base={commits[0]}", commits[1], commits[2], check=False)
    out = proc.stdout.decode("utf-8", "replace")
    first = out.splitlines()[0] if out else ""
    tree = first if len(first) == 40 and all(c in "0123456789abcdef" for c in first) else None
    return tree, proc.returncode, out


def main() -> int:
    """Prepare a reviewable upgrade branch; baseline metadata later uses an ordinary MR."""
    parser = argparse.ArgumentParser(description="仅合并基座子树，生成独立升级分支")
    parser.add_argument("new_tag")
    parser.add_argument("--source-ref", default="HEAD")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    cfg = load_config()
    old = cfg["baseline"]["ref"]
    ensure_baseline_tag(old)
    ensure_baseline_tag(args.new_tag)
    source = rev(args.source_ref)
    if not source or not list_tree(source, "jiuwenswarm/"):
        raise ForkError("请在含基座源码的修改工作树中指定 --source-ref")
    tree, code, output = merge_tree(old, source, args.new_tag)
    if tree is None or code:
        print(output)
        print("[FAIL] 子树升级冲突，源分支未修改；请在独立基座工作树解决冲突")
        return 1
    files = {p: value for p, value in list_tree(source).items() if not is_patch_scope(p, "M") and not is_base_agent_guide(p)}
    files.update(list_tree(tree))
    meta = dict(cfg["baseline"])
    meta.update(
        format_version=6, ref=args.new_tag, commit=rev(args.new_tag + "^{commit}"), source_paths=list(BASE_SOURCE_PATHS)
    )
    files[BASELINE_FILE] = ("100644", hash_blob((json.dumps(meta, indent=2) + "\n").encode("utf-8")))
    upgraded = write_tree(files)
    if args.dry_run:
        print(f"[dry-run] 子树合并成功：{upgraded}；产品文件保留来源版本，仅更新基线配置")
        return 0
    branch = "upgrade-" + args.new_tag
    git("check-ref-format", "--branch", branch)
    commit = (
        git(
            "commit-tree",
            upgraded,
            "-p",
            source,
            "-m",
            f"refactor(baseline): prepare {old} -> {args.new_tag}\n\n"
            "Only the upstream subtree and ordinary-MR baseline metadata are updated.\n",
        )
        .stdout.decode()
        .strip()
    )
    # Do not force an existing upgrade branch or reset the developer's worktree.
    git("update-ref", f"refs/heads/{branch}", commit, "")
    print(f"[OK] 已创建 {branch}，当前分支及工作区未移动")
    print("基线配置经普通 MR 合入；新 patch 经归档 MR 合入，协调两者的版本依赖")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ForkError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        sys.exit(1)
