# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Verb-Noun cmdlet 路由修复的回归测试。

背景：模型在 bash 工具里写 PowerShell 命令（如 Copy-Item ...; python ...），
openjiuwen / command_tools 的 shell_type=auto 判定认不出 → 回落 cmd.exe →
报 "'Copy-Item' is not recognized as an internal or external command"。
"""

from __future__ import annotations

import os

import pytest

from jiuwenswarm.agents.harness.common.tools.command_tools import (
    _has_cmdlet_segment,
    _looks_like_powershell,
    _resolve_execution_plan,
)
from dataswarm.upstream_patches.powershell_routing import (
    install_powershell_routing_patch,
    reset_installed_flag,
)

# 用户会话中实际失败的原始命令（日志 17:00 后的 bash 工具调用）
REAL_FAILED_COMMAND = (
    "Copy-Item 'C:\\Users\\ZhuanZ1\\AppData\\Local\\Temp\\query_result_1788253188.csv' "
    "'C:\\Users\\ZhuanZ1\\.jiuwenswarm\\artifact\\analysis\\olist_monthly_full.csv' -Force; "
    'python "C:\\Users\\ZhuanZ1\\.jiuwenswarm\\agent\\workspace\\skills\\data-insight\\scripts\\analyzer.py" '
    '--op trend --csv_path "C:\\Users\\ZhuanZ1\\.jiuwenswarm\\artifact\\analysis\\olist_monthly_full.csv" '
    '--args "{\\"date_col\\":\\"period_start\\",\\"value_col\\":\\"sales_amount\\"}"'
)


@pytest.fixture(autouse=True)
def _install_routing_patch():
    reset_installed_flag()
    install_powershell_routing_patch()
    yield
    reset_installed_flag()


@pytest.fixture(autouse=True)
def _no_shell_preference(monkeypatch):
    # 防宿主 shell 泄入（restart-dev.sh 已 export 统一 bash 偏好）：
    # 偏好生效时 auto 直接走 bash，本文件的现状路由断言会失效
    monkeypatch.delenv("JIUWENSWARM_SHELL_PREFERENCE", raising=False)


class TestHasCmdletSegment:
    @pytest.mark.parametrize(
        "command",
        [
            "Copy-Item 'a.csv' 'b.csv' -Force",
            "Get-Item 'a.csv'",
            "Move-Item a b",
            "New-Item -ItemType File -Path x",
            "Get-Content log.txt",
            "Export-Csv -Path out.csv",
            REAL_FAILED_COMMAND,
            "Get-Date; python x.py",
        ],
    )
    def test_detects_cmdlet_segments(self, command: str) -> None:
        assert _has_cmdlet_segment(command) is True

    @pytest.mark.parametrize(
        "command",
        [
            "echo hello",
            "python script.py",
            "git status",
            "npm install",
            "dir /s pattern",
            "copy a.txt b.txt",
            "",
        ],
    )
    def test_ignores_non_cmdlet_commands(self, command: str) -> None:
        assert _has_cmdlet_segment(command) is False


class TestLooksLikePowershellLocal:
    def test_real_failed_command_detected(self) -> None:
        assert _looks_like_powershell(REAL_FAILED_COMMAND) is True

    def test_existing_token_detection_kept(self) -> None:
        assert (
            _looks_like_powershell("Get-ChildItem *.csv | Select-Object Name") is True
        )

    def test_cmd_syntax_not_detected(self) -> None:
        assert _looks_like_powershell("echo %TEMP%") is False


class TestOpenjiuwenPatched:
    def test_openjiuwen_detection_extended(self) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

        assert shell_operation._looks_like_powershell(REAL_FAILED_COMMAND) is True
        # 原 token 白名单逻辑保持
        assert (
            shell_operation._looks_like_powershell("Get-Item x | Select-Object Name")
            is True
        )
        assert shell_operation._looks_like_powershell("echo hello") is False

    def test_patch_is_idempotent(self) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

        first = shell_operation._looks_like_powershell
        install_powershell_routing_patch()
        assert shell_operation._looks_like_powershell is first


@pytest.mark.skipif(os.name != "nt", reason="Windows shell routing only")
class TestResolveExecutionPlanOpenjiuwen:
    """patch 后 openjiuwen 侧（bash 工具真实路径）的端到端路由。"""

    def test_copy_item_routes_to_powershell(self) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation
        from openjiuwen.core.sys_operation.shell import ShellType

        args, use_shell, resolved = (
            shell_operation.ShellOperation._resolve_execution_plan(
                REAL_FAILED_COMMAND, ShellType.AUTO
            )
        )
        assert resolved == "powershell"
        assert use_shell is False
        assert REAL_FAILED_COMMAND in args[-1]

    def test_cmd_syntax_still_routes_to_cmd(self) -> None:
        import openjiuwen.core.sys_operation.local.shell_operation as shell_operation
        from openjiuwen.core.sys_operation.shell import ShellType

        _, use_shell, resolved = shell_operation.ShellOperation._resolve_execution_plan(
            "echo %TEMP%", ShellType.AUTO
        )
        assert resolved == "cmd"
        assert use_shell is True


@pytest.mark.skipif(os.name != "nt", reason="Windows shell routing only")
class TestResolveExecutionPlanLocal:
    """本仓库 command_tools（mcp_exec_command）的同源修复。"""

    def test_copy_item_routes_to_powershell(self) -> None:
        args, use_shell, resolved = _resolve_execution_plan(REAL_FAILED_COMMAND, "auto")
        assert resolved == "powershell"
        assert use_shell is False
        assert REAL_FAILED_COMMAND in args[-1]

    def test_echo_still_routes_to_cmd(self) -> None:
        _, use_shell, resolved = _resolve_execution_plan("echo hello", "auto")
        assert resolved == "cmd"
        assert use_shell is True
