# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stable IDs, canonical fingerprints and snapshot diffs."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from .model import ColumnMeta, MetadataSnapshot, TableMeta


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def column_fingerprint(column: ColumnMeta) -> str:
    """Return a structure-only fingerprint for one column."""
    body = "|".join(
        [
            column.name,
            column.data_type,
            column.column_type,
            str(column.nullable),
            column.column_key,
            str(column.is_indexed),
            str(column.ordinal),
            column.comment or "",
            column.extra or "",
        ]
    )
    return _digest(body)


def table_fingerprint(table: TableMeta) -> str:
    """Return a structure-only fingerprint for a table and ordered columns."""
    columns = "|".join(
        f"{column.name}:{column_fingerprint(column)}"
        for column in sorted(table.columns, key=lambda item: item.ordinal)
    )
    body = "|".join(
        [
            table.name,
            table.table_type,
            table.engine,
            table.comment or "",
            table.view_definition or "",
            table.partition_key or "",
            table.partition_type or "",
            columns,
        ]
    )
    return _digest(body)


def apply_fingerprints(snapshot: MetadataSnapshot) -> MetadataSnapshot:
    """Populate column and table fingerprints in-place and return snapshot."""
    for table in snapshot.tables:
        for column in table.columns:
            column.fingerprint = column_fingerprint(column)
        table.fingerprint = table_fingerprint(table)
    return snapshot


@dataclass(frozen=True)
class ChangeEvent:
    object_id: str
    object_kind: str
    change_type: str
    severity: str
    old_fingerprint: str = ""
    new_fingerprint: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def event_key(self) -> str:
        body = json.dumps(
            {
                "object_id": self.object_id,
                "object_kind": self.object_kind,
                "change_type": self.change_type,
                "old": self.old_fingerprint,
                "new": self.new_fingerprint,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return _digest(body)


def _kind(object_id: str) -> str:
    return object_id.split(":", 1)[0]


def diff_snapshots(
    previous: MetadataSnapshot | None,
    current: MetadataSnapshot,
) -> list[ChangeEvent]:
    """Compare stable identities without treating sampled absence as deletion.

    A sampled snapshot is the current observation, not a complete inventory.
    Missing objects and inferred type changes remain visible in its scope for
    review, but cannot produce destructive schema-change events downstream.
    """
    current_objects = current.object_map()
    previous_objects = previous.object_map() if previous else {}
    events: list[ChangeEvent] = []
    sampled_schema = (
        current.scope.get("engine") == "sampled"
        or current.scope.get("population_scope") == "bounded_sample"
        or current.scope.get("metadata_scope") == "sampled_schema"
    )
    observations: dict[str, Any] = {}
    if sampled_schema:
        observations = {
            "base_snapshot_id": previous.snapshot_id if previous else None,
            "metadata_scope": "sampled_schema",
            "unconfirmed_removals": [],
            "observed_type_changes": [],
        }
        # Replace on repeat calls, keeping this operation idempotent. The
        # current snapshot still contains only objects actually observed.
        current.scope["change_observations"] = observations

    for object_id in sorted(current_objects.keys() - previous_objects.keys()):
        kind = _kind(object_id)
        events.append(
            ChangeEvent(object_id, kind, "added", "low", new_fingerprint=_fingerprint(current_objects[object_id]))
        )

    for object_id in sorted(previous_objects.keys() - current_objects.keys()):
        kind = _kind(object_id)
        if sampled_schema:
            observations["unconfirmed_removals"].append({
                "object_id": object_id, "object_kind": kind,
                "reason": "not_observed_in_sample",
            })
            continue
        severity = "highest" if kind == "col" else "high" if kind in {"tbl", "view"} else "medium"
        events.append(
            ChangeEvent(object_id, kind, "removed", severity, old_fingerprint=_fingerprint(previous_objects[object_id]))
        )

    for object_id in sorted(current_objects.keys() & previous_objects.keys()):
        old = previous_objects[object_id]
        new = current_objects[object_id]
        old_fp = _fingerprint(old)
        new_fp = _fingerprint(new)
        if old_fp == new_fp:
            continue
        details: dict[str, Any] = {}
        if _kind(object_id) == "col":
            type_changed = (
                old.get("data_type") != new.get("data_type")
                or old.get("column_type") != new.get("column_type")
            )
            change_type = "type_changed" if type_changed else "updated"
            severity = "high" if type_changed else "medium"
            details["type_changed"] = type_changed
            details["old_data_type"] = old.get("data_type")
            details["new_data_type"] = new.get("data_type")
            details["old_column_type"] = old.get("column_type")
            details["new_column_type"] = new.get("column_type")
            if sampled_schema and type_changed:
                observations["observed_type_changes"].append({
                    "object_id": object_id,
                    "old_data_type": old.get("data_type"), "new_data_type": new.get("data_type"),
                    "old_column_type": old.get("column_type"), "new_column_type": new.get("column_type"),
                    "reason": "type_inferred_from_sample",
                })
                change_type, severity = "updated", "low"
                details = {"type_change_observed": True, "requires_confirmation": True,
                           "metadata_scope": "sampled_schema"}
        elif _kind(object_id) in {"tbl", "view"}:
            change_type = "updated"
            severity = "high" if old.get("table_type") != new.get("table_type") else "medium"
        else:
            change_type = "updated"
            severity = "medium"
        events.append(ChangeEvent(object_id, _kind(object_id), change_type, severity, old_fp, new_fp, details))
    return events


def _fingerprint(data: dict[str, Any]) -> str:
    explicit = data.get("fingerprint")
    if explicit:
        return str(explicit)
    sanitized = {
        key: value
        for key, value in data.items()
        if key not in {"status", "observed_at", "top_k", "sample_values", "null_ratio", "distinct_count"}
    }
    return _digest(json.dumps(sanitized, sort_keys=True, ensure_ascii=False, default=str))
