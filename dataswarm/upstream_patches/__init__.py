# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""对 openjiuwen 等外部依赖的运行时补丁。

每个补丁显式、幂等、随仓库交付；上游修复落地后，按各补丁说明里的标记删除。
"""

from __future__ import annotations


def install_runtime_patches() -> None:
    """AgentServer 导入期安装与请求无关的运行时补丁。

    依次安装：

    - 命令执行层的环境变量注入：Agent 执行 shell 命令时，按当前会话所属的数据工作空间注入
      ``JIUWENSWARM_WORKSPACE_ID`` 等环境变量，并把子进程的编解码统一为 UTF-8。
    - 空正文保护：推理模型偶发把正文写进思考通道（content 为空、reasoning 有答案）时，
      在 ReAct 控制器的两个计划生产者外把 reasoning_content 回落为正文。
    - PowerShell 命令识别：``shell_type=auto`` 时识别 Verb-Noun 形式的 cmdlet
      （``Copy-Item`` 等），避免被误路由到 cmd.exe 执行失败。
    - 统一 bash 路由：``JIUWENSWARM_SHELL_PREFERENCE=bash`` 时 ``shell_type=auto`` 统一走
      Git Bash，避免 Windows 上按命令形状猜测导致 bash、PowerShell、cmd 来回漂移。
    - 定时任务的默认工作空间：没有记录工作空间的任务在引擎配置的默认工作空间执行。
    """
    from dataswarm.upstream_patches.cron_workspace import install_cron_default_workspace
    from dataswarm.upstream_patches.empty_final_guard import install_empty_final_guard
    from dataswarm.upstream_patches.powershell_routing import install_powershell_routing_patch
    from dataswarm.upstream_patches.preferred_shell_routing import install_preferred_shell_routing_patch
    from dataswarm.upstream_patches.shell_env import install_shell_env_patch

    install_shell_env_patch()
    install_empty_final_guard()
    install_powershell_routing_patch()
    install_preferred_shell_routing_patch()
    install_cron_default_workspace()


__all__ = ["install_runtime_patches"]
