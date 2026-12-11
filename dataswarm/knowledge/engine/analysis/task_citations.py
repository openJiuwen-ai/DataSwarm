# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind verified same-source citations to a task without rerunning or copying data."""
from __future__ import annotations

from copy import deepcopy
import hashlib

from . import budget_service as budget, evidence, task_store
from .contracts import FetchAction, TaskResult
from .result_tools import load_inputs


def bind(body: dict, action: FetchAction) -> tuple[FetchAction, dict[str, str]]:
    """Import cited same-analysis files as owned aliases, preserving input lineage.

    Invalid references stay explicit for completion's existing repair flow.
    No business SQL, file writes or model requests occur here.
    """
    initial = task_store.get(body["analysis_id"])
    task = budget.active(initial, body["task_id"], body["lease"])
    available = evidence.available(initial)
    refs = list(dict.fromkeys(action.evidence_refs))
    aliases = {}
    errors = {}
    for ref in refs:
        owner = available.get(ref)
        if owner is None or owner["spec"]["source_id"] != task["spec"]["source_id"]:
            errors[ref] = "evidence must be available in this analysis and data source"
            continue
        try:
            record = load_inputs(initial, None, [ref])[0]["record"]
        except (ValueError, OSError) as exc:
            errors[ref] = str(exc)
            continue  # Invalid evidence must remain a citation error, not a query retry.
        if owner["spec"]["task_id"] == body["task_id"]:
            continue
        alias = deepcopy(record)
        alias.update(evidence_id=body["task_id"] + "-cite-" + hashlib.sha256(ref.encode()).hexdigest()[:24],
                     kind="reuse", input_evidence_refs=[ref],
                     computation={"method": "citation", "input_hashes": {ref: record["artifact_hash"]},
                                  "source_task_id": owner["spec"]["task_id"]})
        aliases[ref] = (record, TaskResult.model_validate(alias).model_dump())
    if not aliases:
        return action, errors
    with task_store.mutate(body["analysis_id"]) as current:
        owned = budget.active(current, body["task_id"], body["lease"])
        current_available = evidence.available(current)
        mapping = {}
        for ref, (expected, alias) in aliases.items():
            if current_available.get(ref, {}).get("result") != expected:
                errors[ref] = "evidence changed during citation binding"
                continue
            mapping[ref] = alias["evidence_id"]
            if not any(r["evidence_id"] == alias["evidence_id"] for r in evidence.results(owned)):
                owned["results"] = [*evidence.results(owned), alias]
                if not owned.get("result"):
                    owned["result"] = alias
                budget.event(current, "fetch", "citation_bound", body["task_id"],
                             source_evidence_id=ref, evidence_id=alias["evidence_id"])
        owned.setdefault("citation_bindings", {}).update(mapping)
    return action.model_copy(update={
        "evidence_refs": [mapping.get(ref, ref) for ref in action.evidence_refs],
        "output_bindings": [b.model_copy(update={"evidence_id": mapping.get(b.evidence_id, b.evidence_id)})
                            for b in action.output_bindings],
        "deliverable_bindings": [b.model_copy(update={"evidence_id": mapping.get(b.evidence_id, b.evidence_id)})
                                 for b in action.deliverable_bindings]}), errors
