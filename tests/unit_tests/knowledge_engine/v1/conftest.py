# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``/v1`` 接口测试的公共夹具。"""

from __future__ import annotations

import pytest

from tests.unit_tests.knowledge_engine.v1.edke_helpers import memory_store


@pytest.fixture(autouse=True)
def _idempotency_in_memory():
    """幂等记录放内存：测试不写数据目录，用例之间互不影响。"""
    with memory_store():
        yield


@pytest.fixture
def clean_workspaces():
    """删掉用例期间新建的工作空间。

    工作空间登记在测试数据目录里，同一个测试进程共享：不清理的话，后面读取「当前工作空间」的用例
    会因为多出几个空间而拿到 WORKSPACE_CONTEXT_REQUIRED。会新建工作空间的测试文件声明使用它。
    """
    from dataswarm.knowledge.engine.common import workspace_store
    from dataswarm.knowledge.engine.workspace import service

    # 默认工作空间是第一次用到时才建的：先建好，免得把它当成用例期间新建的删掉
    service._ensure_default_workspace()
    before = {row["workspace_id"] for row in workspace_store.list_workspaces()}
    yield
    for row in workspace_store.list_workspaces():
        if row["workspace_id"] not in before:
            workspace_store.delete_workspace(row["workspace_id"])
