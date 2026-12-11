# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""glossary —— 业务术语库（dw_ontology_terms）：CRUD、双投影同步与管理 API。

方案：docs/archive/delivered/dataagent-glossary-p0-design.md（P0）/
docs/dataagent/dataagent-glossary-design.md（整体蓝图）。
"""

from .db import resolve_term_for_binding

__all__ = ["resolve_term_for_binding"]
