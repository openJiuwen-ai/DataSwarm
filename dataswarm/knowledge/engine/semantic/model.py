# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical physical metadata models used by the P0 semantic pipeline."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ColumnMeta:
    source_id: str
    source_type: str
    database: str
    table: str
    name: str
    data_type: str = ""
    column_type: str = ""
    ordinal: int = 0
    nullable: bool = True
    column_key: str = ""
    is_indexed: bool = False
    default_value: Any = None
    extra: str = ""
    comment: str = ""
    null_ratio: float | None = None
    distinct_count: int | None = None
    top_k: list[dict[str, Any]] = field(default_factory=list)
    numeric_profile: dict[str, Any] = field(default_factory=dict)
    is_sensitive: bool = False
    sensitivity_class: str = ""
    status: str = "active"
    fingerprint: str = ""

    @property
    def node_id(self) -> str:
        return f"col:{self.source_type}:{self.source_id}:{self.database}.{self.table}.{self.name}"

    @property
    def table_id(self) -> str:
        return f"tbl:{self.source_type}:{self.source_id}:{self.database}.{self.table}"

    @property
    def fqn(self) -> str:
        return f"{self.database}.{self.table}.{self.name}"


@dataclass
class TableMeta:
    source_id: str
    source_type: str
    database: str
    name: str
    table_type: str = "BASE TABLE"
    engine: str = ""
    comment: str = ""
    row_count: int | None = None
    row_count_estimated: bool = True
    data_length: int | None = None
    index_length: int | None = None
    create_time: str | None = None
    update_time: str | None = None
    view_definition: str = ""
    table_role: str = "unknown"
    role_confidence: float = 0.0
    role_evidence: list[str] = field(default_factory=list)
    partition_key: str = ""
    partition_type: str = ""
    partition_count: int = 0
    status: str = "active"
    fingerprint: str = ""
    columns: list[ColumnMeta] = field(default_factory=list)

    @property
    def node_id(self) -> str:
        prefix = "view" if self.table_type.upper() == "VIEW" else "tbl"
        return f"{prefix}:{self.source_type}:{self.source_id}:{self.database}.{self.name}"

    @property
    def database_id(self) -> str:
        return f"db:{self.source_type}:{self.source_id}:{self.database}"

    @property
    def fqn(self) -> str:
        return f"{self.database}.{self.name}"


@dataclass
class DatabaseMeta:
    source_id: str
    source_type: str
    name: str
    charset: str = ""
    collation: str = ""

    @property
    def node_id(self) -> str:
        return f"db:{self.source_type}:{self.source_id}:{self.name}"


@dataclass
class DataSourceMeta:
    source_id: str
    source_type: str
    conn_ref: str
    version: str = "1"

    @property
    def node_id(self) -> str:
        return f"ds:{self.source_type}:{self.source_id}"


@dataclass
class JoinPathMeta:
    source_id: str
    source_type: str
    left_column_id: str
    right_column_id: str
    left_table_id: str
    right_table_id: str
    cardinality: str = "unknown"
    confidence: float = 0.0
    source: list[str] = field(default_factory=list)
    overlap_ratio: float | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    status: str = "candidate"

    @property
    def node_id(self) -> str:
        import hashlib

        raw = f"{self.left_column_id}|{self.right_column_id}"
        digest = hashlib.md5(raw.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
        return f"jp:{digest}"

    @property
    def level(self) -> str:
        """证据等级：declared（外键/视图/人工确认）> lineage（ETL 血缘）> inferred（命名推断）。

        优先读 ``evidence["level"]``（采集侧已标注）；缺失时从 source 列表
        兜底推导（存量快照兼容）。
        """
        level = str(self.evidence.get("level") or "").strip()
        if level:
            return level
        sources = {str(item) for item in self.source}
        if sources & {"foreign_key", "view_definition", "manual_confirm"}:
            return "declared"
        if "table_lineage" in sources:
            return "lineage"
        if "naming_convention" in sources:
            return "inferred"
        return "unknown"


@dataclass
class ViewLineage:
    source_id: str
    source_type: str
    view_id: str
    source_table_id: str
    source_column_id: str | None = None
    target_column_id: str | None = None
    transformation: str = ""
    completeness: str = "complete"


@dataclass
class MetadataSnapshot:
    snapshot_id: str
    run_id: str
    source: DataSourceMeta
    databases: list[DatabaseMeta] = field(default_factory=list)
    tables: list[TableMeta] = field(default_factory=list)
    joins: list[JoinPathMeta] = field(default_factory=list)
    lineages: list[ViewLineage] = field(default_factory=list)
    collector_version: str = "physical-collector-v1"
    rule_version: str = "semantic-rules-v1"
    scope: dict[str, Any] = field(default_factory=dict)
    status: str = "collected"
    errors: list[dict[str, Any]] = field(default_factory=list)

    def object_map(self) -> dict[str, dict[str, Any]]:
        objects: dict[str, dict[str, Any]] = {self.source.node_id: asdict(self.source)}
        for database in self.databases:
            objects[database.node_id] = asdict(database)
        for table in self.tables:
            table_data = asdict(table)
            table_data.pop("columns", None)
            objects[table.node_id] = table_data
            for column in table.columns:
                objects[column.node_id] = asdict(column)
        for join in self.joins:
            objects[join.node_id] = asdict(join)
        return objects

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MetadataSnapshot":
        source = DataSourceMeta(**data["source"])
        databases = [DatabaseMeta(**item) for item in data.get("databases", [])]
        tables: list[TableMeta] = []
        for item in data.get("tables", []):
            table = dict(item)
            columns = [ColumnMeta(**column) for column in table.pop("columns", [])]
            table["columns"] = columns
            tables.append(TableMeta(**table))
        joins = [JoinPathMeta(**item) for item in data.get("joins", [])]
        lineages = [ViewLineage(**item) for item in data.get("lineages", [])]
        return cls(
            snapshot_id=data["snapshot_id"],
            run_id=data["run_id"],
            source=source,
            databases=databases,
            tables=tables,
            joins=joins,
            lineages=lineages,
            collector_version=data.get("collector_version", "physical-collector-v1"),
            rule_version=data.get("rule_version", "semantic-rules-v1"),
            scope=data.get("scope", {}),
            status=data.get("status", "collected"),
            errors=data.get("errors", []),
        )
