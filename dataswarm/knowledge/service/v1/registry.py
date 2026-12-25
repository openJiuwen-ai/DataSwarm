# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""汇总登记全部 ``/v1`` 接口。

业务模块很重，所以不在包导入时登记，而是由 :func:`load` 在服务绑定端口之后统一导入。
新增一个业务域时，在 :data:`DOMAINS` 里登记它的模块名。
"""

from __future__ import annotations

from importlib import import_module

from .router import ROUTER, Router

#: 全部业务域的模块名（相对本包）。实例级的在前，工作空间内的业务域按接入 → 语义 → 分析 → 治理的顺序
DOMAINS = (
    "workspaces",
    "settings",
    "data_sources",
    "semantic",
    "knowledge",
    "metrics",
    "glossary",
    "dashboards",
    "analysis",
    "inspection",
)


def load() -> Router:
    """Import every domain module and return the router that holds all registered operations."""
    for name in DOMAINS:
        import_module(f"{__package__}.domains.{name}")
    return ROUTER


__all__ = ["DOMAINS", "ROUTER", "load"]
