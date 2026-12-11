# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Delivery follows explicit contributor configuration, never a fixed branch or remote convention."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_fork_tools import git, tool, write  # noqa: E402

pytest_plugins = ["test_fork_tools"]


def shared_defaults(repo):
    write(repo, "scripts/dataswarm/fork/fork_config.yaml", "mr_hub:\narchive:\n  branch: MR\nbaseline:\n")


def test_local_settings_support_arbitrary_remotes_and_target_without_moving_work_branch(sandbox):
    repo, anchor = sandbox
    git(repo, "remote", "rename", "mr-hub", "team-upstream")
    git(repo, "remote", "rename", "mr-fork", "my-fork")
    git(repo, "push", "-q", "team-upstream", "public:release/next")
    git(repo, "checkout", "-qb", "feature/member-work")
    shared_defaults(repo)
    git(repo, "add", "scripts/dataswarm/fork/fork_config.yaml")
    git(repo, "commit", "-qm", "shared defaults contain no member topology")
    head = git(repo, "rev-parse", "HEAD")
    remotes = git(repo, "remote", "-v")
    configured = tool(
        repo,
        "onboard.py",
        "--skip-setup",
        "--hub-remote",
        "team-upstream",
        "--hub-branch",
        "release/next",
        "--fork-remote",
        "my-fork",
        "--archive-branch",
        "generated/base-patch",
    )
    assert configured.returncode == 0, configured.stderr
    result = tool(repo, "archive_delta.py", "--push")
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(repo, "rev-parse", "generated/base-patch^") == git(repo, "rev-parse", "team-upstream/release/next")
    assert (
        git(repo, "diff", "--name-only", "team-upstream/release/next", "generated/base-patch")
        == "dataswarm/patch/dataswarm.patch"
    )
    assert git(repo, "symbolic-ref", "--short", "HEAD") == "feature/member-work"
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "remote", "-v") == remotes
    assert tool(repo, "verify_equivalence.py", "--archive-ref", "generated/base-patch").returncode == 0
    override = tool(
        repo,
        "archive_delta.py",
        "--dry-run",
        "--hub-remote",
        "team-upstream",
        "--hub-branch",
        "develop-refactor",
        "--target-remote",
        "my-fork",
        "--target-branch",
        "generated/another",
    )
    assert override.returncode == 0, override.stderr
    assert not git(repo, "show-ref", "--verify", "refs/heads/generated/another", check=False)


def test_missing_target_is_rejected_without_guessing_tracking_branch_or_touching_refs(sandbox):
    repo, _ = sandbox
    shared_defaults(repo)
    git(repo, "branch", "--set-upstream-to=mr-hub/develop-refactor")
    before = git(repo, "show-ref")
    result = tool(repo, "archive_delta.py", "--dry-run")
    assert result.returncode != 0
    assert "--hub-branch" in result.stderr
    assert git(repo, "show-ref") == before
    assert not git(repo, "config", "--get-regexp", "^dataswarm.delivery", check=False)


def test_onboard_without_delivery_settings_preserves_topology_and_explicit_settings_validate_first(sandbox):
    repo, _ = sandbox
    before = git(repo, "config", "--local", "--list")
    result = tool(repo, "onboard.py", "--skip-setup")
    assert result.returncode == 0, result.stderr
    assert git(repo, "config", "--local", "--list") == before
    result = tool(repo, "onboard.py", "--skip-setup", "--hub-branch", "release/next", "--fork-remote", "nonexistent")
    assert result.returncode != 0
    assert git(repo, "config", "--local", "--list") == before


def test_product_only_source_ref_cannot_generate_patch_that_deletes_entire_base(sandbox):
    repo, _ = sandbox
    git(repo, "checkout", "-q", "public")
    result = tool(repo, "archive_delta.py", "--dry-run")
    assert result.returncode != 0
    assert "snapshot" in result.stderr
