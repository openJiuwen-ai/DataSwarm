#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generate a patch-only MR on the explicitly configured public target tree.

The source anchor supplies only retained upstream jiuwenswarm/ and jiuwenbox/ changes. The public target supplies
every other file, preserving ahead-of-source documentation. --dry-run writes no refs.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fork_lib import (  # noqa: E402
    BASE_SOURCE_PATHS,
    PATCH_FILE,
    archive_branch,
    archive_commit_message,
    build_archive_set,
    base_tree,
    commit_message,
    compose_tree,
    delivery_remote,
    ensure_baseline_tag,
    ForkError,
    git,
    hash_blob,
    is_ancestor,
    last_archive_from,
    list_tree,
    is_patch_scope,
    load_config,
    mr_hub_branch,
    rev,
    tree_diff_paths,
    overlay_tree_files,
    verify_patch_only,
    BASELINE_FILE,
)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="基座修改稳定点 → 仅更新 patch 的开源归档 MR")
    ap.add_argument("--dev-ref", default="HEAD", help="含基座源码的来源 ref，默认当前 HEAD；忽略式开发需指定快照 ref")
    ap.add_argument(
        "--anchor", default=None, help="归档锚点（稳定点 commit；缺省 dev-ref HEAD，可指向已验证的历史提交）"
    )
    ap.add_argument("--baseline", default=None, help="覆盖 fork_config 的基线 tag")
    ap.add_argument("--hub-remote", help="MR 合入仓的本地 remote 名称；可由本地 Git 配置提供")
    ap.add_argument("--hub-branch", help="MR 目标分支；可由本地 Git 配置提供，不从工作分支猜测")
    ap.add_argument("--target-remote", help="归档分支推送 remote；可由本地 Git 配置提供")
    ap.add_argument("--target-branch", default=None, help="归档分支名（缺省 fork_config.archive.branch）")
    ap.add_argument("--dry-run", action="store_true", help="只构造并打印，不建 commit/不推")
    ap.add_argument("--report-json", default=None, help="输出归档报告 JSON 的路径")
    ap.add_argument("--push", action="store_true", help="写本地归档分支并推送 target remote")
    ap.add_argument(
        "--no-compose-check", action="store_true", help="跳过还原自校验（基线+patch == anchor 全树，默认开启）"
    )
    ap.add_argument(
        "--accept-anchor-reset",
        action="store_true",
        help="允许上次归档 anchor 在当前来源历史中不可达（历史重写后的首次归档）",
    )
    args = ap.parse_args()
    if args.dry_run and args.push:
        ap.error("--dry-run 与 --push 不能同时使用")
    return args


def write_report(path: str, report: dict) -> None:
    Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"[*] 报告: {path}")


def _archive_anchor(tip: str | None) -> str | None:
    """读取归档 commit trailer 里记录的 anchor（无则 None）。"""
    if not tip:
        return None
    return last_archive_from(tip)


def main() -> int:
    args = parse_args()

    dirty = git("status", "--porcelain", "--untracked-files=no").stdout.strip()
    if dirty and not args.dry_run:
        raise ForkError("工作区有未提交改动——先提交再归档")

    cfg = load_config()
    if args.hub_remote:
        cfg["mr_hub"]["remote"] = args.hub_remote
    if args.hub_branch:
        cfg["mr_hub"]["branch"] = args.hub_branch
    if args.target_remote:
        cfg["archive"]["remote"] = args.target_remote
    branch_hub = mr_hub_branch(cfg)
    hub_remote = delivery_remote(cfg, "mr_hub")
    args.target_remote = delivery_remote(cfg, "archive")
    git("check-ref-format", "--branch", branch_hub)
    baseline_tag = args.baseline or cfg["baseline"]["ref"]
    cfg["baseline"]["ref"] = baseline_tag
    ensure_baseline_tag(baseline_tag)
    locked_commit = cfg["baseline"].get("commit")
    if locked_commit and locked_commit != rev(f"{baseline_tag}^{{commit}}"):
        raise ForkError("基线 tag 与 baseline.json 的精确 commit 不一致")
    dev_ref = args.dev_ref
    branch_mr = args.target_branch or archive_branch(cfg)
    git("check-ref-format", "--branch", branch_mr)

    current = git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.decode().strip()
    if current == branch_mr:
        raise ForkError(f"当前检出的是 {branch_mr}——归档分支不接受直接开发，请切回 {dev_ref}")

    anchor_sha = rev(f"{args.anchor or dev_ref}^{{commit}}")
    if not anchor_sha:
        raise ForkError(f"锚点 ref 不存在: {args.anchor or dev_ref}")
    if not any(is_patch_scope(path, "A") for path in list_tree(anchor_sha, "jiuwenswarm/")):
        raise ForkError("来源 ref 没有基座源码；先运行 dev_workspace.py snapshot，再用 --dev-ref 指定快照分支")

    # ----------------------------------------------------------- 构造归档
    file_entries, patch_bytes, counts = build_archive_set(baseline_tag, anchor_sha)
    files = {PATCH_FILE: ("100644", hash_blob(patch_bytes))}

    # ----------------------------------------------------------- 还原自校验（双通道强断言）
    if not args.no_compose_check:
        composed = compose_tree(baseline_tag, patch_bytes, file_entries)
        diffs = tree_diff_paths(composed, base_tree(anchor_sha))
        print(f"    完整性: 基线子树+patch vs anchor 基座子树差异 {len(diffs)} 项（要求 0）")
        if diffs:
            raise ForkError("还原自校验失败——patch 无法完整还原来源的基座子树:\n  " + "\n  ".join(diffs[:20]))

    # ----------------------------------------------------------- MR 分支重挂：parent = 合入目标 tip
    if git("remote", "get-url", args.target_remote, check=False).returncode != 0:
        raise ForkError(
            f"远端 {args.target_remote} 不存在——先跑 onboard.py，或用 --target-remote 指定你的交付仓 fork remote"
        )
    git("fetch", "--prune", hub_remote)
    hub_tip = rev(f"{hub_remote}/{branch_hub}")
    if not hub_tip:
        raise ForkError(f"开源目标 {hub_remote}/{branch_hub} 不存在，不能从空树生成归档")
    # Baseline metadata belongs to an ordinary MR, never to this patch archive.
    target_meta = git("show", f"{hub_tip}:{BASELINE_FILE}", check=False)
    if target_meta.returncode == 0:
        locked = json.loads(target_meta.stdout)
        actual = rev(f"{baseline_tag}^{{commit}}")
        if locked.get("commit") != actual or locked.get("source_paths") != list(BASE_SOURCE_PATHS):
            raise ForkError("基线与开源目标不一致；先通过普通 MR 协调基线版本，归档不能修改配置")
    elif not args.dry_run:
        raise ForkError("开源目标尚无 V6 baseline.json；先合入普通源码/构建脚本 MR，再归档 patch")
    else:
        print("[WARN] 开源目标尚无 V6 基线配置，本次仅预演；实际归档前先合入普通源码 MR")
    git("fetch", args.target_remote)
    remote_tip = rev(f"{args.target_remote}/{branch_mr}")

    # 防锚点回退：已交付 anchor 必须是本次 anchor 的祖先；anchor 在当前历史不可达
    # （历史重写）默认中止，--accept-anchor-reset 显式豁免
    hub_anchor = _archive_anchor(hub_tip)
    remote_anchor = _archive_anchor(remote_tip)
    dev_head = rev(f"{dev_ref}^{{commit}}")
    for label, prev in (
        (f"{hub_remote}/{branch_hub}", hub_anchor),
        (f"{args.target_remote}/{branch_mr}", remote_anchor),
    ):
        if not prev or prev == anchor_sha:
            continue
        # 旧 anchor 是否在当前来源历史中（对象悬空但可解析 = 历史重写后的残留）
        in_history = dev_head is not None and rev(prev) is not None and is_ancestor(prev, dev_head)
        if not in_history:
            if args.accept_anchor_reset:
                print(
                    f"[WARN] {label} 记录的 anchor {prev[:12]} 不在当前历史中"
                    f"（--accept-anchor-reset 豁免，按新历史首归档处理）"
                )
                continue
            raise ForkError(
                f"{label} 记录的 anchor {prev[:12]} 不在当前来源历史中——历史被"
                f"重写过（rebase/squash）？确认后加 --accept-anchor-reset 重新归档"
            )
        if not is_ancestor(prev, anchor_sha):
            raise ForkError(
                f"锚点回退：{label} 记录的 anchor {prev[:12]} 不是本次 anchor {anchor_sha[:12]} "
                f"的祖先——来源分支先前进/修正后再归档"
            )

    # 外部漂移检测：MR 旧 tip 必须是归档生成物（Archive-from），或等于合入目标 tip（已全部合入）
    if remote_tip and last_archive_from(remote_tip) is None and remote_tip != hub_tip:
        raise ForkError(
            f"{args.target_remote}/{branch_mr} 的 tip 既非归档提交（无 Archive-from），"
            f"也不等于合入目标 {branch_hub}——疑似外部手改，中止（tip={remote_tip[:12]}）"
        )

    parent = hub_tip  # None = 首链（合入目标分支尚不存在，GitCode MR 合入时自动建）

    # 本次交付的来源新提交（message 里给 MR 读者看；基点 = 上次交付 anchor 较新者）
    dev_commits: list[str] = []
    candidates = [a for a in (hub_anchor, remote_anchor) if a and rev(a)]
    msg_base = candidates[0] if candidates else None
    for cand in candidates[1:]:
        if msg_base is not None and is_ancestor(msg_base, cand):
            msg_base = cand
    if msg_base and msg_base != anchor_sha:
        out = git("log", "--oneline", "--reverse", f"{msg_base}..{anchor_sha}").stdout.decode("utf-8", "replace")
        dev_commits = [ln.strip() for ln in out.splitlines() if ln.strip()]

    tree = overlay_tree_files(f"{hub_tip}^{{tree}}", files)
    verify_patch_only(tree, hub_tip)
    message = archive_commit_message(anchor_sha, cfg, counts, dev_commits)
    message += f"Archive-target: {hub_tip}\n"
    # anchor 与 message 也参与幂等判定：历史重写（rebase/squash）后树与 parent 可能不变，
    # 但 trailer 指向的 anchor 必须更新到当前历史；归档器改标题/正文口径后重跑即刷新 message
    up_to_date = (
        remote_tip is not None
        and rev(f"{remote_tip}^{{tree}}") == tree
        and rev(f"{remote_tip}^") == parent
        and _archive_anchor(remote_tip) == anchor_sha
        and commit_message(remote_tip).rstrip("\n") == message.rstrip("\n")
    )

    report = {
        "dev_ref": dev_ref,
        "anchor": anchor_sha,
        "baseline_tag": baseline_tag,
        "target": f"{args.target_remote}/{branch_mr}",
        "remote_tip": remote_tip,
        "hub_tip": hub_tip,
        "parent": parent,
        "tree": tree,
        "up_to_date": up_to_date,
        "counts": counts,
        "patch_bytes": len(patch_bytes),
        "files": [{"path": p, "mode": m, "blob": s} for p, (m, s) in sorted(files.items())],
    }

    print(
        f"[*] {dev_ref}@{anchor_sha[:12]} vs 基线 {baseline_tag} → "
        f"{args.target_remote}/{branch_mr}（parent {'= ' + parent[:12] if parent else '无（首链）'}）"
    )
    print(
        f"    patch 基座改动: A={counts['patch']['A']} M={counts['patch']['M']} D={counts['patch']['D']}"
        f"（{len(patch_bytes)} bytes）"
    )
    print("    普通文件: 完整保留开源目标版本（包括领先的文档），不从内部开发树复制")
    print(f"    归档允许路径: {PATCH_FILE}")
    print(f"    本次来源提交: {len(dev_commits)} 个")
    print(f"    树: {tree}")

    if args.report_json:
        write_report(args.report_json, report)

    if up_to_date:
        assert remote_tip is not None
        print(f"[OK] up to date——归档树与 parent 均未变（tip {remote_tip[:12]}）")
        return 0

    if args.dry_run:
        print(f"[dry-run] 未建 commit（若执行将重挂在 {'parent ' + parent[:12] if parent else '无 parent（首链）'}）")
        return 0

    commit = git("commit-tree", tree, *(["-p", parent] if parent else []), "-m", message)
    new_commit = commit.stdout.decode().strip()
    local_ref = f"refs/heads/{branch_mr}"
    local_tip = rev(local_ref)
    expected_old = local_tip or ""  # 空 = 要求 ref 不存在（CAS）
    git("update-ref", local_ref, new_commit, expected_old)
    print(f"[OK] 归档 commit: {new_commit[:12]}（parent {parent[:12] if parent else '无'}）")

    if args.push:
        if remote_tip is None:
            git("push", args.target_remote, f"{branch_mr}:{branch_mr}")
        else:
            # 单 commit 重挂（parent 更换，旧未交付 commit 被全量覆盖丢弃）→ force-with-lease
            git(
                "push",
                f"--force-with-lease=refs/heads/{branch_mr}:{remote_tip}",
                args.target_remote,
                f"{branch_mr}:{branch_mr}",
            )
        print(f"[OK] 已推送 {args.target_remote}/{branch_mr}")
        print(f"     下一步：GitCode MR {args.target_remote}:{branch_mr} → {hub_remote}:{branch_hub}，MR 由人工合入")
    else:
        print(f"     推送: git push --force-with-lease {args.target_remote} {branch_mr}:{branch_mr}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
