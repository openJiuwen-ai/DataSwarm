# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一数据源连接器入口。"""

from .manager import ConnectorManager, get_connector_manager

__all__ = ["ConnectorManager", "get_connector_manager"]
