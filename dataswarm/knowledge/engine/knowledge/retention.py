# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""已退役知识的保留期清理。

退役条目是审计记录，不会自动消失；没有上限时列表与存储会单调增长。
本模块按 ``KNOWLEDGE_RETIRED_RETENTION_DAYS``（默认 90 天，<=0 关闭自动清理）
在每个工作空间首次访问知识列表时触发一次后台清理；``dw_knowledge_events``
事件行不受影响，仍可按 asset_id 追溯谁在何时退役了什么。
"""
from __future__ import annotations

import os
import threading
import time

from dataswarm.knowledge.engine.common import workspace_context

from . import store

_INTERVAL_S = 24 * 3600
_LAST: dict[str, float] = {}
_LOCK = threading.Lock()


def retention_days() -> int:
    """保留天数；非法值回退 90，<=0 表示不自动清理。"""
    try:
        return int(os.environ.get("KNOWLEDGE_RETIRED_RETENTION_DAYS", "90"))
    except (TypeError, ValueError):
        return 90


def maybe_sweep() -> None:
    """每个工作空间每 24h 最多触发一次清理（后台线程，不阻塞列表请求）。"""
    days = retention_days()
    if days <= 0:
        return
    workspace = store._workspace()
    now = time.time()
    with _LOCK:
        if now - _LAST.get(workspace, 0.0) < _INTERVAL_S:
            return
        _LAST[workspace] = now
    threading.Thread(target=_sweep, args=(workspace, days),
                     name="knowledge-retention", daemon=True).start()


def _sweep(workspace: str, days: int) -> None:
    token = workspace_context.set_current(workspace or None)
    try:
        store.purge_retired(older_than_days=days)
    except Exception:  # noqa: BLE001 — 维护任务失败不应影响服务
        pass
    finally:
        workspace_context.reset(token)
