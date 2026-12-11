# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dashboard/bootstrap.py —— BI看板启动初始化。"""
from __future__ import annotations

from . import db as dash_db


def start() -> None:
    """幂等建表。服务启动时调用一次。"""
    dash_db.init_db()
