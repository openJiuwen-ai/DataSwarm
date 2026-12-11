# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""后台定时循环：周期性驱动数据域里需要定时执行的轻量任务。

逐个工作空间执行三件事，每个工作空间单独设置上下文、单独捕获异常：

    1. 每日画像采集的到期检查（semantic.scheduler.tick）
    2. 删除或换绑数据源之后的索引清理，失败会在下一轮重试
       （semantic.side_effects.schedule）
    3. 术语库启动对账（glossary.sync.reconcile_tick）

这三件事原来由 ETL 调度器顺带驱动；ETL 调度器随数据开发删除后由本循环接管。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from dataswarm.knowledge.engine.semantic import scheduler as semantic_scheduler
from dataswarm.knowledge.engine.semantic import side_effects as semantic_side_effects
from dataswarm.knowledge.engine.glossary import sync as glossary_sync
from dataswarm.knowledge.engine.common import workspace_context

logger = logging.getLogger(__name__)

_POLL_INTERVAL_S = 10
_TZ = "Asia/Shanghai"
_started = False
_thread: threading.Thread | None = None


def start() -> None:
    """启动后台循环（守护线程）。重复调用不会叠加。"""
    global _started, _thread
    if _started:
        return
    _thread = threading.Thread(target=_loop, daemon=True, name="dataagent-jobs")
    _thread.start()
    _started = True
    logger.info("[dataagent-jobs] started (poll every %ss)", _POLL_INTERVAL_S)


def tick(now: datetime | None = None) -> None:
    """执行一轮：逐个工作空间驱动三个定时任务。"""
    if now is None:
        now = datetime.now(tz=ZoneInfo(_TZ))
    for ws in workspace_context.list_workspaces():
        token = workspace_context.set_current(ws.workspace_id)
        try:
            semantic_scheduler.tick(now)
            semantic_side_effects.schedule(ws.workspace_id)
            glossary_sync.reconcile_tick()
        except Exception as exc:  # noqa: BLE001 —— 一个工作空间失败不影响其余工作空间
            logger.warning("[dataagent-jobs] tick failed for workspace %s: %s", ws.workspace_id, exc)
        finally:
            workspace_context.reset(token)


def _loop() -> None:
    while True:
        try:
            tick()
        except Exception as exc:  # noqa: BLE001 —— 循环不能因为一轮失败而退出
            logger.warning("[dataagent-jobs] tick error: %s", exc)
        time.sleep(_POLL_INTERVAL_S)
