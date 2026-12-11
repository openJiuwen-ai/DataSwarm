# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Git tests for patch-only archives and preservation of public source/docs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

FORK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FORK_DIR))


def git(repo, *args, check=True, input=None, env=None):
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "test",
            "GIT_CONFIG_KEY_1": "user.email",
            "GIT_CONFIG_VALUE_1": "test@example.invalid",
            **(env or {}),
        },
    )
    if check:
        assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    return result.stdout.decode("utf-8", "replace").strip()


def write(repo, name, data):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)


def commit(repo, title):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", title)
    return git(repo, "rev-parse", "HEAD")


def tool(repo, name, *args):
    return subprocess.run(
        [sys.executable, str(FORK_DIR / name), *args],
        cwd=repo,
        env={
            **os.environ,
            "DATASWARM_FORK_REPO": str(repo),
            "PYTHONIOENCODING": "utf-8",
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "test",
            "GIT_CONFIG_KEY_1": "user.email",
            "GIT_CONFIG_VALUE_1": "test@example.invalid",
        },
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )


@pytest.fixture
def sandbox(tmp_path):
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-q", "-b", "develop-refactor", str(repo))
    write(repo, "jiuwenswarm/base.py", "old\n")
    write(repo, "jiuwenswarm/drop.py", "drop\n")
    write(repo, "jiuwenbox/src/jiuwenbox/server.py", "sandbox old\n")
    write(repo, "jiuwenbox/drop.py", "sandbox drop\n")
    write(repo, "jiuwenbox/README.md", "baseline sandbox guide\n")
    write(repo, "jiuwenbox/README_CN.md", "baseline localized guide\n")
    write(repo, "jiuwenbox/docs/server_api.md", "baseline API guide\n")
    write(repo, "jiuwenbox/docs/retired.rst", "baseline retired guide\n")
    write(repo, "upstream-only.txt", "never restore upstream root\n")
    commit(repo, "baseline")
    git(repo, "tag", "-a", "-m", "annotated baseline", "base0.1")
    baseline = git(repo, "rev-parse", "HEAD")
    write(
        repo,
        "dataswarm/baseline.json",
        json.dumps(
            {
                "format_version": 6,
                "repo": str(repo),
                "ref": "base0.1",
                "commit": baseline,
                "source_paths": ["jiuwenswarm/", "jiuwenbox/"],
            }
        ),
    )
    write(
        repo,
        "scripts/dataswarm/fork/fork_config.yaml",
        "dev_hub:\n  repo: local\n  branch: develop-refactor\n"
        "mr_hub:\n  repo: local\n  branch: develop-refactor\n  remote: mr-hub\n"
        "archive:\n  branch: MR\n  remote: mr-fork\nbaseline:\n  repo: local\n  ref: base0.1\n",
    )
    write(repo, "dataswarm/module.py", "internal product\n")
    write(repo, "jiuwenswarm/AGENTS.md", "internal developer guide\n")
    write(repo, "docs/guide.md", "older internal document\n")
    write(repo, "pyproject.toml", "[project]\nname = 'test'\nversion = '1'\n")
    commit(repo, "internal product")
    write(repo, "jiuwenswarm/base.py", "changed\n")
    write(repo, "jiuwenbox/src/jiuwenbox/server.py", "sandbox changed\n")
    write(repo, "jiuwenbox/README.md", "internal sandbox guide\n")
    write(repo, "jiuwenbox/README_CN.md", "internal localized guide\n")
    write(repo, "jiuwenbox/docs/server_api.md", "internal API guide\n")
    (repo / "jiuwenbox/docs/retired.rst").unlink()
    write(repo, "jiuwenswarm/docs/new.md", "internal new guide\n")
    (repo / "jiuwenbox/drop.py").unlink()
    write(repo, "jiuwenswarm/\u6709 \u7a7a\u683c/new.py", "new\n")
    write(repo, "jiuwenswarm/new.bin", bytes(range(256)))
    (repo / "jiuwenswarm/drop.py").unlink()
    git(repo, "add", "-A")
    git(repo, "update-index", "--chmod=+x", "jiuwenswarm/base.py", "jiuwenbox/src/jiuwenbox/server.py")
    commit(repo, "base change")
    anchor = git(repo, "rev-parse", "HEAD")
    # Public source/docs evolve independently and must never be overwritten by the internal anchor.
    git(repo, "checkout", "-qb", "public")
    git(repo, "rm", "-qr", "jiuwenswarm", "jiuwenbox")
    (repo / "upstream-only.txt").unlink()
    write(repo, "dataswarm/module.py", "newer public product\n")
    write(repo, "docs/guide.md", "newer PUBLIC document\n")
    write(repo, "docs/public-only.md", "exists only in public repository\n")
    write(repo, "jiuwenswarm/AGENTS.md", "public guide is newer than internal guide\n")
    write(repo, "jiuwenbox/README.md", "public sandbox guide is newer\n")
    write(repo, "jiuwenbox/README_CN.md", "public localized guide\n")
    write(repo, "jiuwenbox/docs/server_api.md", "public API guide is newer\n")
    write(repo, "jiuwenbox/docs/retired.rst", "public guide intentionally retained\n")
    write(repo, "jiuwenswarm/docs/new.md", "public new guide\n")
    write(repo, "dataswarm/patch/dataswarm.patch", "")
    commit(repo, "public source is ahead")
    for remote in ("mr-hub", "mr-fork"):
        bare = tmp_path / (remote + ".git")
        git(tmp_path, "init", "--bare", "-q", str(bare))
        git(repo, "remote", "add", remote, str(bare))
    git(repo, "push", "-q", "mr-hub", "public:develop-refactor")
    git(repo, "checkout", "-q", "develop-refactor")
    return repo, anchor


def test_channel_classification():
    import _fork_lib as lib

    for status in ("A", "M", "D"):
        assert lib.is_patch_scope("jiuwenswarm/a.py", status)
        assert lib.is_patch_scope("jiuwenbox/src/a.py", status)
        assert not lib.is_patch_scope("jiuwenbox/README.md", status)
        for document in (
            "jiuwenbox/docs/server_api.md",
            "jiuwenbox/docs/retired.rst",
            "jiuwenbox/README_CN.md",
            "jiuwenswarm/docs/new.md",
        ):
            assert not lib.is_patch_scope(document, status)
        assert lib.is_patch_scope("jiuwenswarm/resources/agent/workspace/skills/example/SKILL.md", status)
        assert lib.is_patch_scope("jiuwenswarm/agents/prompt/template.md", status)
        for path in ("dataswarm/a.py", "dataswarm/skills/a/SKILL.md", "docs/a.md", "pyproject.toml", "tests/a.py"):
            assert not lib.is_patch_scope(path, status)
        assert not lib.is_patch_scope("jiuwenswarm/AGENTS.md", status)


def test_archive_preserves_ahead_public_files(sandbox):
    repo, anchor = sandbox
    result = tool(repo, "archive_delta.py", "--push")
    assert result.returncode == 0, result.stdout + result.stderr
    target = git(repo, "rev-parse", "mr-hub/develop-refactor")
    assert git(repo, "rev-parse", "MR^") == target
    assert git(repo, "diff", "--name-only", target, "MR") == "dataswarm/patch/dataswarm.patch"
    assert git(repo, "show", "MR:docs/guide.md") == "newer PUBLIC document"
    assert git(repo, "show", "MR:dataswarm/module.py") == "newer public product"
    assert git(repo, "show", "MR:docs/public-only.md") == "exists only in public repository"
    assert git(repo, "show", "MR:jiuwenswarm/AGENTS.md") == "public guide is newer than internal guide"
    patch = git(repo, "show", "MR:dataswarm/patch/dataswarm.patch")
    assert "jiuwenswarm/base.py" in patch and "GIT binary patch" in patch
    assert "jiuwenbox/src/jiuwenbox/server.py" in patch
    assert "jiuwenbox/README.md" not in patch
    assert "jiuwenbox/docs/" not in patch and "jiuwenswarm/docs/" not in patch
    assert "jiuwenbox/README_CN.md" not in patch
    assert git(repo, "show", "MR:jiuwenbox/docs/server_api.md") == "public API guide is newer"
    assert git(repo, "show", "MR:jiuwenbox/docs/retired.rst") == "public guide intentionally retained"
    assert git(repo, "show", "MR:jiuwenbox/README.md") == "public sandbox guide is newer"
    assert "dataswarm/module.py" not in patch and "docs/guide.md" not in patch
    verify = tool(repo, "verify_equivalence.py", "--archive-ref", "MR")
    assert verify.returncode == 0, verify.stdout + verify.stderr
    repeat = tool(repo, "archive_delta.py", "--dry-run")
    assert repeat.returncode == 0 and "up to date" in repeat.stdout


def test_public_ordinary_mr_advancing_is_preserved(sandbox):
    repo, _ = sandbox
    assert tool(repo, "archive_delta.py", "--push").returncode == 0
    git(repo, "checkout", "-q", "public")
    write(repo, "docs/guide.md", "PUBLIC document advances AGAIN\n")
    (repo / "docs/public-only.md").unlink()
    commit(repo, "ordinary documentation MR")
    git(repo, "push", "-q", "mr-hub", "public:develop-refactor")
    git(repo, "checkout", "-q", "develop-refactor")
    result = tool(repo, "archive_delta.py", "--push")
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(repo, "show", "MR:docs/guide.md") == "PUBLIC document advances AGAIN"
    assert "docs/public-only.md" not in git(repo, "ls-tree", "-r", "--name-only", "MR")
    assert git(repo, "diff", "--name-only", "mr-hub/develop-refactor", "MR") == "dataswarm/patch/dataswarm.patch"


def test_verify_rejects_non_patch_tampering(sandbox):
    repo, _ = sandbox
    assert tool(repo, "archive_delta.py", "--push").returncode == 0
    parent = git(repo, "rev-parse", "MR^")
    message = git(repo, "log", "-1", "--format=%B", "MR")
    git(repo, "checkout", "-q", "MR")
    write(repo, "docs/guide.md", "accidentally replaced with old internal docs\n")
    git(repo, "add", "-A")
    tree = git(repo, "write-tree")
    bad = git(repo, "commit-tree", tree, "-p", parent, "-m", message)
    git(repo, "update-ref", "refs/heads/MR", bad)
    git(repo, "checkout", "-q", "-f", "develop-refactor")
    result = tool(repo, "verify_equivalence.py", "--archive-ref", "MR")
    assert result.returncode != 0 and "docs/guide.md" in result.stderr


def test_archive_requires_real_target_branch(sandbox):
    repo, _ = sandbox
    git(repo, "push", "-q", "mr-hub", "--delete", "develop-refactor")
    result = tool(repo, "archive_delta.py", "--dry-run")
    assert result.returncode != 0


def test_anchor_rollback_rejected(sandbox):
    repo, old = sandbox
    write(repo, "jiuwenswarm/base.py", "second base version\n")
    commit(repo, "second base change")
    result = tool(repo, "archive_delta.py", "--push")
    assert result.returncode == 0, result.stdout + result.stderr
    result = tool(repo, "archive_delta.py", "--anchor", old, "--dry-run")
    assert result.returncode != 0 and "锚点回退" in result.stderr


def test_drift_rejected(sandbox):
    repo, _ = sandbox
    assert tool(repo, "archive_delta.py", "--push").returncode == 0
    git(repo, "checkout", "-q", "MR")
    write(repo, "docs/guide.md", "manual edit")
    commit(repo, "manual edit")
    git(repo, "push", "-q", "mr-fork", "MR")
    git(repo, "checkout", "-q", "develop-refactor")
    result = tool(repo, "archive_delta.py", "--dry-run")
    assert result.returncode != 0 and "外部手改" in result.stderr


def test_baseline_metadata_cannot_be_archived(sandbox):
    repo, _ = sandbox
    git(repo, "checkout", "-q", "public")
    metadata = json.loads((repo / "dataswarm/baseline.json").read_text(encoding="utf-8"))
    metadata["commit"] = "a" * 40
    write(repo, "dataswarm/baseline.json", json.dumps(metadata))
    commit(repo, "ordinary MR changes baseline")
    git(repo, "push", "-q", "mr-hub", "public:develop-refactor")
    git(repo, "checkout", "-q", "develop-refactor")
    result = tool(repo, "archive_delta.py", "--dry-run")
    assert result.returncode != 0 and "基线与开源目标不一致" in result.stderr


def test_assemble_uses_public_source_and_only_upstream_subtree(sandbox, tmp_path):
    repo, _ = sandbox
    result = tool(repo, "archive_delta.py", "--push")
    assert result.returncode == 0, result.stdout + result.stderr
    output = tmp_path / "assembled"
    script = FORK_DIR.parent / "assemble_build.py"
    env = {**os.environ, "DATASWARM_FORK_REPO": str(repo), "PYTHONIOENCODING": "utf-8"}
    command = [sys.executable, str(script), "--ref", "MR", "--output", str(output)]
    first = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    assert (output / "jiuwenswarm/base.py").read_text(encoding="utf-8") == "changed\n"
    assert git(output, "ls-tree", "HEAD", "jiuwenswarm/base.py").startswith("100755")
    assert not (output / "jiuwenswarm/drop.py").exists()
    assert not (output / "jiuwenbox/drop.py").exists()
    assert (output / "jiuwenbox/src/jiuwenbox/server.py").read_text(encoding="utf-8") == "sandbox changed\n"
    assert git(output, "ls-tree", "HEAD", "jiuwenbox/src/jiuwenbox/server.py").startswith("100755")
    assert (output / "jiuwenbox/README.md").read_text(encoding="utf-8") == "public sandbox guide is newer\n"
    assert not (output / "upstream-only.txt").exists()
    assert (output / "jiuwenbox/docs/server_api.md").read_text(encoding="utf-8") == "public API guide is newer\n"
    assert (output / "jiuwenbox/docs/retired.rst").read_text(
        encoding="utf-8"
    ) == "public guide intentionally retained\n"
    assert (output / "jiuwenbox/README_CN.md").read_text(encoding="utf-8") == "public localized guide\n"
    assert (output / "jiuwenswarm/docs/new.md").read_text(encoding="utf-8") == "public new guide\n"
    assert (output / "docs/guide.md").read_text(encoding="utf-8") == "newer PUBLIC document\n"
    assert (output / "dataswarm/module.py").read_text(encoding="utf-8") == "newer public product\n"
    assert not (output / "jiuwenswarm/AGENTS.md").exists()
    write(output, "stale-product.txt", "stale")
    again = subprocess.run([*command, "--refresh"], capture_output=True, text=True, encoding="utf-8", env=env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert not (output / "stale-product.txt").exists()


def test_baseline_upgrade_merges_only_source_subtree(sandbox):
    repo, anchor = sandbox
    git(repo, "checkout", "-q", "--detach", "base0.1")
    write(repo, "jiuwenswarm/upstream_new.py", "upstream new code\n")
    write(repo, "jiuwenbox/upstream_new.py", "upstream sandbox code\n")
    write(repo, "docs/guide.md", "UPSTREAM root document must never replace product document\n")
    commit(repo, "new upstream baseline")
    git(repo, "tag", "-a", "-m", "next annotated baseline", "base0.2")
    git(repo, "checkout", "-q", "develop-refactor")
    result = tool(repo, "sync_baseline.py", "base0.2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(repo, "rev-parse", "HEAD") == anchor
    assert git(repo, "show", "upgrade-base0.2:docs/guide.md") == "older internal document"
    assert git(repo, "show", "upgrade-base0.2:jiuwenswarm/base.py") == "changed"
    assert git(repo, "show", "upgrade-base0.2:jiuwenswarm/upstream_new.py") == "upstream new code"
    assert git(repo, "show", "upgrade-base0.2:jiuwenbox/upstream_new.py") == "upstream sandbox code"
    assert git(repo, "show", "upgrade-base0.2:jiuwenbox/src/jiuwenbox/server.py") == "sandbox changed"
    assert "jiuwenswarm/AGENTS.md" not in git(repo, "ls-tree", "-r", "--name-only", "upgrade-base0.2")
    assert git(repo, "diff", "--name-only", anchor, "upgrade-base0.2", "--", "docs") == ""


def test_archive_waits_for_ordinary_baseline_mr(sandbox):
    repo, _ = sandbox
    git(repo, "checkout", "-q", "public")
    (repo / "dataswarm/baseline.json").unlink()
    commit(repo, "baseline metadata not yet merged")
    git(repo, "push", "-q", "mr-hub", "public:develop-refactor")
    git(repo, "checkout", "-q", "develop-refactor")
    result = tool(repo, "archive_delta.py", "--push")
    assert result.returncode != 0
    assert "baseline.json" in result.stderr


@pytest.mark.parametrize(
    "path",
    [
        "deploy/yuanrong/deploy.sh",
        "deploy/observability/docker-compose.yml",
        "docker/Dockerfile.claw",
        "packages/jiuwenswarm-tui/setup.py",
        "scripts/build_tui.py",
        "scripts/nfs/setup.sh",
        "scripts/acceptance/workload.py",
        "scripts/legacy-build/build_all.sh",
        "scripts/jiuwenswarm.spec",
        "scripts/dw-ops/migrate_metadata_to_bigdata.py",
        "scripts/verify/verify_slimming.py",
        "jiuwenswarm/channels/web/frontend/AGENTS.md",
        "jiuwenbox/docs/server_api.md",
        ".doc_project_maintainer/INDEX.md",
        ".claude/skills/private/SKILL.md",
    ],
)
def test_unrelated_base_assets_never_use_product_delivery(path):
    from _source_layout import is_product_delivery_path

    assert not is_product_delivery_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "dataswarm/knowledge/service/__main__.py",
        "dataswarm/skills/dw-analysis/SKILL.md",
        "deploy/schema/ddl/dw_datasources.ddl.sqlite.sql",
        "packages/dwcli/src/dwcli/main.py",
        "scripts/dataswarm/assemble_build.py",
        "scripts/dev/start-knowledge-engine.sh",
        "scripts/dw-ops/migrate_semantic_availability.py",
        "scripts/verify/verify_metrics_mysql_e2e.py",
        "scripts/ci/run_ut_ci.sh",
        "docs/base-components/jiuwenbox-server-api.md",
        "third_party/playwright-mcp/package-lock.json",
    ],
)
def test_product_runtime_and_delivery_inputs_are_retained(path):
    from _source_layout import is_product_delivery_path

    assert is_product_delivery_path(path)
