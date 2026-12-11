# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Parent-owned evidence computation without leasing or reopening fetch tasks."""
from __future__ import annotations

import hashlib
import time

from . import budget_service as budget, evidence, lifecycle, result_tools, task_store
from .contracts import FetchAction


def execute(body: dict) -> dict:
    """Compute on owned evidence and atomically publish named outputs.

    Args:
        body: analysis_id, attempt_id and a compute proposal.
    Returns:
        Idempotent computation result, or a local correction without querying data.
    """
    action = FetchAction.model_validate(body["proposal"])
    if action.action != "compute" or action.findings or action.assumptions:
        raise ValueError(
            "compute-results 的 proposal 只接受 compute 类型；"
            "findings/assumptions 是任务层字段，不要放在 proposal 里；"
            "proposal 只含 action/algorithm/code/inputs/params/evidence_refs/reason"
        )
    state = lifecycle.refresh(body["analysis_id"])
    available = evidence.available(state)
    owners = [available.get(ref) for ref in action.evidence_refs]
    if any(owner is None for owner in owners):
        raise ValueError("compute-results inputs must be valid evidence in this analysis")
    bindings = _input_bindings(state, owners)
    sources = {item["source_id"] for item in bindings}
    source_id = next(iter(sources)) if len(sources) == 1 else ""
    if body["attempt_id"] in state.get("attempts", {}):
        reserved = budget.reserve(body["analysis_id"], body["attempt_id"], delivery=True, payload=body)
        return budget.replay_response(body["analysis_id"], reserved)
    spec = result_tools.ComputationTarget(
        "compute-" + hashlib.sha256(body["attempt_id"].encode()).hexdigest()[:16], source_id, action.row_limit or 500)
    reserved = budget.reserve(body["analysis_id"], body["attempt_id"], delivery=True, payload=body)
    if reserved["replay"]:
        return budget.replay_response(body["analysis_id"], reserved)
    computation_id = spec.task_id
    started = time.monotonic()
    try:
        with budget.action_scope(body["analysis_id"], body["attempt_id"]):
            response = result_tools.execute({**body, "parent_computation": True}, spec, action)
        # Recheck inputs before publication, after all files have been produced.
        result_tools.load_inputs(task_store.get(body["analysis_id"]), None, action.evidence_refs)
        if _input_bindings(task_store.get(body["analysis_id"]), owners) != bindings:
            raise ValueError("input source generation changed during computation")
        for record in response["results"]:
            record["source_bindings"] = bindings
        with task_store.mutate(body["analysis_id"]) as current:
            budget.active(current)
            current.setdefault("computations", {})[computation_id] = {
                "computation_id": computation_id, "source_id": source_id,
                "source_ids": sorted(sources),
                "input_evidence_refs": action.evidence_refs, "reason": action.reason,
                "results": response["results"], "status": "succeeded",
                "elapsed_ms": round((time.monotonic() - started) * 1000), "created_at": task_store.now()}
            budget.event(current, "quality", "parent_computation_succeeded", computation_id=computation_id,
                         evidence_refs=[r["evidence_id"] for r in response["results"]])
            response["computation_id"] = computation_id
            current["attempts"][body["attempt_id"]].update(status="completed", response=response)
    except (ValueError, RuntimeError, OSError) as exc:
        response = {"ok": False, "status": "revise_computation", "detail": str(exc),
                    "next_action": "修正计算参数并使用新attempt_id；不重开取数任务。"}
    except Exception as exc:
        budget.settle(body["analysis_id"], body["attempt_id"],
                      {"ok": False, "status": "computation_error", "detail": type(exc).__name__})
        raise
    budget.settle(body["analysis_id"], body["attempt_id"], response)
    return response


def _input_bindings(state: dict, owners: list[dict | None]) -> list[dict]:
    """Capture and validate every physical source used by the input evidence."""
    from ..datasource import store as source_store

    expected: dict[str, dict] = {}
    for owner in owners:
        if owner is None:
            continue
        inherited = owner["result"].get("source_bindings") or []
        owner_source = owner["spec"].get("source_id")
        if owner_source and inherited and owner_source not in {item["source_id"] for item in inherited}:
            raise ValueError("input evidence source binding does not match its owner: " + owner_source)
        if inherited:
            expected.update({item["source_id"]: item for item in inherited})
        elif owner_source:
            expected.setdefault(owner_source, {"source_id": owner_source})
    bindings = []
    for source_id, prior in sorted(expected.items()):
        source = source_store.find_local_source(source_id, workspace_id=state["workspace_id"])
        if not source or not source.get("enabled"):
            raise ValueError("input source is no longer available: " + source_id)
        generation = int(source.get("binding_generation") or 1)
        if prior.get("binding_generation") is not None and int(prior["binding_generation"]) != generation:
            raise ValueError("input source generation changed: " + source_id)
        bindings.append({"source_id": source_id, "binding_generation": generation})
    if not bindings:
        raise ValueError("compute-results requires inputs from registered sources")
    return bindings
