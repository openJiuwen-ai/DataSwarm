#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Git object helpers for V6 patch-only MRs.

Only retained upstream source directory differences enter the patch. All public product files, especially
independently maintained documentation, are inherited unchanged from the MR target.
Baseline identity is ordinary product configuration; archive provenance lives in trailers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _source_layout import (
    BASE_SOURCE_DIRS,
    BASE_SOURCE_PATHS,
    is_base_agent_guide as is_base_agent_guide,
    is_base_source,
)  # noqa: E402

_ENV_REPO = os.environ.get("DATASWARM_FORK_REPO", "").strip()  # 测试用：指向沙箱仓库
REPO_ROOT = Path(_ENV_REPO).resolve() if _ENV_REPO else Path(__file__).resolve().parents[3]

# ----------------------------------------------------------- 归档路径口径（唯一规则）
# 基座代码及其配套沙箱共用一条锁定基线；产品技能走普通源码 MR。
BASELINE_FILE = "dataswarm/baseline.json"
# 补丁固定位置：外部 CI 工程脚本按这个名字引用
ARCHIVE_ROOT = "dataswarm"
PATCH_FILE = "dataswarm/patch/dataswarm.patch"
ARCHIVE_TRAILER = "Archive-from"
# 归档 commit message trailer（还原元信息唯一载体，MR 分支不设附属清单文件）
BASELINE_REPO_TRAILER = "Baseline-Repo"
BASELINE_TAG_TRAILER = "Baseline-Tag"
BASELINE_COMMIT_TRAILER = "Baseline-Commit"
ARCHIVE_FORMAT_TRAILER = "Archive-Format"
ARCHIVE_TARGET_TRAILER = "Archive-target"
GIT_BIN = shutil.which("git") or "git"

# stdout 与 stderr 分别判定（Windows 下两者编码可能不同：管道/控制台差异会使
# 一方 utf-8 另一方 locale——只判 stdout 会漏 reconfigure stderr，traceback 乱码）
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if _stream.encoding and _stream.encoding.lower() not in ("utf-8", "utf8") and _reconfigure:
        _reconfigure(encoding="utf-8")


class ForkError(RuntimeError):
    """归档工具失败。"""


def git(
    *args: str, env: dict | None = None, check: bool = True, input: bytes | None = None
) -> subprocess.CompletedProcess:
    proc = subprocess.run([GIT_BIN, *args], cwd=REPO_ROOT, capture_output=True, env=env, input=input)
    if check and proc.returncode != 0:
        raise ForkError(f"git {' '.join(args)}\n{proc.stderr.decode('utf-8', errors='replace').strip()}")
    return proc


def rev(ref: str) -> str | None:
    """解析为完整 sha；引用不存在返回 None。"""
    proc = git("rev-parse", "--verify", "--quiet", ref, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode().strip()


def is_ancestor(ancestor: str, descendant: str) -> bool:
    return git("merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


# ---------------------------------------------------------------- 配置


def parse_yaml_subset(text: str) -> dict:
    """解析 fork_config 的极简 YAML 子集（顶层 section：dict 或 list）。"""
    data: dict = {}
    section: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace():
            section = stripped.split(":", 1)[0].strip()
            data.setdefault(section, {})
            continue
        if section is None:
            continue
        if stripped.startswith("- "):
            if not isinstance(data[section], list):
                data[section] = []  # 首见列表项——顶层 `key:` 无法预知类型，此处切换为 list
            data[section].append(stripped[2:].strip())
            continue
        if isinstance(data[section], dict) and ":" in stripped:
            key, _, value = stripped.partition(":")
            # 剥离行内注释（空格+# 起；URL/SHA 等值内连续 # 不受影响）
            data[section][key.strip()] = re.split(r"\s#", value.strip())[0].strip()
    return data


def load_config(path: str | Path | None = None) -> dict:
    cfg_path = Path(path) if path else FORK_CONFIG
    if not cfg_path.is_file():
        raise ForkError(f"fork 配置不存在: {cfg_path}")
    data = parse_yaml_subset(cfg_path.read_text(encoding="utf-8"))
    for section in ("mr_hub", "archive", "baseline"):
        if not isinstance(data.get(section), dict):
            raise ForkError(f"fork 配置缺 {section} 段: {cfg_path}")
    baseline = REPO_ROOT / BASELINE_FILE
    if baseline.is_file():
        data["baseline"] = json.loads(baseline.read_text(encoding="utf-8"))
    if not data["baseline"].get("repo") or not data["baseline"].get("ref"):
        raise ForkError(f"缺 baseline.repo/ref: {cfg_path}")
    # Contributor endpoints belong to this clone's Git config, never to shared Agent rules.
    for key, section, field in (
        ("hub-remote", "mr_hub", "remote"),
        ("hub-branch", "mr_hub", "branch"),
        ("fork-remote", "archive", "remote"),
        ("archive-branch", "archive", "branch"),
    ):
        value = git("config", "--get", "dataswarm.delivery." + key, check=False)
        if value.returncode == 0 and value.stdout.strip():
            data[section][field] = value.stdout.decode().strip()
    return data


FORK_DIR = REPO_ROOT / "scripts" / "dataswarm" / "fork"
FORK_CONFIG = FORK_DIR / "fork_config.yaml"


def dev_hub_branch(cfg: dict) -> str:
    """Legacy callers may supply a source branch; new archives default to the explicit current ref."""
    return str(cfg.get("dev_hub", {}).get("branch") or "HEAD")


def mr_hub_branch(cfg: dict) -> str:
    branch = cfg["mr_hub"].get("branch")
    if not branch:
        raise ForkError(
            "未指定 MR 目标分支；使用 --hub-branch 或 git config --local dataswarm.delivery.hub-branch <目标分支>"
        )
    return str(branch)


def delivery_remote(cfg: dict, section: str) -> str:
    """Require a locally selected remote rather than guessing a contributor's repository topology."""
    remote = cfg[section].get("remote")
    if not remote:
        option = "--hub-remote" if section == "mr_hub" else "--target-remote"
        raise ForkError(f"未指定远端；使用 {option}，或配置本地 dataswarm.delivery 的对应 remote")
    if git("remote", "get-url", str(remote), check=False).returncode:
        raise ForkError(f"远端 {remote} 不存在；请先核对 git remote -v 并配置正确地址")
    return str(remote)


def archive_branch(cfg: dict) -> str:
    return str(cfg["archive"].get("branch") or "MR")


def ensure_baseline_tag(tag: str) -> None:
    """Fetch a missing tag from the repository pinned by baseline metadata."""
    ref = f"refs/tags/{tag}"
    if rev(f"{ref}^{{commit}}") is not None:
        return
    cfg = load_config()
    src = cfg["baseline"]["repo"]
    print(f"[*] 浅 fetch 基线 tag {tag}（源: {src}）...")
    git("fetch", "--depth=1", "--no-tags", src, f"+{ref}:{ref}")


# ---------------------------------------------------------------- 差异分类（V5：补丁只含基座改动）


def is_patch_scope(path: str, status: str) -> bool:
    """Only direct changes inside the base source tree belong in the archive patch."""
    return is_base_source(path)


def unquote_git_path(value: str) -> str:
    """还原 git diff 头里带引号转义的路径（八进制转义按 UTF-8 字节解码）。

    未加引号的路径原样返回；``\\NNN`` 八进制转义逐字节还原，``\\\\`` 与 ``\\"`` 还原成
    字面上的反斜杠和引号。未知转义原样保留（不吞字符）。
    """
    if not (value.startswith('"') and value.endswith('"')):
        return value
    body = value[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in ("\\", '"'):
                out += nxt.encode("utf-8")
                i += 2
                continue
            if nxt in "01234567" and body[i + 1 : i + 4].isdigit():
                out.append(int(body[i + 1 : i + 4], 8))
                i += 4
                continue
        out += ch.encode("utf-8")
        i += 1
    return out.decode("utf-8", errors="replace")


# 补丁段落头之后几行内必须出现这些行之一，才认定是真正的段落头——
# 防止文件内容里嵌着示例补丁文本（同样以 "diff --git " 开头）把段落切错。
_HEADER_FOLLOWERS = re.compile(r"^(index |new file mode|deleted file mode|old mode|new mode|similarity index)")


def _split_patch_sections(patch: bytes) -> list[list[bytes]]:
    """按段落切分补丁文本。段落头 = ``diff --git a/X b/Y``，且其后 4 行内出现
    ``index``/mode 行（真实段落头的固定伴随行）。"""
    lines = patch.split(b"\n")
    sections: list[list[bytes]] = []
    current: list[bytes] | None = None
    for index, line in enumerate(lines):
        if line.startswith(b"diff --git "):
            followers = lines[index + 1 : index + 5]
            if any(_HEADER_FOLLOWERS.match(item.decode("utf-8", "replace")) for item in followers):
                current = [line]
                sections.append(current)
                continue
        if current is not None:
            current.append(line)
    return sections


def _section_new_path(section: list[bytes]) -> str:
    """段落头 → 新文件路径（b 侧，带引号转义时还原）。"""
    header = section[0].decode("utf-8", errors="replace")
    rest = header[len("diff --git ") :]
    # 两侧路径：带引号时找到收尾引号（转义感知）；不加引号时路径本身可能含空格
    # （git 对含空格的路径不加引号），按最后一个 " b/" 切开
    if rest.startswith('"'):
        closing = 1
        while closing < len(rest):
            if rest[closing] == "\\":
                closing += 2
                continue
            if rest[closing] == '"':
                break
            closing += 1
        second = rest[closing + 2 :]
    else:
        marker = rest.rfind(" b/")
        second = rest[marker + 1 :] if marker != -1 else rest
    path = unquote_git_path(second.strip())
    return path[2:] if path.startswith("b/") else path


def filter_patch_bytes(patch: bytes, keep_paths: set[str]) -> bytes:
    """按文件段落过滤补丁：只保留 ``keep_paths`` 里的路径，其余段落整段移除。

    用于把「正常合入」的新增文件从全量差异里剥离，补丁只剩基座改动。
    """
    sections = _split_patch_sections(patch)
    kept: list[bytes] = []
    for section in sections:
        if _section_new_path(section) in keep_paths:
            kept.append(b"\n".join(section))
    if not kept:
        return b""
    return b"\n".join(kept) + b"\n"


# ---------------------------------------------------------------- 树差异与归档集合


def changed_entries(baseline_tag: str, anchor_ref: str) -> list[tuple[str, str, str, str]]:
    """`git diff --raw -z --no-renames <tag>..<anchor>` -> [(status, path, new_mode, new_sha)]。

    -z 格式：`:oldmode newmode oldsha newsha status` NUL `path` NUL（rename 已禁用，R/C 不出现）。
    """
    out = git("diff", "--raw", "--no-abbrev", "-z", "--no-renames", f"{baseline_tag}..{anchor_ref}").stdout
    chunks = out.split(b"\0")
    entries: list[tuple[str, str, str, str]] = []
    i = 0
    while i + 1 < len(chunks):
        header = chunks[i].decode("utf-8", "replace")
        path = chunks[i + 1].decode("utf-8", "replace")
        if not header.startswith(":"):
            i += 1
            continue
        parts = header[1:].split(" ")
        if len(parts) < 5:
            raise ForkError(f"无法解析 diff 条目: {header!r}")
        _old_mode, new_mode, _old_sha, new_sha, status = parts[:5]
        entries.append((status[:1], path, new_mode, new_sha))
        i += 2
    return entries


def gen_patch_bytes(baseline_tag: str, anchor_ref: str) -> bytes:
    """生成补丁：基线 → anchor 的差异里，只保留基座改动（见 :func:`is_patch_scope`）。

    其余（DataSwarm 新增的文件段落）被 :func:`filter_patch_bytes` 剥离——它们作为
    MR 分支的正常文件合入，不再打进补丁。
    """
    docs = [
        p
        for _status, p, _mode, _sha in changed_entries(baseline_tag, anchor_ref)
        if p.startswith(BASE_SOURCE_PATHS) and not is_base_source(p)
    ]
    return git(
        "-c",
        "core.autocrlf=false",
        "diff",
        "--no-renames",
        "--binary",
        "--full-index",
        baseline_tag,
        anchor_ref,
        "--",
        *BASE_SOURCE_PATHS,
        *[":(exclude,literal)" + p for p in docs],
    ).stdout


def build_archive_set(baseline_tag: str, anchor_ref: str) -> tuple[dict[str, tuple[str, str]], bytes, dict]:
    """Return only a base patch; product files are never collected from the source anchor."""
    counts: dict = {"patch": {"A": 0, "M": 0, "D": 0}, "files": 0}
    for status, path, mode, sha in changed_entries(baseline_tag, anchor_ref):
        if is_patch_scope(path, status):
            counts["patch"][status] += 1
    return {}, gen_patch_bytes(baseline_tag, anchor_ref), counts


def list_tree(ref: str, path: str | None = None) -> dict[str, tuple[str, str]]:
    """{path: (mode, blob)}（关闭 quotePath，兼容中文路径；忽略 gitlink）。

    path 非空时只列该路径（目录=整树，文件=单条目）。
    """
    args = ["-c", "core.quotePath=false", "ls-tree", "-r", "-z", ref]
    if path is not None:
        args += ["--", path]
    out = git(*args).stdout
    entries: dict[str, tuple[str, str]] = {}
    for raw in out.split(b"\0"):
        if not raw:
            continue
        meta, _, p = raw.partition(b"\t")
        mode, typ, sha = meta.decode().split(" ")
        if typ not in {"blob", "commit"}:
            raise ForkError(f"不支持的 Git 条目: {typ}")
        entries[p.decode("utf-8")] = (mode, sha)
    return entries


def hash_blob(content: bytes) -> str:
    """写入 blob 并返回 sha。"""
    return git("hash-object", "-w", "--stdin", input=content).stdout.decode().strip()


def write_tree(files: dict[str, tuple[str, str]]) -> str:
    """临时 index 构造树（对象层，不落工作区）。"""
    with tempfile.TemporaryDirectory(prefix="dataswarm-archive-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "archive.index")}
        git("read-tree", "--empty", env=env)
        if files:
            lines = [f"{mode} {sha}\t{path}".encode("utf-8") for path, (mode, sha) in sorted(files.items())]
            git("update-index", "--index-info", env=env, input=b"\n".join(lines) + b"\n")
        return git("write-tree", env=env).stdout.decode().strip()


def overlay_tree_files(tree: str, files: dict[str, tuple[str, str]]) -> str:
    """在已有树上覆盖/新增文件（对象层）：read-tree → update-index --index-info → write-tree。"""
    with tempfile.TemporaryDirectory(prefix="dataswarm-overlay-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "overlay.index")}
        git("read-tree", tree, env=env)
        if files:
            lines = [f"{mode} {sha}\t{path}".encode("utf-8") for path, (mode, sha) in sorted(files.items())]
            git("update-index", "--index-info", env=env, input=b"\n".join(lines) + b"\n")
        return git("write-tree", env=env).stdout.decode().strip()


def apply_patch_tree(baseline_tag: str, patch_bytes: bytes) -> str:
    """对象层真实回放：基线树 + git apply --cached。

    全程临时 index，不经文件系统（Windows/Linux 零差异）；patch 文本的可应用性、
    binary/eol 编码在此实打实验证。空 patch 直接返回基线树。
    """
    with tempfile.TemporaryDirectory(prefix="dataswarm-verify-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "compose.index")}
        git("read-tree", base_tree(baseline_tag), env=env)
        if patch_bytes.strip():
            patch_path = Path(tmp) / "dataswarm.patch"
            patch_path.write_bytes(patch_bytes)
            proc = git("-c", "core.autocrlf=false", "apply", "--cached", str(patch_path), env=env, check=False)
            if proc.returncode != 0:
                raise ForkError(
                    f"patch 无法应用于基线 {baseline_tag}（基线漂移或生成缺陷）:\n"
                    + proc.stderr.decode("utf-8", errors="replace").strip()
                )
        tree = git("write-tree", env=env).stdout.decode().strip()
        outside = [p for p in list_tree(tree) if not is_patch_scope(p, "A")]
        if outside:
            raise ForkError("patch 包含基座外文件: " + ", ".join(outside[:10]))
        return tree


def base_tree(ref: str) -> str:
    """Return a root tree containing only the upstream source subtree."""
    return write_tree(
        {
            p: value
            for directory in BASE_SOURCE_DIRS
            for p, value in list_tree(ref, directory + "/").items()
            if is_base_source(p)
        }
    )


def verify_patch_only(tree: str, target: str) -> None:
    """Reject any archive change outside the single patch path, including mode changes."""
    outside = [p for p in tree_diff_paths(tree, target) if p != PATCH_FILE]
    if outside:
        raise ForkError("归档不得修改非 patch 文件: " + ", ".join(outside[:20]))


def compose_tree(baseline_tag: str, patch_bytes: bytes, file_entries: dict[str, tuple[str, str]]) -> str:
    """双通道还原（归档自检与 verify 共用）：基线树 + apply 补丁 + 覆盖正常合入的文件。"""
    return overlay_tree_files(apply_patch_tree(baseline_tag, patch_bytes), file_entries)


def tree_diff_paths(tree_a: str, tree_b: str) -> list[str]:
    """两个树对象之间的路径差异（关闭 quotePath，兼容中文路径）。"""
    out = git("-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", tree_a, tree_b).stdout
    return [p.decode("utf-8") for p in out.split(b"\n") if p]


# ---------------------------------------------------------------- 生成物（commit message trailer）

ARCHIVE_TITLE_PREFIX = "chore(archive): "
ARCHIVE_TITLE_MAX = 100  # 标题总长上限（中文按字符计），超出截断加 …

# GitCode `!116 merge ...` / git `Merge branch ...` 等合并提交，对 MR 读者零信息
_MERGE_SUBJECT_RE = re.compile(r"^(!\d+\s+)?merge\b", re.IGNORECASE)
# Conventional Commits 前缀（`docs(rules): `）——标题已带 chore(archive)，不再嵌套 type
_CONV_PREFIX_RE = re.compile(r"^[A-Za-z]+(\([^)]*\))?!?:\s+")


def _oneline_subject(line: str) -> str:
    """`git log --oneline` 行 → subject（去掉短 sha 前缀）。"""
    _, _, subject = line.partition(" ")
    return subject.strip()


def _plain_subject(subject: str) -> str:
    """去掉 Conventional Commits 前缀；剥空则保留原文。"""
    return _CONV_PREFIX_RE.sub("", subject, count=1) or subject


def _is_merge_commit(line: str) -> bool:
    """是否 merge 类提交（subject 以 `!NN merge` / `merge` 开头）。"""
    return bool(_MERGE_SUBJECT_RE.match(_oneline_subject(line)))


def _delivered_commits(dev_commits: list[str] | None) -> list[str]:
    """本次交付的有效提交（过滤 merge 类），保留原始行（含短 sha）供正文引用。"""
    return [c.strip() for c in (dev_commits or []) if c.strip() and not _is_merge_commit(c)]


def _archive_title(anchor_sha: str, delivered: list[str]) -> str:
    """标题即交付摘要：取非 merge 提交的 subject；无有效提交才回落为锚点说明。

    1 条 → 原样；2 条 → 「A；B」；多条 → 「A；B 等 N 项」；超长截断。
    """
    subjects = [_plain_subject(_oneline_subject(c)) for c in delivered]
    if not subjects:
        return f"{ARCHIVE_TITLE_PREFIX}归档基座 patch@{anchor_sha[:12]}"
    if len(subjects) <= 2:
        summary = "；".join(subjects)
    else:
        summary = f"{subjects[0]}；{subjects[1]} 等 {len(subjects)} 项"
    budget = ARCHIVE_TITLE_MAX - len(ARCHIVE_TITLE_PREFIX)
    if len(summary) > budget:
        summary = summary[: budget - 1] + "…"
    return ARCHIVE_TITLE_PREFIX + summary


def archive_commit_message(anchor_sha: str, cfg: dict, counts: dict, dev_commits: list[str] | None = None) -> str:
    """归档提交信息：可读交付摘要 + 还原元信息 trailer（MR 分支唯一元信息载体）。

    标题是本次交付内容的摘要（merge 类提交不计入）；anchor / 基线 / 统计留在正文。

    trailer：
        Archive-from:   锚点 commit（溯源/漂移检测）
        Baseline-Repo:  基线仓 URL（还原用）
        Baseline-Tag:   基线 tag（还原用）
    """
    pc = counts["patch"]
    delivered = _delivered_commits(dev_commits)
    skipped = len(dev_commits or []) - len(delivered)
    lines = [
        _archive_title(anchor_sha, delivered),
        "",
        f"anchor: {anchor_sha}",
        f"baseline: {cfg['baseline']['ref']}",
        f"patch: A={pc['A']} M={pc['M']} D={pc['D']}（基座改动：clone 基线 tag + apply 后，基座成为 DataSwarm 版）",
        "仅更新 patch；代码、技能、文档、配置和其他文件通过普通 MR 合入开源仓。",
        "",
        "还原：仅导出锁定基座 jiuwenswarm/ 与配套 jiuwenbox/，应用 patch，再使用开源仓当前产品源码。",
    ]
    if delivered:
        shown = delivered[:15]
        skip_n = f"，已略过 merge {skipped} 个" if skipped else ""
        lines += ["", f"本次交付（来源提交 {len(delivered)} 个{skip_n}）:"]
        lines += [f"- {c[:80]}" for c in shown]
        hidden = len(delivered) - len(shown)
        if hidden > 0:
            lines.append(f"… 另有 {hidden} 个提交未列出")
    lines += [
        "",
        f"{ARCHIVE_TRAILER}: {anchor_sha}",
        f"{BASELINE_REPO_TRAILER}: {cfg['baseline']['repo']}",
        f"{BASELINE_TAG_TRAILER}: {cfg['baseline']['ref']}",
        f"{BASELINE_COMMIT_TRAILER}: {cfg['baseline'].get('commit') or rev(cfg['baseline']['ref'] + '^{commit}')}",
        f"{ARCHIVE_FORMAT_TRAILER}: 6",
    ]
    return "\n".join(lines) + "\n"


def commit_message(ref: str) -> str:
    """读取提交完整 message（标题 + 正文 + trailer）。"""
    return git("log", "-1", "--format=%B", ref).stdout.decode("utf-8", "replace")


def parse_archive_trailers(ref: str) -> dict[str, str]:
    """读取归档 commit 的还原元信息 trailer。

    Returns:
        {"archive-from": ..., "baseline-repo": ..., "baseline-tag": ...}（存在的键）
    """
    msg = commit_message(ref)
    out: dict[str, str] = {}
    for line in msg.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        if key in (
            ARCHIVE_TRAILER.lower(),
            BASELINE_REPO_TRAILER.lower(),
            BASELINE_TAG_TRAILER.lower(),
            BASELINE_COMMIT_TRAILER.lower(),
            ARCHIVE_FORMAT_TRAILER.lower(),
            ARCHIVE_TARGET_TRAILER.lower(),
        ):
            out[key] = value.strip()
    return out


def last_archive_from(commit: str) -> str | None:
    """读取提交 trailer Archive-from（无则 None）。"""
    return parse_archive_trailers(commit).get(ARCHIVE_TRAILER.lower())
