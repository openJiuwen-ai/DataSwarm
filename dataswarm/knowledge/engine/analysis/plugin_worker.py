# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host-only worker operations. The service owns all data access and authoritative results."""
from __future__ import annotations

import time
import uuid

from . import behavior_policy, fetch_service, lifecycle, task_store, worker, worker_grants, worker_materials
from . import budget_service as budget
from .algorithm_tools import capabilities
from .contracts import FetchAction


def _materials(aid: str, grant: dict, initial: dict, environment: dict) -> dict:
    state = lifecycle.refresh(aid)
    tid = grant["task_id"]
    task = budget.active(state, tid, grant["lease"])
    closing = (state["phase"] == "closing" or task["rounds"] >= state["limits"]["max_task_rounds"]
               or task.get("completion_revision") or task.get("exploration_stopped")
               or budget.task_sql_exhausted(state, tid))
    if closing and not task.get("exploration_stopped"):
        with task_store.mutate(aid) as current:
            budget.active(current, tid, grant["lease"])["exploration_stopped"] = True
    return worker.project_materials(state, tid, initial, environment, grant["deadline"] - time.time(), bool(closing))


def prepare(aid: str, grant: dict) -> dict:
    """Return task materials with dispatch, without exposing the lease."""
    key, tid = grant["id"], grant["task_id"]
    body = {"analysis_id": aid, "task_id": tid, "lease": grant["lease"]}
    job = {name: grant[name] for name in ("id", "task_id", "calls", "tokens", "deadline")}
    if not job["calls"] or not job["tokens"]:
        return {**job, "done": True, "exhausted": True}
    with budget.worker_scope(key):
        prepared = worker.prepare_worker(body)
        if "initial" not in prepared:
            with task_store.mutate(aid) as state:
                worker_grants.owned(state, key)["result"] = prepared
            return {**job, "done": True}
        initial, environment = prepared["initial"], prepared["environment"]
        materials = _materials(aid, grant, initial, environment)
        if materials["settlement_only"] and not materials["query_results"]:
            result = fetch_service._reject(body, "delivery_checkpoint", "本任务无有效成果可整理，保留必要缺口")
            with task_store.mutate(aid) as state:
                worker_grants.owned(state, key)["result"] = result
            return {**job, "done": True}
        cursor: dict = {}
        projection = worker_materials.project(cursor, materials)
        with task_store.mutate(aid) as state:
            current = worker_grants.owned(state, key)
            current["cursor"] = cursor
            current["environment"] = environment
            version = state.get("behavior_policy_version", "")
        return {**job, "materials": projection, "policy_rules": behavior_policy.rules(version),
                "capabilities": capabilities()}


def step(aid: str, key: str, proposal: dict) -> dict:
    """Execute one fenced action. The host owns model messages and prompt formatting."""
    action = FetchAction.model_validate(proposal).model_dump()
    with budget.worker_scope(key):
        with task_store.mutate(aid) as state:
            grant = worker_grants.owned(state, key)
            if "result" in grant:
                return {"done": True}
            tid = grant["task_id"]
            task = budget.active(state, tid, grant["lease"])
            if "cursor" not in grant:
                raise ValueError("worker not prepared")
            if task.get("pending_action"):
                raise ValueError("worker already has a pending action")
            attempt_id = "worker-" + uuid.uuid4().hex
            task["pending_action"] = {"attempt_id": attempt_id, "proposal": action}
            request = {name: state["intent"].get(name) for name in ("question_raw", "goals", "conditions", "defaults")}
        result = fetch_service.step({"analysis_id": aid, "task_id": tid, "lease": grant["lease"],
                                     "attempt_id": attempt_id, "proposal": action})
        done = result.get("status") in {"completed", "failed", "revise_plan", "resume_task"}
        if not done:
            materials = _materials(aid, grant, {"request": request}, grant["environment"])
        with task_store.mutate(aid) as state:
            current = worker_grants.owned(state, key)
            task = state["tasks"][tid]
            if task.get("pending_action", {}).get("attempt_id") != attempt_id:
                raise ValueError("worker action no longer owned")
            task.pop("pending_action")
            if done:
                current["result"] = result
                return {"done": True}
            cursor = current["cursor"]
            feedback = worker_materials.action_result(cursor, task, action, result)
            delta = worker_materials.project(cursor, materials)
        return {"done": False, "action_result": feedback, "material_changes": delta, "observed_at": task_store.now()}
