# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Structured task snapshots, incremental data changes and action receipts."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy

from .handoff import model_feedback


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, default=str).encode()).hexdigest()


def model_materials(materials: dict) -> dict:
    """Remove structural duplicates from a new model projection, before publication."""
    value = deepcopy(model_feedback(materials))
    basis = value.get("business_basis", {})
    basis.pop("user", None)  # Original question and conditions live in request.
    basis["user_ref"] = "request"
    coordinator = basis.get("coordinator", {})
    coordinator["task_ref"] = "task"
    coordinator.pop("proposed_goals", None)  # request.goals retains the full intent.
    for key in ("constraints", "expected_output", "acceptance", "required_outputs", "exploration_authority",
                "scope", "requirement_basis"):
        coordinator.pop(key, None)  # These retain their coordinator origin in task.
    for key in ("defaults", "assumptions"):
        basis.pop(key, None)
    value.get("task", {}).pop("required_outputs", None)
    value.get("completion_contract", {}).pop("required", None)
    records = value.setdefault("query_results", [])
    seen = {r["evidence_id"] for r in records}
    for key in ("result", "results"):
        extra = value.pop(key, [])
        for record in extra if isinstance(extra, list) else [extra]:
            if record.get("evidence_id") and record["evidence_id"] not in seen:
                records.append(record)
                seen.add(record["evidence_id"])
    for dependency in value.get("dependencies", {}).values():
        extra = dependency.pop("results", [])
        dependency["evidence_refs"] = [r["evidence_id"] for r in extra]
        for record in extra:
            if record["evidence_id"] not in seen:
                records.append(record)
                seen.add(record["evidence_id"])
    return value


def project(saved: dict, materials: dict) -> dict:
    """Return the initial projection or only changes since the last confirmed action."""
    hashes = saved.setdefault("hashes", {})
    initial = "control_hash" not in saved
    value = model_materials(materials)
    resources = value.get("analysis_resources", {})
    control = {key: resources.get(key) for key in (
        "phase", "closing_reason", "close_optional_exploration", "analysis_effort", "behavior_policy_version")}
    indexed = {"query_results": "evidence_id", "result_catalog": "evidence_id", "computation_docs": "algorithm",
               "physical_evidence": "evidence_id", "assumptions": "decision_id"}
    changes = {}
    for key, item in value.items():
        if key in {"analysis_resources", "remaining_seconds_for_fetch"}:
            continue
        if key == "sql_examples" and not initial:
            continue  # prepare examples are immutable initial context.
        if key == "findings":
            finding_hashes = [_hash(row) for row in item]
            unseen = [row for row in item if _hash(row) not in hashes.get(key, [])]
            if unseen:
                changes[key] = unseen
            hashes[key] = finding_hashes
            continue
        if key in indexed:
            def identity(row: dict, field: str = indexed[key]) -> str:
                return str(row.get(field) or _hash(row))
            current = {identity(row): _hash(row) for row in item}
            previous = hashes.get(key, {})
            changed = [row for row in item if previous.get(identity(row)) != _hash(row)]
            removed = [ref for ref in previous if ref not in current]
            if changed:
                changes[key] = changed
            if removed:
                changes[key + "_removed"] = removed
            hashes[key] = current
        else:
            digest = _hash(item)
            if hashes.get(key) != digest:
                changes[key] = item
            hashes[key] = digest
    control_hash = _hash(control)
    control_changed = saved.get("control_hash") != control_hash
    saved["control_hash"] = control_hash
    if initial:
        saved["sql_hashes"] = [_hash(row["sql"]) for row in value["query_results"] if row.get("sql")]
        return value
    if control_changed:
        changes["remaining_seconds_for_fetch"] = value["remaining_seconds_for_fetch"]
        changes["analysis_resources"] = resources
    return changes


def action_result(saved: dict, task: dict, proposal: dict, response: dict) -> dict:
    """Deduplicate projected data already supplied by the action or its response."""
    feedback = model_feedback(response)
    seen = saved["hashes"].get("query_results", {})
    known_sql = saved.setdefault("sql_hashes", [])

    if proposal.get("sql") and _hash(proposal["sql"]) not in known_sql:
        known_sql.append(_hash(proposal["sql"]))

    def compact(value):
        if isinstance(value, list):
            return [compact(item) for item in value]
        if not isinstance(value, dict):
            return value
        if value.get("evidence_id") in seen and "preview_rows" in value:
            return {"evidence_id": value["evidence_id"]}
        result = {key: compact(item) for key, item in value.items() if key != "materials"}
        if result.get("sql"):
            digest = _hash(result["sql"])
            if digest in known_sql:
                result.pop("sql")
            else:
                known_sql.append(digest)
        return result

    feedback = compact(feedback)
    # Query results and loaded docs are already visible in this reply;
    # the next material synchronization must not copy them again.
    from .result_tools import model_record
    ids = {r.get("evidence_id") for r in response.get("results", [])}
    if isinstance(response.get("result"), dict):
        ids.add(response["result"].get("evidence_id"))
    for record in task.get("results", []):
        if record["evidence_id"] in ids:
            saved["hashes"].setdefault("query_results", {})[record["evidence_id"]] = _hash(model_record(record))
    doc = response.get("computation_doc")
    if doc:
        projected = {key: doc[key] for key in ("algorithm", "documentation")}
        saved["hashes"].setdefault("computation_docs", {})[doc["algorithm"]] = _hash(projected)
    physical_id = response.get("evidence_id")
    for record in task.get("evidence_requests", []):
        if record["evidence_id"] == physical_id:
            saved["hashes"].setdefault("physical_evidence", {})[physical_id] = _hash(record)
    # These were emitted by the assistant action and accepted into
    # durable task state; do not echo their complete text in materials.
    saved["hashes"]["findings"] = [_hash(row) for row in task.get("findings", [])]
    if task.get("pending_computation"):
        saved["hashes"]["pending_computation"] = _hash(task["pending_computation"])
    return feedback
