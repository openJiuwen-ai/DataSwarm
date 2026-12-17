# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-scoped model grants issued and reconciled inside short ledger transactions."""
from __future__ import annotations

import time
import uuid

from . import budget_service as budget
from . import recovery


def allocate(state: dict, selected: list[dict]) -> None:
    """Fence the execution owner and split available capacity across ready and waiting work."""
    if not selected:
        return
    calls, tokens = budget.model_balance(state)
    # Keep a share for parent interpretation in addition to its delivery reserve.
    shares = len(selected) + 1 + sum(t["status"] == "planned" for t in state["tasks"].values())
    calls = max(0, (calls - budget.PARENT_CALLS) // shares)
    tokens = max(0, (tokens - budget.PARENT_TOKENS) // shares)
    for item in selected:
        tid = item["task"]["task_id"]
        task = state["tasks"][tid]
        grant_id = uuid.uuid4().hex
        grant = {"task_id": tid, "lease": item["lease"], "calls": calls, "tokens": tokens,
                 "deadline": state["deadline"] - budget.delivery_reserve(state)}
        state.setdefault("worker_grants", {})[grant_id] = grant
        task["worker_execution"] = {"id": grant_id, "expires_at": time.time() + 300}
        item["grant"] = {"id": grant_id, **grant}


def resume(body: dict, jobs: list[dict]) -> dict:
    """Reassign an interrupted lease without replaying any unconfirmed action."""
    from . import task_store

    if not body.get("task_id") or not body.get("lease"):
        raise ValueError("fetch-run requires a current task lease")
    tid = body["task_id"]
    with task_store.mutate(body["analysis_id"]) as state:
        task = budget.active(state, tid, body["lease"])
        if task.get("worker_execution") or any(
                a["task_id"] == tid and a["status"] == "running" for a in state.get("attempts", {}).values()):
            return {"status": "in_progress", "pending_task_ids": [tid]}
        pending_action = task.get("pending_action") or task.get("worker_dialogue", {}).get("pending")
        if pending_action:
            attempt = state.get("attempts", {}).get(pending_action["attempt_id"], {})
            response = attempt.get("response") or {}
            if attempt.get("status") != "completed" or not response or response.get("reason") in {
                    "action_error", "worker_interrupted"}:
                return {"ok": False, "status": "blocked", "reason": "worker_action_indeterminate",
                        "next_action": "动作结果尚未确认，保留证据，不自动重跑。"}
            task.pop("pending_action", None)
            if task.get("worker_dialogue"):
                task["worker_dialogue"].pop("pending", None)
        if task["status"] == "interrupted" and sum(
                t["status"] in {"running", "repairing"} for t in state["tasks"].values()
        ) >= state["limits"]["max_concurrent"]:
            return {"status": "in_progress", "reason": "concurrency_limit"}
        task["status"] = "running"
        item = {"task": task["spec"], "lease": task["lease"]}
        allocate(state, [item])
        jobs.append(item["grant"])
    return {"status": "in_progress", "pending_task_ids": [tid]}


def pending(state: dict) -> list[str]:
    """Include completed actions until the owning plugin returns their usage."""
    return sorted(g["task_id"] for g in state.get("worker_grants", {}).values() if "settled" not in g)


def owned(state: dict, grant_id: str) -> dict:
    """Reject missing, late or superseded worker calls."""
    grant = state.get("worker_grants", {}).get(grant_id)
    if not grant or "settled" in grant:
        raise PermissionError("inactive worker grant")
    task = state["tasks"][grant["task_id"]]
    revised = task.get("needs_revision") and task["status"] == "planned" and not task["lease"]
    if task.get("worker_execution", {}).get("id") != grant_id or (
            task["lease"] != grant["lease"] and not revised):
        raise PermissionError("worker grant no longer owns task")
    return grant


def settle(state: dict, receipt: dict) -> dict:
    """Charge cumulative usage once. Only service-owned action results reach the parent."""
    key = receipt["id"]
    grant = state.get("worker_grants", {}).get(key)
    if not grant:
        raise PermissionError("unknown worker grant")
    calls, tokens = receipt["calls"], receipt["tokens"]
    if any(type(v) is not int or v < 0 for v in (calls, tokens)) or calls > grant["calls"]:
        raise ValueError("invalid worker usage")
    usage = {"model_calls": calls, "model_tokens": tokens}
    if "settled" in grant:
        if grant["settled"] != usage:
            raise ValueError("conflicting worker settlement")
        return grant["result"]
    owned(state, key)
    tid = grant["task_id"]
    task = state["tasks"][tid]
    for name, value in usage.items():
        state["usage"][name] += value
    grant["settled"] = usage
    grant.pop("cursor", None)
    grant.pop("environment", None)
    task.pop("worker_execution")
    if task["status"] in {"running", "repairing"}:
        result = recovery.reject(task, "budget_exhausted" if receipt.get("exhausted") else "model_error",
                                 "取数子任务未提交完成声明，保留已取得的证据。")
    else:
        result = grant.get("result", {"status": task["status"], "ok": False})
    grant["result"] = {**result, "task_id": tid}
    budget.event(state, "fetch", "worker_settled", tid, **usage)
    return grant["result"]
