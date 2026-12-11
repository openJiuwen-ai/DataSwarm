# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Route ``shell_type=auto`` to Git Bash when ``JIUWENSWARM_SHELL_PREFERENCE=bash``.

openjiuwen ``ShellOperation``（agent ``bash`` 工具背后的执行层）在 Windows 上按
命令形状猜测 ``shell_type=auto`` 的去向：``$var`` 引用会被判成 PowerShell、
python 命令既不像 PowerShell 也不像 POSIX 则回落 cmd.exe——同一分析流程里
bash/PowerShell/cmd 来回漂移，heredoc 与引号语义随之不稳定。

本补丁在偏好 bash 且 Git Bash 可用（不含 WSL stub）时让 auto 直接走 bash
执行计划，跳过形状判定。显式 ``powershell``/``cmd``/``bash`` 不受影响；
``JIUWENSWARM_SHELL_PREFERENCE`` 未设或非 ``bash`` 时零行为变化。直接改
site-packages 会被 ``uv sync`` 还原，沿用本仓库 patch openjiuwen 的既有
模式（参见 ``powershell_routing``）。
"""

from __future__ import annotations

import os

from jiuwenswarm.agents.harness.common.tools.command_tools import prefer_bash
from jiuwenswarm.agents.harness.common.tools import command_tools

_installed = False


def install_preferred_shell_routing_patch() -> None:
    """Idempotently pin ``shell_type=auto`` to Git Bash when bash is preferred."""
    global _installed

    import openjiuwen.core.sys_operation.local.shell_operation as shell_operation
    from openjiuwen.core.sys_operation.shell import ShellType

    resolve_plan = shell_operation.ShellOperation.__dict__.get("_resolve_execution_plan")
    if not isinstance(resolve_plan, staticmethod):
        raise RuntimeError("openjiuwen ShellOperation._resolve_execution_plan compatibility check failed")
    # staticmethod 对象不代理自定义属性（3.12 实测），标记检查须落在 __func__ 上
    if not getattr(resolve_plan.__func__, "jiuwenswarm_preferred_shell_patched", False):
        shell_operation._available_bash = command_tools._available_bash
        original = resolve_plan.__func__

        def resolve_execution_plan(command: str, shell_type) -> tuple[list[str] | str, bool, str]:
            if (
                os.name == "nt"
                and shell_type == ShellType.AUTO
                and prefer_bash()
            ):
                wrapped = command_tools._unwrap_powershell_command(command)
                if wrapped is not None:
                    return command_tools._resolve_execution_plan(wrapped, "powershell")
                bash_exe = shell_operation._available_bash(allow_wsl=False)
                if bash_exe:
                    return [
                        bash_exe,
                        "-lc",
                        shell_operation._normalize_windows_paths_for_bash(command),
                    ], False, "bash"
            return original(command, shell_type)

        resolve_execution_plan.jiuwenswarm_preferred_shell_patched = True  # type: ignore[attr-defined]

        staticmethod_resolve = staticmethod(resolve_execution_plan)
        shell_operation.ShellOperation._resolve_execution_plan = staticmethod_resolve
    _installed = True


def reset_installed_flag() -> None:
    """Reset the installed flag so hooks can be re-applied (for testing)."""
    global _installed
    _installed = False


__all__ = ["install_preferred_shell_routing_patch", "reset_installed_flag"]
