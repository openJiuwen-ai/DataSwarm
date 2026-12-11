#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Assemble the public checkout with the locked upstream jiuwenswarm and companion jiuwenbox subtrees.

Product code/docs/config come from the requested public Git ref, never an internal archive snapshot.
--ref defaults to HEAD. --output chooses an isolated build directory; no source files are overwritten.
"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _source_layout import BASE_SOURCE_DIRS, BASE_SOURCE_PATHS, is_base_agent_guide, is_base_source  # noqa: E402

REPO_ROOT = Path(os.environ.get("DATASWARM_FORK_REPO") or Path(__file__).resolve().parents[2]).resolve()
BUILD_DIR = REPO_ROOT / "build"
PATCH_FILE = "dataswarm/patch/dataswarm.patch"
BASELINE_FILE = "dataswarm/baseline.json"
GIT = shutil.which("git") or "git"


def _remove_build(path: Path) -> None:
    """Remove an already validated owned build, handling Git's read-only Windows object files."""

    def writable(function, name, error):
        if not isinstance(error, PermissionError):
            raise error
        os.chmod(name, stat.S_IWRITE)
        function(name)

    shutil.rmtree(path, onexc=writable)


class AssembleError(RuntimeError):
    """The public checkout cannot be reconstructed safely."""


def git(
    *args: str, cwd: Path | None = None, check: bool = True, input: bytes | None = None
) -> subprocess.CompletedProcess:
    """Run Git without shell expansion, keeping object bytes intact."""
    result = subprocess.run(
        [GIT, "-c", "core.autocrlf=false", *args],
        cwd=cwd or REPO_ROOT,
        input=input,
        capture_output=True,
        env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"},
    )
    if check and result.returncode:
        raise AssembleError(f"git {' '.join(args)}\n{result.stderr.decode('utf-8', 'replace')}")
    return result


def _extract(data: bytes, destination: Path) -> list[str]:
    executable = []
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for item in archive:
            target = (destination / item.name).resolve()
            if not target.is_relative_to(destination.resolve()) or item.issym() or item.islnk():
                raise AssembleError(f"Unsafe archive member: {item.name}")
            archive.extract(item, destination, filter="data")
            if item.isfile() and item.mode & 0o111:
                executable.append(item.name)
    return executable


def assemble(ref: str, destination: Path, *, refresh: bool = False) -> dict:
    """Assemble a fresh, owned build from Git objects; refuse to erase unrelated directories."""
    source_commit = git("rev-parse", f"{ref}^{{commit}}").stdout.decode().strip()
    raw = git("show", f"{source_commit}:{BASELINE_FILE}")
    meta = json.loads(raw.stdout)
    if meta.get("format_version") != 6 or meta.get("source_paths") != list(BASE_SOURCE_PATHS):
        raise AssembleError("V6 baseline.json 必须引入 jiuwenswarm/ 与配套 jiuwenbox/")
    if not meta.get("commit") or not meta.get("repo") or not meta.get("ref"):
        raise AssembleError("baseline.json 缺 repo/ref/commit")
    destination = destination.resolve()
    if destination == REPO_ROOT or destination in REPO_ROOT.parents:
        raise AssembleError("构建输出不能覆盖源码仓库")
    marker = destination / ".dataswarm-build.json"
    if destination.exists():
        if not marker.is_file():
            raise AssembleError("输出不是受管构建目录；请指定新的 --output")
        if not refresh:
            raise AssembleError("输出已存在；使用 --refresh 从零重建")
    with tempfile.TemporaryDirectory(prefix="dataswarm-assemble-", dir=destination.parent) as tmp:
        temporary = Path(tmp)
        objects = temporary / "base"
        git("init", "-q", str(objects))
        repo = os.environ.get("DATASWARM_BASELINE_REPO") or meta["repo"]
        # A locally available pinned object avoids a network clone; the SHA is still checked below.
        local = git("cat-file", "-e", f"{meta['commit']}^{{commit}}", check=False)
        origin = str(REPO_ROOT) if local.returncode == 0 else repo
        git("fetch", "--depth=1", "--no-tags", origin, meta["commit"], cwd=objects)
        actual = git("rev-parse", "FETCH_HEAD^{commit}", cwd=objects).stdout.decode().strip()
        if actual != meta["commit"]:
            raise AssembleError("基线 commit 与锁定版本不一致")
        stage = temporary / "tree"
        stage.mkdir()
        # Replay in Git's index, preserving binary content and executable modes even on Windows.
        git("read-tree", "--empty", cwd=objects)
        for directory in BASE_SOURCE_DIRS:
            git("read-tree", f"--prefix={directory}/", f"{actual}:{directory}", cwd=objects)
        baseline_paths = git("ls-files", "-z", cwd=objects).stdout.split(b"\0")
        ordinary_docs = [p for p in baseline_paths if p and not is_base_source(p.decode("utf-8"))]
        if ordinary_docs:
            git("update-index", "--force-remove", "-z", "--stdin", cwd=objects, input=b"\0".join(ordinary_docs) + b"\0")
        patch_result = git("show", f"{source_commit}:{PATCH_FILE}", check=False)
        if patch_result.returncode:
            raise AssembleError("开源分支缺 patch；请先通过归档 MR 合入")
        if patch_result.stdout.strip():
            patch_file = temporary / "source.patch"
            patch_file.write_bytes(patch_result.stdout)
            git("apply", "--cached", "--check", str(patch_file), cwd=objects)
            git("apply", "--cached", str(patch_file), cwd=objects)
        paths = git("ls-files", "-z", cwd=objects).stdout.split(b"\0")
        if any(path and not is_base_source(path.decode("utf-8")) for path in paths):
            raise AssembleError("patch 包含基座外文件")
        base_tree = git("write-tree", cwd=objects).stdout.decode().strip()
        executable = _extract(git("archive", base_tree, cwd=objects).stdout, stage)
        git("init", "-q", str(stage))
        # Product files are the public checkout itself. Never restore product files from a source anchor.
        product = git("archive", source_commit, "--", ".",
                      *[":(exclude)" + directory for directory in BASE_SOURCE_DIRS],
                      ":(exclude)dataswarm/patch").stdout
        executable.extend(_extract(product, stage))
        public_paths = git("ls-tree", "-r", "--name-only", "-z", source_commit, "--", *BASE_SOURCE_PATHS).stdout
        documentation = [
            p.decode("utf-8") for p in public_paths.split(b"\0") if p and not is_base_source(p.decode("utf-8"))
            and not is_base_agent_guide(p.decode("utf-8"))
        ]
        if documentation:
            executable.extend(_extract(git("archive", source_commit, "--", *documentation).stdout, stage))
        details = {
            "source_commit": source_commit,
            "baseline": meta,
            "patch_blob": git("rev-parse", f"{source_commit}:{PATCH_FILE}").stdout.decode().strip(),
        }
        (stage / ".dataswarm-build.json").write_text(
            json.dumps(details, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        git("-c", "core.autocrlf=false", "add", "-A", "-f", cwd=stage)
        if executable:
            git(
                "update-index",
                "--chmod=+x",
                "-z",
                "--stdin",
                cwd=stage,
                input=b"\0".join(name.encode("utf-8") for name in executable) + b"\0",
            )
        git(
            "-c",
            "user.name=DataSwarm build",
            "-c",
            "user.email=build@dataswarm.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "build: assemble public code and upstream patch",
            cwd=stage,
        )
        # Only replace an explicitly marked build directory, after the new build has passed all checks.
        if destination.exists():
            _remove_build(destination)
        shutil.move(str(stage), str(destination))
    return details


def main() -> int:
    """CLI shared by ordinary source MRs and patch MRs."""
    parser = argparse.ArgumentParser(description="开源源码 + 基座子树 + patch → 完整构建树")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--output", type=Path, default=BUILD_DIR)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    details = assemble(args.ref, args.output, refresh=args.refresh)
    print(f"[OK] {args.output}: public {details['source_commit'][:12]} + jiuwenswarm/ + jiuwenbox/ + patch")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (AssembleError, OSError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        sys.exit(1)
