# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/versioning/mapping_confirm.py —— 候选映射确认/驳回（自 versioning.py 巨石按用例拆分，纯搬运）。

发布语义见包门面 docstring（versioning/__init__.py）。
"""
from __future__ import annotations

from dataclasses import replace


from .. import store
from ..errors import MetricNotFound
from ..model import (
    MAP_CONFIRMED,
    ConceptMapping,
)


# ==========================================================================
# 确认
# ==========================================================================
def confirm_mapping(mapping_id: str, *, confirmed_by: str) -> ConceptMapping:
    """确认一条候选业务映射。只有 confirmed 的映射才进正式投影。"""
    mapping = store.get_concept_map(mapping_id)
    if mapping is None:
        raise MetricNotFound(f"业务映射 {mapping_id} 不存在")
    store.set_concept_map_status(mapping_id, MAP_CONFIRMED, confirmed_by=confirmed_by)
    return replace(mapping, status=MAP_CONFIRMED, confirmed_by=confirmed_by)


def reject_mapping(mapping_id: str) -> None:
    """拒绝一条候选映射（保留记录，状态标 rejected）。"""
    store.set_concept_map_status(mapping_id, "rejected")


