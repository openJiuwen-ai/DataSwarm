# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dataagent/db.py — 数据域公共的数据库入口。

只做两件事：
  - db_connector 的 sys.path 注入（供各业务子包复用：`from . import db; db.db_connector`）

元数据表初始化已统一收敛到 web.schema.ensure.ensure_system_schema，
由服务启动时调用（orchestration.bootstrap 起 daemon 线程异步触发，幂等无副作用）。

所有业务逻辑已迁入各子包：
  datasource/  sql/  databases/  dashboard/  knowledge/  metrics/  semantic/  glossary/  analysis/
"""
from __future__ import annotations

import os
from pathlib import Path

# 复用 orchestration 连接层
from dataswarm.knowledge.engine.common import meta_db as orch_db
from dataswarm.knowledge.engine.common.meta_db import _is_sqlite

# db_connector 已上收至 jiuwenswarm.common（方案 docs/skill-cli-web-api-plan.md §7.1）
from dataswarm.knowledge.engine.access import db_connector  # type: ignore  # noqa: E402
