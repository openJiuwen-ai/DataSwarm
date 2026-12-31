# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""明确退役的旧接口：不再提供 ``/v1`` 版本。

旧接口清单里的每一条都要有归宿：被某个 ``/v1`` 接口接手（接口登记里的 ``legacy``），或者登记在这里。
登记在这里的接口满足下面两种情况之一：

- 功能本身已经下线，旧接口本来就恒定拒绝；
- 在基线上没有任何调用方（产品前端、命令行、技能、插件、基座前端、引擎内部都没有）。

退役的判断依据是调用方台账，不是猜测。将来有调用方需要时，按 ``/v1`` 的规范重新设计并登记，
不恢复旧地址。
"""

from __future__ import annotations

RETIRED_LEGACY_ROUTES: dict[str, str] = {
    "GET /api/dataagent/workspaces/sources": "无调用方；响应回显原始连接引用",
    "GET /api/dataagent/datasource/databases": "无调用方（库的列表改由 catalog/schemas 提供）",
    "POST /api/dataagent/datasource/bind": "功能已下线：数据源登记时即归属工作空间，旧接口恒定拒绝",
    "POST /api/dataagent/metrics/v2/reprojects": "无调用方",
    "GET /api/dataagent/semantic/changes": "无调用方（变更事件仍写入元库）",
    "GET /api/dataagent/semantic/alerts": "无调用方（告警仍写入元库）",
    "GET /api/dataagent/semantic/graph/search": "无调用方",
    "POST /api/dataagent/glossary/reconcile": "无调用方（后台循环仍在做对账，reindex 保留）",
    "GET /api/dataagent/knowledge/{id}": "旧写法，已由 /knowledge/assets/{id} 取代",
    "POST /api/dataagent/knowledge/schema-candidates/derive": "无调用方（派生仍由绑定数据源和后台任务触发）",
    "POST /api/dataagent/knowledge/resolve": "无调用方（分析在进程内直接调用检索函数）",
    "GET /api/dataagent/analysis/efforts": "无调用方",
    "POST /api/dataagent/workspaces/{workspace_id}/select": "无调用方；工作空间由宿主和插件维护，不再通知会话",
}

__all__ = ["RETIRED_LEGACY_ROUTES"]
