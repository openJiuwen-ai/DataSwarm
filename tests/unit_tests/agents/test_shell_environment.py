# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""shell_environment 提示词的统一 bash 分支测试。

JIUWENSWARM_SHELL_PREFERENCE=bash 且 bash 可用时，Windows 提示词输出
「统一使用 bash」规则（替代默认的按命令形状二选一）；bash 不可用或未设
偏好时保持现状条件式文案。
"""

from __future__ import annotations

import pytest

from jiuwenswarm.agents.harness.common.prompt import shell_environment
from jiuwenswarm.agents.harness.common.prompt.shell_environment import (
    build_shell_environment_prompt,
)

GIT_BASH_PATH = r"C:\Program Files\Git\bin\bash.exe"
WSL_STUB_PATH = r"C:\Windows\System32\bash.exe"


@pytest.fixture(autouse=True)
def _no_shell_preference(monkeypatch):
    monkeypatch.delenv("JIUWENSWARM_SHELL_PREFERENCE", raising=False)


def _mock_shells(monkeypatch, *, git_bash, path_bash, powershell="C:\\Windows\\...\\powershell.exe") -> None:
    monkeypatch.setattr(shell_environment, "_available_git_bash", lambda: git_bash)
    monkeypatch.setattr(shell_environment, "_available_powershell", lambda: powershell)

    def fake_which(command: str):
        if command == "bash":
            return path_bash
        return None

    monkeypatch.setattr(shell_environment.shutil, "which", fake_which)


class TestUnifiedBashPrompt:
    def test_git_bash_available_outputs_unified_rules(self, monkeypatch) -> None:
        _mock_shells(monkeypatch, git_bash=GIT_BASH_PATH, path_bash=None)
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")

        prompt = build_shell_environment_prompt("cn", "win32")

        assert "统一使用 bash" in prompt
        assert "shell_type: bash" in prompt
        assert "heredoc" in prompt
        # 不再输出条件式的二选一规则
        assert "不要使用 POSIX 命令" not in prompt
        assert "优先使用 PowerShell" not in prompt

    def test_path_bash_non_wsl_also_enables_unified(self, monkeypatch) -> None:
        _mock_shells(monkeypatch, git_bash=None, path_bash=r"C:\cygwin\bin\bash.exe")
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")

        prompt = build_shell_environment_prompt("cn", "win32")

        assert "统一使用 bash" in prompt

    def test_english_unified_rules(self, monkeypatch) -> None:
        _mock_shells(monkeypatch, git_bash=GIT_BASH_PATH, path_bash=None)
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")

        prompt = build_shell_environment_prompt("en", "win32")

        assert "uses bash uniformly" in prompt
        assert "shell_type: bash" in prompt
        assert "do not use POSIX commands" not in prompt.lower()

    def test_no_env_keeps_conditional_rules(self, monkeypatch) -> None:
        _mock_shells(monkeypatch, git_bash=GIT_BASH_PATH, path_bash=None)

        prompt = build_shell_environment_prompt("cn", "win32")

        assert "统一使用 bash" not in prompt
        assert "可以使用 bash/Git Bash 执行 POSIX 命令" in prompt

    def test_git_bash_unavailable_falls_back(self, monkeypatch) -> None:
        _mock_shells(monkeypatch, git_bash=None, path_bash=None)
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")

        prompt = build_shell_environment_prompt("cn", "win32")

        assert "统一使用 bash" not in prompt
        assert "优先使用 PowerShell 或 cmd" in prompt

    def test_wsl_stub_bash_falls_back(self, monkeypatch) -> None:
        _mock_shells(monkeypatch, git_bash=None, path_bash=WSL_STUB_PATH)
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")

        prompt = build_shell_environment_prompt("cn", "win32")

        assert "统一使用 bash" not in prompt
        assert "优先使用 PowerShell 或 cmd" in prompt

    def test_invalid_env_value_ignored(self, monkeypatch) -> None:
        _mock_shells(monkeypatch, git_bash=GIT_BASH_PATH, path_bash=None)
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "powershell")

        prompt = build_shell_environment_prompt("cn", "win32")

        assert "统一使用 bash" not in prompt


class TestNonWindowsUnchanged:
    def test_linux_prompt_not_affected_by_preference(self, monkeypatch) -> None:
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")

        prompt = build_shell_environment_prompt("cn", "linux")

        assert "Bash/sh" in prompt
        assert "PowerShell" not in prompt
        assert "统一使用 bash" not in prompt
