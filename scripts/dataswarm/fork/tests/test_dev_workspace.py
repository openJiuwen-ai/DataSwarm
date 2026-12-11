# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Git coverage of ignored base development, update protection and patch snapshots."""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_fork_tools import commit, git, tool, write  # noqa: E402

pytest_plugins = ["test_fork_tools"]


@pytest.fixture
def public(sandbox):
    repo, _ = sandbox
    git(repo, "checkout", "-q", "public")
    git(repo, "rm", "-qr", "jiuwenswarm", "jiuwenbox")
    write(repo, ".gitignore", "/jiuwenswarm/\n/jiuwenbox/\n")
    commit(repo, "public development ignores restored base")
    return repo


def dev(repo, command, *args):
    return tool(repo, "dev_workspace.py", command, *args)


def test_restore_uses_live_product_and_leaves_main_index_untouched(public):
    repo = public
    git(repo, "config", "core.autocrlf", "true")
    write(repo, "dataswarm/module.py", "live uncommitted product\n")
    before = git(repo, "status", "--porcelain")
    result = dev(repo, "restore")
    assert result.returncode == 0, result.stderr
    assert (repo / "jiuwenswarm/base.py").read_text() == "old\n"
    assert (repo / "jiuwenbox/src/jiuwenbox/server.py").exists()
    assert (repo / "dataswarm/module.py").read_text() == "live uncommitted product\n"
    assert not (repo / "jiuwenbox/README.md").exists()
    assert git(repo, "status", "--porcelain") == before
    assert not git(repo, "ls-files", "jiuwenswarm/", "jiuwenbox/")
    assert not json.loads(dev(repo, "status").stdout)["changes"]


def test_snapshot_captures_binary_new_deleted_files_and_no_generated_files(public):
    repo = public
    assert dev(repo, "restore").returncode == 0
    write(repo, "jiuwenswarm/base.py", "edited\n")
    (repo / "jiuwenswarm/drop.py").unlink()
    write(repo, "jiuwenbox/new.bin", bytes(range(256)))
    write(repo, "jiuwenswarm/有 空格/new.py", "new\n")
    write(repo, "jiuwenswarm/node_modules/package/index.js", "generated\n")
    write(repo, "jiuwenswarm/.env", "private local config\n")
    write(repo, "jiuwenswarm/resources/agent/workspace/agent-data.json", "{}\n")
    head = git(repo, "rev-parse", "HEAD")
    result = dev(repo, "snapshot")
    assert result.returncode == 0, result.stderr
    branch = "base-workspace/public"
    first = git(repo, "rev-parse", branch)
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "show", branch + ":jiuwenswarm/base.py") == "edited"
    assert not git(repo, "ls-tree", "-r", "--name-only", branch, "--", "jiuwenswarm/drop.py")
    assert not git(repo, "ls-tree", "-r", "--name-only", branch, "--", "jiuwenswarm/node_modules", "jiuwenswarm/.env")
    assert not git(
        repo, "ls-tree", "-r", "--name-only", branch, "--", "jiuwenswarm/resources/agent/workspace/agent-data.json"
    )
    assert git(repo, "rev-parse", branch + ":jiuwenbox/new.bin") == git(repo, "hash-object", "jiuwenbox/new.bin")
    write(repo, "jiuwenswarm/base.py", "second edit\n")
    assert dev(repo, "snapshot").returncode == 0
    git(repo, "merge-base", "--is-ancestor", first, branch)
    assert git(repo, "show", branch + ":dataswarm/module.py") == "newer public product"
    # A snapshot can feed the existing archive tool; it need not change product HEAD or patch.
    result = tool(repo, "archive_delta.py", "--dev-ref", branch, "--push")
    assert result.returncode == 0, result.stdout + result.stderr
    assert tool(repo, "verify_equivalence.py", "--archive-ref", "MR").returncode == 0
    assert git(repo, "diff", "--name-only", "mr-hub/develop-refactor", "MR") == "dataswarm/patch/dataswarm.patch"


def test_restore_preserves_edits_then_rejects_changed_inputs_and_discards_only_explicitly(public):
    repo = public
    assert dev(repo, "restore").returncode == 0
    write(repo, "jiuwenswarm/base.py", "unsaved\n")
    assert dev(repo, "restore").returncode == 0
    assert (repo / "jiuwenswarm/base.py").read_text() == "unsaved\n"
    # Main Git ignores these directories, so use an explicit replacement patch.
    patch = "diff --git a/jiuwenswarm/base.py b/jiuwenswarm/base.py\n--- a/jiuwenswarm/base.py\n+++ b/jiuwenswarm/base.py\n@@ -1 +1 @@\n-old\n+updated\n"
    write(repo, "dataswarm/patch/dataswarm.patch", patch)
    assert json.loads(dev(repo, "status").stdout)["inputs_changed"]
    assert dev(repo, "restore").returncode != 0
    assert dev(repo, "snapshot").returncode != 0
    write(repo, "docs/guide.md", "keep local product document\n")
    assert dev(repo, "restore", "--discard").returncode == 0
    assert (repo / "jiuwenswarm/base.py").read_text() == "updated\n"
    assert (repo / "docs/guide.md").read_text() == "keep local product document\n"


def test_refuse_legacy_unowned_and_developer_documents(public):
    repo = public
    write(repo, "jiuwenswarm/mine.py", "keep me\n")
    assert dev(repo, "restore").returncode != 0
    assert (repo / "jiuwenswarm/mine.py").read_text() == "keep me\n"
    (repo / "jiuwenswarm/mine.py").unlink()
    (repo / "jiuwenswarm").rmdir()
    assert dev(repo, "restore").returncode == 0
    write(repo, "jiuwenswarm/README.md", "move this to product docs\n")
    assert dev(repo, "snapshot").returncode != 0
    git(repo, "add", "-f", "jiuwenswarm/base.py")
    assert dev(repo, "restore", "--discard").returncode != 0


def test_clean_update_handles_removed_sources_and_preserves_generated_dependencies(public):
    repo = public
    assert dev(repo, "restore").returncode == 0
    write(repo, "jiuwenswarm/node_modules/package/index.js", "keep dependencies\n")
    patch = (
        "diff --git a/jiuwenswarm/drop.py b/jiuwenswarm/drop.py\n"
        "deleted file mode 100644\n--- a/jiuwenswarm/drop.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-drop\n"
    )
    write(repo, "dataswarm/patch/dataswarm.patch", patch)
    assert dev(repo, "restore").returncode == 0
    assert not (repo / "jiuwenswarm/drop.py").exists()
    assert (repo / "jiuwenswarm/node_modules/package/index.js").read_text() == "keep dependencies\n"
    assert not json.loads(dev(repo, "status").stdout)["changes"]


def test_snapshot_refuses_reserved_branch_and_uncommitted_inputs(public):
    repo = public
    assert dev(repo, "restore").returncode == 0
    assert dev(repo, "snapshot", "--branch", "public").returncode != 0
    assert dev(repo, "snapshot", "--branch", "MR").returncode != 0
    write(repo, "dataswarm/patch/dataswarm.patch", "\n")
    assert dev(repo, "restore").returncode == 0
    assert dev(repo, "snapshot").returncode != 0


def test_symlinked_source_cannot_escape_restore(public, tmp_path):
    repo = public
    assert dev(repo, "restore").returncode == 0
    outside = tmp_path / "outside.py"
    outside.write_text("do not overwrite\n")
    link = repo / "jiuwenswarm/base.py"
    link.unlink()
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Creating symlinks requires privileges on this Windows host")
    assert dev(repo, "restore", "--discard").returncode != 0
    assert dev(repo, "snapshot").returncode != 0
    assert outside.read_text() == "do not overwrite\n"
