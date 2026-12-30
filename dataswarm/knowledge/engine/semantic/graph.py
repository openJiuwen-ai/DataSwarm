# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build the Semantica-neutral physical graph projection."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .fingerprint import ChangeEvent
from .model import MetadataSnapshot


@dataclass(frozen=True)
class GraphNode:
    id: str
    type: str
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    type: str
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass
class GraphProjection:
    nodes: list[GraphNode] = field(default_factory=list)
    edges: list[GraphEdge] = field(default_factory=list)
    workspace_id: str = ""
    release_id: str = ""

    def node_ids(self) -> set[str]:
        return {node.id for node in self.nodes}


def stamp_scope(projection: GraphProjection) -> GraphProjection:
    """Return a copy whose nodes/edges carry explicit workspace/release scope properties.

    Working Copy graphs use an empty ``release_id``; derived Release graphs carry
    the Release id. Readers filter by these properties instead of trusting names
    or physical storage layout (design 04 §1).
    """
    if not projection.workspace_id and not projection.release_id:
        return projection
    scope = {"workspace_id": projection.workspace_id, "release_id": projection.release_id}
    nodes = [GraphNode(node.id, node.type, {**node.properties, **scope}) for node in projection.nodes]
    edges = [GraphEdge(edge.source, edge.target, edge.type, {**edge.properties, **scope})
             for edge in projection.edges]
    return GraphProjection(nodes, edges, workspace_id=projection.workspace_id, release_id=projection.release_id)


def build_projection(snapshot: MetadataSnapshot) -> GraphProjection:
    """Convert a canonical snapshot into stable Semantica graph objects."""
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    source = snapshot.source
    nodes.append(
        GraphNode(
            source.node_id,
            "DataSource",
            {"sourceType": source.source_type, "connRef": source.conn_ref, "version": source.version},
        )
    )
    for database in snapshot.databases:
        nodes.append(GraphNode(database.node_id, "Database", _database_properties(database)))
        edges.append(GraphEdge(source.node_id, database.node_id, "hasDatabase"))
    for table in snapshot.tables:
        table_properties = _table_properties(table)
        node_type = "View" if table.table_type.upper() == "VIEW" else "Table"
        nodes.append(GraphNode(table.node_id, node_type, table_properties))
        edges.append(GraphEdge(table.database_id, table.node_id, "hasTable"))
        for column in table.columns:
            nodes.append(GraphNode(column.node_id, "Column", _column_properties(column)))
            edges.append(GraphEdge(table.node_id, column.node_id, "hasColumn"))
    for join in snapshot.joins:
        nodes.append(GraphNode(join.node_id, "JoinPath", _join_properties(join)))
        edges.append(GraphEdge(join.left_table_id, join.node_id, "joinLeft"))
        edges.append(GraphEdge(join.node_id, join.right_table_id, "joinRight"))
    for lineage in snapshot.lineages:
        if lineage.source_column_id and lineage.target_column_id:
            edges.append(
                GraphEdge(
                    lineage.source_column_id,
                    lineage.target_column_id,
                    "lineageTo",
                    {"transformation": lineage.transformation, "completeness": lineage.completeness},
                )
            )
        edges.append(GraphEdge(lineage.view_id, lineage.source_table_id, "derivedFrom"))
    return GraphProjection(nodes, edges)


def add_deprecated_tombstones(
    projection: GraphProjection,
    previous: MetadataSnapshot | None,
    events: list[ChangeEvent],
) -> GraphProjection:
    """Keep removed physical objects visible but unusable in merge-only graph stores."""
    if not previous:
        return projection
    previous_objects = previous.object_map()
    existing = projection.node_ids()
    type_map = {"ds": "DataSource", "db": "Database", "tbl": "Table", "view": "View", "col": "Column", "jp": "JoinPath"}
    for event in events:
        if event.change_type != "removed" or event.object_id in existing:
            continue
        old = previous_objects.get(event.object_id, {})
        prefix = event.object_id.split(":", 1)[0]
        properties = {
            "status": "deprecated",
            "fingerprint": old.get("fingerprint") or event.old_fingerprint,
            "fqn": _old_fqn(prefix, old),
            "name": old.get("name", ""),
        }
        projection.nodes.append(GraphNode(event.object_id, type_map.get(prefix, "PhysicalObject"), properties))
    return projection


def _old_fqn(prefix: str, old: dict[str, Any]) -> str:
    if prefix == "col":
        return ".".join(str(old.get(key) or "") for key in ("database", "table", "name")).strip(".")
    if prefix in {"tbl", "view"}:
        return ".".join(str(old.get(key) or "") for key in ("database", "name")).strip(".")
    return str(old.get("name") or "")


def _database_properties(database) -> dict[str, Any]:
    return {"name": database.name, "charset": database.charset, "collation": database.collation}


def _table_properties(table) -> dict[str, Any]:
    return {
        "fqn": table.fqn,
        "name": table.name,
        "dbName": table.database,
        "tableType": table.table_type,
        "engine": table.engine,
        "comment": table.comment,
        "tableRole": table.table_role,
        "roleConfidence": table.role_confidence,
        "roleEvidence": table.role_evidence,
        "partitionKey": table.partition_key,
        "partitionType": table.partition_type,
        "partitionCount": table.partition_count,
        "status": table.status,
        "fingerprint": table.fingerprint,
    }


def _column_properties(column) -> dict[str, Any]:
    properties = {
        "fqn": column.fqn,
        "name": column.name,
        "dataType": column.data_type,
        "columnType": column.column_type,
        "ordinal": column.ordinal,
        "nullable": column.nullable,
        "columnKey": column.column_key,
        "isIndexed": column.is_indexed,
        "comment": column.comment,
        "colRole": _column_role(column),
        "isSensitive": column.is_sensitive,
        "sensitivityClass": column.sensitivity_class,
        "status": column.status,
        "fingerprint": column.fingerprint,
    }
    return properties


def _column_role(column) -> str:
    if column.is_sensitive:
        return "sensitive"
    if column.column_key in {"PRI", "UNI"}:
        return "key"
    if column.column_key == "MUL":
        return "foreign_key"
    lowered = column.name.lower()
    if any(token in lowered for token in ("time", "date", "day", "month", "year")):
        return "time"
    if any(token in column.data_type.lower() for token in ("int", "decimal", "numeric", "double", "float")):
        return "measure"
    return "dimension"


def _join_properties(join) -> dict[str, Any]:
    return {
        "leftColumn": join.left_column_id,
        "rightColumn": join.right_column_id,
        "cardinality": join.cardinality,
        "confidence": join.confidence,
        "source": join.source,
        "overlapRatio": join.overlap_ratio,
        # Neo4j 属性只接受原始类型/其数组——evidence 是 dict，序列化为 JSON 字符串
        "evidence": json.dumps(join.evidence, ensure_ascii=False, default=str),
        "level": join.level,
        "status": join.status,
        "usableForGeneration": join.status == "verified" and join.confidence >= 0.7,
    }
