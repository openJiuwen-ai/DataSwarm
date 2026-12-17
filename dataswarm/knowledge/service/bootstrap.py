# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""启动接线。

由服务启动时调用一次：

    from dataswarm.knowledge.service.bootstrap import start
    start()

做这几件事（多工作空间见 docs/archive/delivered/multi-workspace-datasource-plan.md 决策五）：

    0. 读取引擎自己的配置文件（<数据目录>/config/knowledge.yaml）。文件还不存在时，
       在这一步从基座的 config.yaml 导入一次模型配置。
    1. 启动校验：list_workspaces() 触发配置解析 + 元数据库引用唯一性校验
       （重复即抛 DuplicateMetadataRef 拒绝启动）
    2. 逐工作空间 init_db()：清理已退役的表 + deploy/schema 幂等 ensure

之后启动后台定时循环（jobs），由它驱动每日画像采集、索引清理和术语库对账。

技能由 service.__main__ 的 Python 入口在服务就绪前调用 dataswarm.skill_runtime 自动部署；
本模块只负责引擎业务启动，不依赖基座 workspace 初始化或 shell 同步脚本。
"""

from __future__ import annotations

import logging
import threading

from dataswarm.knowledge.engine.common import workspace_context

from ..engine.common import meta_db as orch_db
from ..engine import jobs

logger = logging.getLogger(__name__)

_started = False


def _load_engine_config() -> None:
    """读取引擎自己的配置；配置文件还不存在时，在这里从基座的配置文件导入一次模型配置。"""
    from ..engine.common.config import load_config

    try:
        load_config()
    except Exception as exc:  # noqa: BLE001 —— 配置不可用不阻断启动，缺配置的功能各自降级
        logger.error("[bootstrap] 引擎的配置文件不可用（模型相关功能会缺少配置）: %s", exc)


def _migrate_file_source_refs() -> None:
    """存量 csv、excel 数据源的引用是裸路径，换成 duckdb:// 的写法。重复执行没有副作用。"""
    from ..engine.datasource import service as datasource_service

    try:
        migration = datasource_service.migrate_file_source_refs()
    except Exception as exc:  # noqa: BLE001 —— 迁移失败不阻断启动
        logger.error("[bootstrap] 数据源引用迁移失败: %s", exc)
        return
    if migration.get("migrated_sources") or migration.get("errors"):
        logger.info("[bootstrap] 数据源引用已迁移：数据源 %s 个，工作空间 %s 个，失败 %s 个",
                    migration.get("migrated_sources"), migration.get("migrated_workspaces"),
                    migration.get("errors"))


def start() -> None:
    """读取配置、启动校验、逐工作空间建表，并启动后台定时循环。重复调用不会叠加。"""
    global _started
    if _started:
        return
    _started = True

    def _init_and_start() -> None:
        _load_engine_config()
        from ..engine.semantic import graph_config

        try:
            graph_config.migrate()
        except OSError:
            logger.error("[bootstrap] 无法保存旧图谱配置，将在下次启动重试")
        # 1) 启动校验：解析 workspaces 配置，元数据库引用重复时直接失败。
        try:
            workspaces = workspace_context.list_workspaces()
        except Exception as exc:  # noqa: BLE001
            logger.error("[bootstrap] workspace config invalid (jobs not started): %s", exc)
            return
        # 2) 逐工作空间初始化。每轮显式 set_current，使 init_db 落到该工作空间的元库。
        total_ensured = 0
        for ws in workspaces:
            try:
                token = workspace_context.set_current(ws.workspace_id)
                try:
                    result = orch_db.init_db()
                finally:
                    workspace_context.reset(token)
            except Exception as exc:  # noqa: BLE001
                # 单个库不可用不整体阻断，只记日志，其余工作空间继续。
                logger.error("[bootstrap] init_db failed for workspace %r (skipped): %s", ws.workspace_id, exc)
                continue
            ensured = len(result.get("ensured_tables", []))
            total_ensured += ensured
            logger.info(
                "[bootstrap] workspace %r schema ensured: dialect=%s ensured=%d",
                ws.workspace_id,
                result.get("dialect"),
                ensured,
            )
        if total_ensured == 0 and workspaces:
            logger.error("[bootstrap] no workspace initialized (jobs not started)")
            return
        _migrate_file_source_refs()
        jobs.start()

    # 后台初始化：init_db 可能要连远程元库，不能拖住 HTTP 监听就绪。
    threading.Thread(target=_init_and_start, name="orch-init-db", daemon=True).start()
