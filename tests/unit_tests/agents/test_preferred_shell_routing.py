# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""统一 bash 路由（JIUWENSWARM_SHELL_PREFERENCE=bash）的回归测试。

背景：Windows 上 shell_type=auto 按命令形状猜路由——bash 命令含 $var 被误判
PowerShell、python 命令既不像 PowerShell 也不像 POSIX 回落 cmd.exe，同一分析
流程 bash/PowerShell/cmd 来回漂移导致行为不一致报错。偏好 bash 且 Git Bash
可用时 auto 统一走 bash，形状判定与 cmd.exe 回落一并消除。
"""

from __future__ import annotations

import os

import pytest

from jiuwenswarm.agents.harness.common.tools.command_tools import (
    _resolve_execution_plan,
    prefer_bash,
)
from dataswarm.upstream_patches.preferred_shell_routing import (
    install_preferred_shell_routing_patch,
    reset_installed_flag,
)

BASH_EXE = r"C:\Program Files\Git\bin\bash.exe"
# 含 $var 的 bash 风格命令（此前会被 _PS_VARIABLE_PATTERN 误判 PowerShell）
BASH_VARIABLE_COMMAND = 'python analyze.py --out "$HOME/out.csv" && ls -la'
# 纯 python 调用（此前既不像 PowerShell 也不像 POSIX，回落 cmd.exe）
PYTHON_PLAIN_COMMAND = "python scripts/run.py --db-ref sqlite://D:/tmp/x.sqlite"


@pytest.fixture(autouse=True)
def _install_routing_patch():
    reset_installed_flag()
    install_preferred_shell_routing_patch()
    yield
    reset_installed_flag()


@pytest.fixture(autouse=True)
def _no_shell_preference(monkeypatch):
    monkeypatch.delenv("JIUWENSWARM_SHELL_PREFERENCE", raising=False)


class TestPreferBashEnv:
    @pytest.mark.parametrize(
        "env_value, expected",
        [
            ("bash", True),
            ("BASH", True),
            (" bash ", True),
            (None, False),
            ("", False),
            ("auto", False),
            ("powershell", False),
        ],
    )
    def test_env_parsing(self, monkeypatch, env_value, expected: bool) -> None:
        if env_value is None:
            monkeypatch.delenv("JIUWENSWARM_SHELL_PREFERENCE", raising=False)
        else:
            monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", env_value)
        assert prefer_bash() is expected


class TestPatchIdempotent:
    def test_patch_is_idempotent(self) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

        first = shell_operation.ShellOperation.__dict__["_resolve_execution_plan"]
        install_preferred_shell_routing_patch()
        again = shell_operation.ShellOperation.__dict__["_resolve_execution_plan"]
        assert first is again


@pytest.mark.skipif(os.name != "nt", reason="Windows shell routing only")
class TestOpenjiuwenUnifiedBashRouting:
    """patch 后 openjiuwen 侧（bash 工具真实路径）的 auto 统一路由。"""

    @pytest.fixture()
    def _git_bash_available(self, monkeypatch):
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

        monkeypatch.setattr(
            shell_operation,
            "_available_bash",
            lambda **kw: BASH_EXE,
        )

    def test_auto_prefers_bash_when_configured(self, monkeypatch, _git_bash_available) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation
        from openjiuwen.core.sys_operation.shell import ShellType

        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")
        for command in (BASH_VARIABLE_COMMAND, PYTHON_PLAIN_COMMAND):
            args, use_shell, resolved = (
                shell_operation.ShellOperation._resolve_execution_plan(command, ShellType.AUTO)
            )
            assert resolved == "bash"
            assert use_shell is False
            assert args[0] == BASH_EXE
            assert args[1] == "-lc"

    def test_auto_keeps_shape_detection_without_env(self, _git_bash_available) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation
        from openjiuwen.core.sys_operation.shell import ShellType

        _, use_shell, resolved = shell_operation.ShellOperation._resolve_execution_plan(
            "echo %TEMP%", ShellType.AUTO
        )
        assert resolved == "cmd"
        assert use_shell is True

    def test_auto_falls_back_without_git_bash(self, monkeypatch) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation
        from openjiuwen.core.sys_operation.shell import ShellType

        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")
        monkeypatch.setattr(shell_operation, "_available_bash", lambda **kw: None)
        _, use_shell, resolved = shell_operation.ShellOperation._resolve_execution_plan(
            "echo %TEMP%", ShellType.AUTO
        )
        assert resolved == "cmd"
        assert use_shell is True

    def test_explicit_shell_types_unaffected(self, monkeypatch, _git_bash_available) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation
        from openjiuwen.core.sys_operation.shell import ShellType

        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")
        args, use_shell, resolved = shell_operation.ShellOperation._resolve_execution_plan(
            "Get-Item x", ShellType.POWERSHELL
        )
        assert resolved == "powershell"
        assert use_shell is False


@pytest.mark.skipif(os.name != "nt", reason="Windows shell routing only")
class TestLocalCommandToolsUnifiedRouting:
    """本仓库 command_tools（mcp_exec_command）的同源统一路由。"""

    @pytest.fixture()
    def _git_bash_available(self, monkeypatch):
        monkeypatch.setattr(
            "jiuwenswarm.agents.harness.common.tools.command_tools._available_bash",
            lambda **kw: BASH_EXE,
        )

    def test_auto_prefers_bash_when_configured(self, monkeypatch, _git_bash_available) -> None:
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")
        for command in (BASH_VARIABLE_COMMAND, PYTHON_PLAIN_COMMAND):
            args, use_shell, resolved = _resolve_execution_plan(command, "auto")
            assert resolved == "bash"
            assert use_shell is False
            assert args[0] == BASH_EXE
            assert args[1] == "-lc"

    def test_auto_keeps_shape_detection_without_env(self, _git_bash_available) -> None:
        _, use_shell, resolved = _resolve_execution_plan("echo %TEMP%", "auto")
        assert resolved == "cmd"
        assert use_shell is True

    def test_auto_falls_back_without_git_bash(self, monkeypatch) -> None:
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", "bash")
        monkeypatch.setattr(
            "jiuwenswarm.agents.harness.common.tools.command_tools._available_bash",
            lambda **kw: None,
        )
        _, use_shell, resolved = _resolve_execution_plan("echo %TEMP%", "auto")
        assert resolved == "cmd"
        assert use_shell is True
