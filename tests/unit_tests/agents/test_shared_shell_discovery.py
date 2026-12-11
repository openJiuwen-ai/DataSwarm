# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise real file discovery, prompt agreement and native execution plans."""
import os
import subprocess
from pathlib import Path

import pytest

from jiuwenswarm.agents.harness.common.tools import command_tools, shell_discovery
from jiuwenswarm.agents.harness.common.prompt import shell_environment
from dataswarm.upstream_patches.preferred_shell_routing import install_preferred_shell_routing_patch


@pytest.fixture
def clean_search(monkeypatch):
    for key in ("GIT_BASH", "GIT_BASH_PATH", "ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")


@pytest.mark.skipif(os.name != "nt", reason="Windows shell discovery")
@pytest.mark.parametrize("git_bin,bash_bin", [("cmd", "bin"), ("mingw64/bin", "usr/bin"), ("bin", "bin")])
def test_nonstandard_git_layout_agrees_with_prompt_and_upstream(tmp_path, monkeypatch, clean_search, git_bin, bash_bin):
    root = tmp_path / "Custom Git Install"
    git = root / git_bin / "git.exe"
    bash = root / bash_bin / "bash.exe"
    git.parent.mkdir(parents=True)
    bash.parent.mkdir(parents=True, exist_ok=True)
    git.touch()
    bash.touch()
    monkeypatch.setattr(shell_discovery.shutil, "which", lambda name: str(git) if name == "git" else None)
    install_preferred_shell_routing_patch()
    import openjiuwen.core.sys_operation.local.shell_operation as upstream
    from openjiuwen.core.sys_operation.shell import ShellType
    assert command_tools._available_bash(allow_wsl=False) == str(bash)
    assert shell_environment._available_git_bash() == str(bash)
    assert "shell_type: bash" in shell_environment.build_shell_environment_prompt("en", "win32")
    assert upstream.ShellOperation._resolve_execution_plan("echo ok", ShellType.AUTO)[0][0] == str(bash)


def test_explicit_quoted_environment_path(tmp_path, monkeypatch, clean_search):
    bash = tmp_path / "Portable Bash" / "bash.exe"
    bash.parent.mkdir()
    bash.touch()
    monkeypatch.setenv("PORTABLE_BASH_ROOT", str(bash.parent))
    monkeypatch.setenv("GIT_BASH", '"$PORTABLE_BASH_ROOT/bash.exe"')
    assert shell_discovery.available_git_bash() == str(bash)


def test_real_bash_precedes_git_launcher(tmp_path, monkeypatch, clean_search):
    root = tmp_path / "Git"
    for relative in ("cmd/git.exe", "bin/bash.exe", "usr/bin/bash.exe"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    monkeypatch.setattr(shell_discovery.shutil, "which", lambda name: str(root / "cmd/git.exe") if name == "git" else None)
    assert shell_discovery.available_git_bash() == str(root / "usr/bin/bash.exe")


def test_patch_reports_incompatible_upstream_shape(monkeypatch):
    import openjiuwen.core.sys_operation.local.shell_operation as upstream
    monkeypatch.setattr(upstream.ShellOperation, "_resolve_execution_plan", lambda *_: None)
    with pytest.raises(RuntimeError, match="compatibility"):
        install_preferred_shell_routing_patch()


@pytest.mark.skipif(os.name != "nt", reason="Windows shell discovery")
def test_wsl_only_path_is_rejected_and_cygwin_path_is_accepted(monkeypatch, clean_search):
    for path, allowed in [(r"C:\Windows\Sysnative\bash.exe", False),
                          (r"C:\Windows\System32\bash.exe", False),
                          (r"C:\cygwin\bin\bash.exe", True)]:
        monkeypatch.setattr(shell_discovery.shutil, "which", lambda name: path if name == "bash" else None)
        assert bool(command_tools._available_bash(allow_wsl=False)) is allowed
        prompt = shell_environment.build_shell_environment_prompt("en", "win32")
        assert ("uses bash uniformly" in prompt) is allowed
        if allowed:
            assert "always goes through Git Bash" not in prompt


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell execution")
def test_wrapped_powershell_executes_without_bash_variable_expansion(monkeypatch):
    install_preferred_shell_routing_patch()
    import openjiuwen.core.sys_operation.local.shell_operation as upstream
    from openjiuwen.core.sys_operation.shell import ShellType
    monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")
    monkeypatch.setenv("DATASWARM_ROUTING_PROBE", "routing-ok")
    command = 'powershell -Command "Write-Output $env:DATASWARM_ROUTING_PROBE"'
    for plan in (command_tools._resolve_execution_plan(command, "auto"),
                 upstream.ShellOperation._resolve_execution_plan(command, ShellType.AUTO)):
        args, use_shell, resolved = plan
        assert resolved == "powershell" and not use_shell
        result = subprocess.run(args, capture_output=True, text=True, timeout=20)
        assert result.returncode == 0 and result.stdout.strip() == "routing-ok", result.stderr


def test_dev_default_matches_boot_for_unset_and_empty():
    bash = shell_discovery.available_bash()
    if not bash:
        pytest.skip("native bash unavailable")
    script = (Path(__file__).resolve().parents[3] / "scripts/dev/restart-dev.sh").read_text(encoding="utf-8")
    line = next(line for line in script.splitlines() if line.startswith("export JIUWENSWARM_SHELL_PREFERENCE="))
    for value in (None, "", "auto", "bash"):
        env = os.environ.copy()
        env.pop("JIUWENSWARM_SHELL_PREFERENCE", None)
        if value is not None:
            env["JIUWENSWARM_SHELL_PREFERENCE"] = value
        result = subprocess.run([bash, "-c", line + '\nprintf "%s" "$JIUWENSWARM_SHELL_PREFERENCE"'],
                                env=env, capture_output=True, text=True, timeout=20)
        assert result.returncode == 0
        assert result.stdout == ("bash" if value is None else value)
