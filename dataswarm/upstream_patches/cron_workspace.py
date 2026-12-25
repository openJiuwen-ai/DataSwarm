# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""没有记录工作空间的定时任务在默认工作空间执行。

宿主只保存「任务 → 工作空间」的绑定，默认工作空间由数据知识引擎的配置决定，在这里接上。
"""

from __future__ import annotations


def install_cron_default_workspace() -> None:
    """把引擎的默认工作空间提供给宿主的定时任务绑定。"""
    from dataswarm.knowledge.engine.common.workspace_context import default_workspace_id
    from jiuwenswarm.runtime.cron.workspace_binding import set_default_workspace

    set_default_workspace(default_workspace_id)


__all__ = ["install_cron_default_workspace"]
