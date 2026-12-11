# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Conservative, deterministic example selection after query requirements exist."""
from __future__ import annotations

import json

import sqlglot
from ..metrics.sql_structure import features as features
from ..metrics.sql_structure import signature




def match(task: dict, records: list[dict], *, dialect: str, revision_ids: list[str], snapshot_id: str,
          requirements: dict | None = None) -> list[dict]:
    """Match only verified same-source metric examples with known structural compatibility."""
    if not task.get("reference_metrics") or task.get("selected_metrics") or requirements is None:
        return []
    matches = []
    for record in records:
        if record.get("validated_status") != "verified" or record.get("source_id") != task.get("source_id"):
            continue
        if record.get("dialect") != dialect or record.get("schema_snapshot_id") != snapshot_id:
            continue
        try:
            metrics = json.loads(record.get("metric_keys_json") or "[]")
            revisions = json.loads(record.get("revision_ids_json") or "[]")
            recorded_features = json.loads(record.get("feature_json") or "{}")
            actual_features = features(record["sql_text"], dialect)
            if recorded_features and recorded_features != actual_features:
                continue
            structure = signature(record["sql_text"], dialect) if requirements.get("kind") == "task_fields" else actual_features
        except (ValueError, TypeError, sqlglot.errors.ParseError):
            continue
        if set(metrics) != set(task["reference_metrics"]) or set(revisions) != set(revision_ids):
            continue
        # Do not infer semantic compatibility from feature-set inclusion.
        expected = {k: v for k, v in requirements.items() if k != "kind"}
        if structure != expected:
            continue
        matches.append({"sample_id": record["verified_id"], "sql": record["sql_text"],
                        "instruction": "仅参考结构，本次时间与条件仍须重新构建并校验"})
    return sorted(matches, key=lambda r: r["sample_id"])[:2]


def requirements(task: dict) -> dict | None:
    """Derive a conservative match key from explicit task fields, not model SQL."""
    shape = task.get("query_structure") or {}
    if set(shape) != {"tables", "aggregates", "ratio"} or task.get("time"):
        return None
    if not all(isinstance(shape[k], list) for k in ("tables", "aggregates")) or not isinstance(shape["ratio"], bool):
        return None
    filters = task.get("filters") or []
    if any(not f.get("field") or not f.get("operator") for f in filters):
        return None
    return {"kind": "task_fields", "tables": sorted(t.split(".")[-1] for t in shape["tables"]),
            "aggregates": sorted(str(a).upper() for a in shape["aggregates"]), "ratio": shape["ratio"],
            "group_by": sorted(d.split(".")[-1] for d in task.get("dimensions") or []),
            "predicates": sorted([[f["field"].split(".")[-1], str(f["operator"]).upper()] for f in filters])}
