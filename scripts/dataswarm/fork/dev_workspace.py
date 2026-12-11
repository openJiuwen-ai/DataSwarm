#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Restore ignored upstream source beside live product code and save reviewable base snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fork_lib import (  # noqa: E402
    BASELINE_FILE,
    BASE_SOURCE_DIRS,
    BASE_SOURCE_PATHS,
    PATCH_FILE,
    REPO_ROOT,
    ForkError,
    apply_patch_tree,
    ensure_baseline_tag,
    git,
    is_base_source,
    list_tree,
    overlay_tree_files,
    rev,
)

# Generated directories are not source additions. Previously restored files are always checked.
GENERATED_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "logs",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".vite",
    "htmlcov",
    ".cache",
    ".browser",
    ".browser-profiles",
    ".playwright-mcp",
    ".whatsapp-auth",
}
GENERATED_SUFFIXES = {".pyc", ".pyo", ".log", ".tsbuildinfo", ".egg-info"}


def state_path() -> Path:
    """Keep state private to this worktree, including linked Git worktrees."""
    value = git("rev-parse", "--git-path", "dataswarm-dev/state.json").stdout.decode().strip()
    path = Path(value)
    return path if path.is_absolute() else REPO_ROOT / path


def require_public_checkout() -> None:
    """Never adopt or overwrite a legacy checkout that still tracks upstream directories."""
    if git("ls-files", "-z", "--", *BASE_SOURCE_PATHS).stdout:
        raise ForkError("基座目录仍由 Git 跟踪；此入口仅用于开源源码检出，不自动取消跟踪或覆盖内部工作树")
    for directory in BASE_SOURCE_DIRS:
        result = git("check-ignore", "--no-index", "-q", directory + "/probe.py", check=False)
        if result.returncode:
            raise ForkError(f"请先在根 .gitignore 配置 /{directory}/")


def read_inputs() -> tuple[dict, bytes, str]:
    """Read live baseline/patch inputs so checkout updates can be restored without product commits."""
    meta = json.loads((REPO_ROOT / BASELINE_FILE).read_text(encoding="utf-8"))
    if meta.get("format_version") != 6 or meta.get("source_paths") != list(BASE_SOURCE_PATHS):
        raise ForkError("需要 V6 baseline.json，且 source_paths 为 jiuwenswarm/ 与 jiuwenbox/")
    if not all(meta.get(key) for key in ("repo", "ref", "commit")):
        raise ForkError("基线配置缺 repo/ref/commit")
    patch = (REPO_ROOT / PATCH_FILE).read_bytes()
    signature = hashlib.sha256(json.dumps(meta, sort_keys=True).encode() + b"\0" + patch).hexdigest()
    return meta, patch, signature


def read_state() -> dict | None:
    """Load the last successfully restored source tree and its input identity."""
    path = state_path()
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def ignored_addition(path: Path) -> bool:
    """Exclude generated files and local secrets without excluding previously restored source."""
    return (
        path.relative_to(REPO_ROOT).as_posix() == "jiuwenswarm/resources/agent/workspace/agent-data.json"
        or path.name == ".env"
        or path.name.startswith(".env.")
        and path.name != ".env.example"
        or path.suffix in GENERATED_SUFFIXES
        or path.name in {".DS_Store", ".coverage"}
        or path.suffix in {".pem", ".key", ".p12"}
    )


def inventory(previous: dict[str, tuple[str, str]]) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Hash real local source, retaining binary bytes and inherited executable modes on Windows."""
    paths = set(previous)
    documents = []
    for directory in BASE_SOURCE_DIRS:
        top = REPO_ROOT / directory
        if top.is_symlink():
            raise ForkError(f"不支持符号链接基座目录: {directory}")
        if not top.exists():
            continue
        for folder, dirs, files in os.walk(top, followlinks=False):
            for name in list(dirs):
                child = Path(folder) / name
                if child.is_symlink():
                    raise ForkError(f"不支持基座符号链接: {child.relative_to(REPO_ROOT)}")
            dirs[:] = [name for name in dirs if name not in GENERATED_DIRS and not name.endswith(".egg-info")]
            for name in files:
                file = Path(folder) / name
                relative = file.relative_to(REPO_ROOT).as_posix()
                if ignored_addition(file) and relative not in previous:
                    continue
                if not is_base_source(relative):
                    documents.append(relative)
                    continue
                paths.add(relative)
    existing = []
    for name in sorted(paths):
        file = REPO_ROOT / name
        # Check every ancestor as well as the leaf before following filesystem paths.
        if any(parent.is_symlink() for parent in (file, *file.parents) if parent != REPO_ROOT):
            raise ForkError(f"不支持基座符号链接: {name}")
        if file.is_file():
            if "\n" in name or "\r" in name:
                raise ForkError("基座文件名不支持换行符")
            existing.append(name)
        elif file.exists():
            raise ForkError(f"源码文件被目录或特殊文件替换: {name}")
    hashes = git(
        "hash-object",
        "-w",
        "--no-filters",
        "--stdin-paths",
        input=b"".join((json.dumps(name, ensure_ascii=False) + "\n").encode() for name in existing),
    )
    blobs = hashes.stdout.decode().splitlines()
    result = {}
    for name, blob in zip(existing, blobs, strict=True):
        if os.name == "nt":
            mode = previous.get(name, ("100644", ""))[0]
        else:
            mode = "100755" if (REPO_ROOT / name).stat().st_mode & 0o111 else "100644"
        result[name] = (mode, blob)
    return result, sorted(documents)


def differences(previous: dict, current: dict) -> list[dict]:
    """Report additions, modifications and deletions without changing the main Git index."""
    return [
        {"status": "A" if name not in previous else "D" if name not in current else "M", "path": name}
        for name in sorted(previous.keys() | current.keys())
        if previous.get(name) != current.get(name)
    ]


def restore(*, discard: bool = False) -> dict:
    """Restore or update local base files; refuse unsaved changes and unowned directories."""
    require_public_checkout()
    meta, patch, signature = read_inputs()
    state = read_state()
    previous = list_tree(state["tree"]) if state else {}
    current, documents = inventory(previous)
    changes = differences(previous, current)
    if not state and any((REPO_ROOT / directory).exists() for directory in BASE_SOURCE_DIRS):
        raise ForkError("基座目录已存在但没有恢复记录；请先保存并移走，不自动接管或覆盖")
    if state and state["signature"] == signature and not discard:
        return {"action": "unchanged", "changes": changes, "documents": documents}
    if changes and not discard:
        raise ForkError("基座有本地修改，更新被阻止；先 snapshot 保存并迁移修改，或显式 restore --discard")
    ensure_baseline_tag(meta["ref"])
    if rev(meta["ref"] + "^{commit}") != meta["commit"]:
        raise ForkError("基线 tag 与精确 commit 不一致")
    tree = apply_patch_tree(meta["commit"], patch)
    desired = list_tree(tree)
    # Validate everything before writing any source. Unknown documents and generated files stay untouched.
    for name in desired:
        file = REPO_ROOT / name
        if any(parent.is_symlink() for parent in (file, *file.parents) if parent != REPO_ROOT):
            raise ForkError(f"恢复路径包含符号链接: {name}")
        if file.exists() and not file.is_file():
            raise ForkError(f"恢复目标不是普通文件: {name}")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from assemble_build import _extract

    with tempfile.TemporaryDirectory(prefix="dataswarm-dev-", dir=state_path().parent.parent) as temporary:
        stage = Path(temporary)
        _extract(git("-c", "core.autocrlf=false", "archive", tree).stdout, stage)
        for name in current.keys() - desired.keys():
            (REPO_ROOT / name).unlink()
        for name in desired:
            file = REPO_ROOT / name
            file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(stage / name, file)
            file.chmod(0o755 if desired[name][0] == "100755" else 0o644)
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    private_id = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
    git("update-ref", "refs/dataswarm/dev-state/" + private_id, tree)
    pending = path.with_suffix(".tmp")
    pending.write_text(
        json.dumps({"signature": signature, "tree": tree, "baseline": meta}, indent=2) + "\n", encoding="utf-8"
    )
    pending.replace(path)
    return {"action": "restored", "files": len(desired), "documents": documents}


def status() -> dict:
    """Show source changes and whether baseline/patch inputs have advanced."""
    require_public_checkout()
    state = read_state()
    if not state:
        raise ForkError("尚未恢复基座；先运行 dev_workspace.py restore")
    _, _, signature = read_inputs()
    previous = list_tree(state["tree"])
    current, documents = inventory(previous)
    return {
        "inputs_changed": signature != state["signature"],
        "changes": differences(previous, current),
        "documents": documents,
    }


def snapshot(branch: str | None = None) -> dict:
    """Save ignored base source to a local branch for the existing patch archive workflow."""
    report = status()
    if report["inputs_changed"]:
        raise ForkError("基线或 patch 已变化；先保存当前目录到外部备份并协调更新，不能用过期基座生成新补丁")
    if report["documents"]:
        raise ForkError("邻近开发文档不会进入 patch，请先迁到产品 docs：\n" + "\n".join(report["documents"]))
    if git("diff", "HEAD", "--", BASELINE_FILE, PATCH_FILE).stdout:
        raise ForkError("基线配置和 patch 必须先提交，快照不吸收未提交配置")
    source_branch = git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.decode().strip()
    if not source_branch:
        raise ForkError("请先切到产品贡献分支")
    branch = branch or "base-workspace/" + source_branch
    if not branch.startswith("base-workspace/"):
        raise ForkError("快照分支必须以 base-workspace/ 开头，避免覆盖产品或归档分支")
    git("check-ref-format", "--branch", branch)
    ref = "refs/heads/" + branch
    old = rev(ref)
    head = rev("HEAD")
    parents = ["-p", head]
    if old:
        message = git("log", "-1", "--format=%B", old).stdout.decode()
        if "DataSwarm-Base-Snapshot: 1" not in message:
            raise ForkError("目标分支不是开发工具生成的快照，不覆盖")
        parents += ["-p", old] if old != head else []
    state = read_state()
    if state is None:
        raise ForkError("恢复记录已消失，请重新检查基座状态")
    previous = list_tree(state["tree"])
    current, _ = inventory(previous)
    tree = overlay_tree_files(head, current)
    if old and rev(old + "^{tree}") == tree:
        return {"branch": branch, "anchor": old, "changes": report["changes"], "action": "unchanged"}
    anchor = (
        git(
            "commit-tree",
            tree,
            *parents,
            "-m",
            f"chore(baseline): snapshot local base source\n\nDataSwarm-Base-Snapshot: 1\nProduct-from: {head}\n",
        )
        .stdout.decode()
        .strip()
    )
    git("update-ref", ref, anchor, old or "")
    return {"branch": branch, "anchor": anchor, "changes": report["changes"], "action": "snapshot"}


def main() -> int:
    """CLI for local restore/status/snapshot; never pushes or edits the tracked patch."""
    parser = argparse.ArgumentParser(description="开源仓同目录开发：恢复、检查和保存基座快照")
    commands = parser.add_subparsers(dest="command", required=True)
    restore_parser = commands.add_parser("restore")
    restore_parser.add_argument("--discard", action="store_true", help="显式丢弃本地基座源码修改")
    commands.add_parser("status")
    snapshot_parser = commands.add_parser("snapshot")
    snapshot_parser.add_argument("--branch", help="本地快照分支，必须以 base-workspace/ 开头")
    args = parser.parse_args()
    if args.command == "restore":
        report = restore(discard=args.discard)
    elif args.command == "status":
        report = status()
    else:
        report = snapshot(args.branch)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.command == "snapshot":
        print("下一步：验证后运行 archive_delta.py --dev-ref " + report["branch"] + " --dry-run")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ForkError, OSError, ValueError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        sys.exit(1)
