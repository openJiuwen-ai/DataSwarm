# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source adapter protocol for physical metadata collection."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

from dataswarm.knowledge.engine.access.dialect_registry import TIME, logical_type

from ..model import ColumnMeta, MetadataSnapshot

# 近唯一判定阈值：样本内 distinct_count 占比 ≥ 该值的列跳过 top_k 采集——
# 受控值字典只对码值列（状态/类别/枚举）有意义，近唯一列（主键/单号/哈希）
# 的 top 值全是 count≈1 的随机样本，采集纯耗查询且污染下游（LLM 上下文/向量召回）。
NEAR_UNIQUE_RATIO = 0.9
# 近唯一判定的最小可信样本量：行数不足时任何列都可能碰巧高占比（2 行样本里
# 状态列恰好两行不同），比例信号失真，此时不跳过——小表取值本就零成本。
NEAR_UNIQUE_MIN_ROWS = 10


# Share the conservative identifier naming rule with value-dictionary collection.
_SEPARATED_ID_SUFFIX = re.compile(r"(?:^|[\s_\-])id$", re.IGNORECASE)
_CAMEL_ID_SUFFIX = re.compile(r"[a-z]I[Dd]$")


def is_identifier_column(name: str) -> bool:
    """Recognize separated/camelCase ID suffixes without matching paid or valid."""
    return bool(_SEPARATED_ID_SUFFIX.search(name.strip()) or _CAMEL_ID_SUFFIX.search(name.strip()))


def profile_exclusion_reason(column: ColumnMeta, source_type: str | None = None) -> str:
    """Exclude temporal and identifier roles before automatic sampling/statistics."""
    if column.is_sensitive:
        return "sensitive"
    if logical_type(source_type or column.source_type, column.data_type) == TIME:
        return "temporal"
    physical = column.data_type.strip().upper()
    if (
        column.column_key.upper() in {"PRI", "PRIMARY KEY", "FK", "FOREIGN KEY"}
        or physical in {"UUID", "UNIQUEIDENTIFIER"}
        or is_identifier_column(column.name)
    ):
        return "identifier"
    return ""


@dataclass(frozen=True)
class CollectionOptions:
    schemas: tuple[str, ...]
    include_profile: bool = True
    profile_max_columns_per_table: int = 20
    profile_top_k: int = 10
    profile_sample_rows: int = 10000
    exclude_patterns: tuple[str, ...] = ("*_bak_*", "tmp_*", "*_202[0-9]")


class MetadataSourceAdapter(ABC):
    """Collect one consistent metadata snapshot from a registered source."""

    @abstractmethod
    def collect(
        self,
        source: dict,
        run_id: str,
        snapshot_id: str,
        options: CollectionOptions,
    ) -> MetadataSnapshot:
        """Collect and normalize one source snapshot."""
