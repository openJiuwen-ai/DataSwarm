# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎自己定位数据目录，不调用基座的函数。

规则和基座一致，所以引擎和基座继续共用同一个数据根目录，引擎的元库、文档、
索引都还在原来的位置：环境变量 ``JIUWENSWARM_DATA_DIR`` 优先，没有设置时用 ``~/.dataswarm``。
"""

from __future__ import annotations

import os
from pathlib import Path

DATA_DIR_ENV = "JIUWENSWARM_DATA_DIR"
DEFAULT_DATA_DIR_NAME = ".dataswarm"


def default_data_dir() -> Path:
    """没有设置环境变量时使用的数据目录。

    单元测试会把这个函数换成返回临时目录（见 ``tests/conftest.py``），
    避免测试写到开发者真实的数据目录。
    """
    return Path.home() / DEFAULT_DATA_DIR_NAME


def get_user_workspace_dir() -> Path:
    """Return the data root shared with the base platform.

    Priority:
        1. ``JIUWENSWARM_DATA_DIR`` environment variable (multi-instance isolation)
        2. :func:`default_data_dir` (``~/.dataswarm``)
    """
    configured = os.environ.get(DATA_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return default_data_dir()


#: The agent workspace under the data root, as the base platform lays it out (``profile/agent/workspace``).
AGENT_SKILLS_PARTS = ("profile", "agent", "workspace", "skills")


def runtime_skills_dir() -> Path:
    """Return the skills directory of the agent workspace, where startup deploys the product skills."""
    return get_user_workspace_dir().joinpath(*AGENT_SKILLS_PARTS)


def product_skills_dir() -> Path:
    """Return the directory holding the product skills (``dw-report``, ``dw-anomaly-fixer``, ...).

    The engine runs scripts that live in the product skills. Python startup deploys these assets
    into the data directory, which is preferred; a source checkout without a runtime copy falls
    back to the skills packaged in the repository.

    Returns:
        The skills directory.
    """
    runtime = runtime_skills_dir()
    if runtime.is_dir():
        return runtime
    return Path(__file__).resolve().parents[4] / "dataswarm" / "skills"
