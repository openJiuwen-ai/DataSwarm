# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Atomic action reservations shared by analysis tools and model callers."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import re
import hashlib
import json
from typing import Any, Iterator, overload

from dataswarm.knowledge.engine.access.sql_accounting import SQLAdmissionError

from . import task_store

_current_action: ContextVar[tuple[str, str] | None] = ContextVar("analysis_action", default=None)
_worker_owner: ContextVar[str] = ContextVar("analysis_worker_owner", default="")
_shared_query: ContextVar[tuple[str, str] | None] = ContextVar("analysis_shared_query", default=None)

PARENT_CALLS = 4
PARENT_TOKENS = 12000


def model_balance(state: dict) -> tuple[int, int]:
    """Return unallocated calls and tokens, keeping reservations out of actual usage."""
    limits, used = state["limits"], state["usage"]
    calls = limits["max_model_calls"] - used["model_calls"]
    tokens = limits["max_model_tokens"] - used["model_tokens"]
    for grant in state.get("worker_grants", {}).values():
        if "settled" not in grant:
            calls -= grant["calls"]
            tokens -= grant["tokens"]
    return calls, tokens


def delivery_reserve(state: dict) -> float:
    """Reserve report synthesis time within the existing lifecycle, scaled for short runs."""
    return min(180.0, state["limits"]["wall_seconds"] * .2)


@contextmanager
def shared_query_scope(analysis_id: str, query_id: str) -> Iterator[None]:
    """Charge physical execution to the analysis even if its first consumer leaves."""
    token = _shared_query.set((analysis_id, query_id))
    try:
        yield
    finally:
        _shared_query.reset(token)


def touch_waiter(analysis_id: str) -> None:
    """Keep an existing waiting attempt alive without reserving another action."""
    current = _current_action.get()
    if not current or current[0] != analysis_id:
        return
    with task_store.mutate(analysis_id) as state:
        attempt = state["attempts"][current[1]]
        task = state["tasks"].get(attempt["task_id"])
        if task:
            active(state, attempt["task_id"], task["lease"])
            attempt["started_at"] = datetime.now(timezone.utc).timestamp()
            if task.get("worker_execution"):
                task["worker_execution"]["expires_at"] = attempt["started_at"] + 300


@contextmanager
def worker_scope(owner: str) -> Iterator[None]:
    """Fence late responses from an invocation whose execution lease expired."""
    token = _worker_owner.set(owner)
    try:
        yield
    finally:
        _worker_owner.reset(token)


class BudgetExceeded(SQLAdmissionError):
    """An action cannot start without available quota and an active lease."""


def event(state: dict, stage: str, kind: str, task_id: str = "", **facts: Any) -> None:
    """Record bounded facts alongside a necessary state mutation."""
    events = state.setdefault("events", [])
    events.append({"sequence": len(events) + 1, "at": task_store.now(), "stage": stage,
                   "kind": kind, "task_id": task_id, "facts": facts})


@overload
def active(state: dict) -> None: ...


@overload
def active(state: dict, task_id: str, lease: str) -> dict: ...


def active(state: dict, task_id: str = "", lease: str = "") -> dict | None:
    """Validate analysis lifetime and, when supplied, task ownership."""
    if state["status"] != "running":
        raise BudgetExceeded("analysis_finished")
    if state.get("phase") != "closing" and datetime.now(timezone.utc).timestamp() >= state["deadline"]:
        raise BudgetExceeded("deadline_exhausted")
    if not task_id:
        return None
    task = state["tasks"].get(task_id)
    if not task or not lease or task.get("lease") != lease or task["status"] not in {"running", "repairing", "interrupted"}:
        raise BudgetExceeded("invalid_task_lease")
    if _worker_owner.get() and (task.get("worker_execution") or {}).get("id") != _worker_owner.get():
        raise BudgetExceeded("worker_execution_expired")
    owner = (task.get("worker_execution") or {}).get("id")
    if owner and owner in state.get("worker_grants", {}) and _worker_owner.get() != owner:
        raise BudgetExceeded("worker_already_assigned")
    return task


def reserve(analysis_id: str, attempt_id: str, *, task_id: str = "", lease: str = "",
            model_tokens: int = 0, delivery: bool = False, payload: dict | None = None,
            task_round: bool = False, worker_settlement: bool = False) -> dict:
    """Reserve one tool or model action idempotently before remote work."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", attempt_id):
        raise ValueError("invalid attempt identifier")
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest() if payload else ""
    with task_store.mutate(analysis_id) as state:
        attempts = state.setdefault("attempts", {})
        if attempt_id in attempts:
            previous = attempts[attempt_id]
            if previous["task_id"] != task_id:
                raise BudgetExceeded("attempt_owner_mismatch")
            if previous.get("fingerprint", "") != fingerprint:
                raise ValueError("attempt_id already belongs to a different action payload")
            draft_returned = (previous["status"] == "completed"
                              and (previous.get("response") or {}).get("status") == "revise_plan")
            if task_id and state["tasks"].get(task_id, {}).get("lease") != lease and not draft_returned:
                raise BudgetExceeded("invalid_task_lease")
            if previous["status"] == "running" and datetime.now(timezone.utc).timestamp() - previous.get("started_at", state["deadline"]) > 300:
                raise BudgetExceeded("attempt_in_progress_timeout")
            return {"replay": True, **previous}
        # Closing only permits settlement/report work. Its lifetime is governed
        # by the existing conversation timeout, not another analysis budget.
        settling = delivery and state.get("phase") in {"closing", "delivered"}
        if delivery and model_tokens and state["status"] in {"completed", "partial", "failed"}:
            task = None
        else:
            task = active(state, task_id, lease)
        if not delivery and state.get("phase") == "closing":
            raise BudgetExceeded("analysis_closing")
        if not delivery and state["deadline"] - datetime.now(timezone.utc).timestamp() <= delivery_reserve(state):
            raise BudgetExceeded("delivery_time_reserved")
        if task and not model_tokens and any(a["task_id"] == task_id and a["status"] == "running"
                                             and not a["reserved_tokens"] for a in attempts.values()):
            raise BudgetExceeded("task_action_in_progress")
        used, limits = state["usage"], state["limits"]
        key = "model_calls" if model_tokens else "tools"
        if model_tokens and not settling:
            calls, tokens = model_balance(state)
            protect_parent = worker_settlement or not delivery
            if calls <= (PARENT_CALLS if protect_parent else 0):
                raise BudgetExceeded("model_calls_exhausted")
            if model_tokens > tokens - (PARENT_TOKENS if protect_parent else 0):
                raise BudgetExceeded("model_tokens_exhausted")
        if task_round:
            if task is None:
                raise ValueError("task round requires an owned task")
            if task.get("rounds", 0) >= limits["max_task_rounds"]:
                task.update(status="failed", last_error={"reason": "task_rounds_exhausted"})
                event(state, "recovery", "failed", task_id, reason="task_rounds_exhausted",
                      rounds_used=task["rounds"], rounds_limit=limits["max_task_rounds"])
                record = {"attempt_id": attempt_id, "task_id": task_id, "status": "completed",
                          "reserved_tokens": 0, "sql_count": 0, "fingerprint": fingerprint,
                          "response": {"ok": False, "status": "failed", "reason": "task_rounds_exhausted"}}
                attempts[attempt_id] = record
                return {"replay": True, **record}
            task["rounds"] = task.get("rounds", 0) + 1
        used[key] += 1
        used["model_tokens"] += model_tokens
        record = {"attempt_id": attempt_id, "task_id": task_id, "status": "running",
                  "started_at": datetime.now(timezone.utc).timestamp(),
                  "reserved_tokens": model_tokens, "sql_count": 0, "response": None, "fingerprint": fingerprint}
        attempts[attempt_id] = record
        if task:
            task["status"] = "running"
            if task.get("worker_execution"):
                task["worker_execution"]["expires_at"] = datetime.now(timezone.utc).timestamp() + 300
        return {"replay": False, **record}


def consume_sql(*, metadata: bool = False) -> None:
    """Charge every actual SQL call made inside the current analysis action."""
    shared = _shared_query.get()
    if shared:
        with task_store.mutate(shared[0]) as state:
            active(state)
            if state.get("phase") == "closing":
                raise BudgetExceeded("analysis_closing")
            if metadata:
                state["usage"]["schema_sql"] = state["usage"].get("schema_sql", 0) + 1
                return
            current = _current_action.get()
            attempt = state["attempts"].get(current[1]) if current else None
            _charge_sql(state, attempt)
            event(state, "fetch", "physical_query", query_id=shared[1])
        return
    current = _current_action.get()
    if current is None:
        return
    analysis_id, attempt_id = current
    with task_store.mutate(analysis_id) as state:
        active(state)
        if state.get("phase") == "closing":
            raise BudgetExceeded("analysis_closing")
        attempt = state["attempts"][attempt_id]
        task = state["tasks"].get(attempt["task_id"])
        if task and task["status"] not in {"running", "repairing"}:
            raise BudgetExceeded("task_finished")
        if metadata:
            state["usage"]["schema_sql"] = state["usage"].get("schema_sql", 0) + 1
            return
        _charge_sql(state, attempt)


def task_sql_used(state: dict, task_id: str) -> int:
    """Count physical executions across attempts and replacement history for one task."""
    task = state["tasks"][task_id]
    return task.get("sql_used", sum(a.get("sql_count", 0) for a in state.get("attempts", {}).values()
                                     if a.get("task_id") == task_id))


def task_sql_exhausted(state: dict, task_id: str) -> bool:
    """A local SQL limit never changes other tasks or the analysis phase."""
    return (state.get("sql_budget_scope") == "task"
            and task_sql_used(state, task_id) >= state["limits"].get("max_sql", float("inf")))


def _charge_sql(state: dict, attempt: dict | None) -> None:
    task_id = (attempt or {}).get("task_id")
    if state.get("sql_budget_scope") == "task":
        if task_id and task_id in state["tasks"]:
            if task_sql_exhausted(state, task_id):
                raise BudgetExceeded("task_sql_exhausted")
            task = state["tasks"][task_id]
            task["sql_used"] = task_sql_used(state, task_id) + 1
            if task_sql_exhausted(state, task_id):
                task["exploration_stopped"] = True
                task["exploration_stop_reason"] = "task_sql_exhausted"
    elif state["usage"]["sql"] >= state["limits"].get("max_sql", float("inf")):
        raise BudgetExceeded("sql_exhausted")
    state["usage"]["sql"] += 1
    if attempt is not None:
        attempt["sql_count"] += 1


def reserve_query(analysis_id: str, attempt_id: str, task_id: str, lease: str) -> None:
    """Atomically charge a business query proposal once, including rejected/retried SQL."""
    with task_store.mutate(analysis_id) as state:
        active(state, task_id, lease)
        if state.get("phase") == "closing":
            raise BudgetExceeded("analysis_closing")
        attempt = state["attempts"][attempt_id]
        if attempt.get("query_reserved"):
            return
        if task_sql_exhausted(state, task_id):
            raise BudgetExceeded("task_sql_exhausted")
        used = state["usage"].get("query_attempts", 0)
        limit = state["limits"].get("max_query_attempts")
        if limit is not None and used >= limit:
            raise BudgetExceeded("query_attempts_exhausted")
        state["usage"]["query_attempts"] = used + 1
        attempt["query_reserved"] = True
        event(state, "fetch", "query_proposed", task_id, query_attempts=used + 1)


@contextmanager
def action_scope(analysis_id: str, attempt_id: str) -> Iterator[None]:
    """Attach a reservation to actual SQL invocations without global flags."""
    token = _current_action.set((analysis_id, attempt_id))
    try:
        from dataswarm.knowledge.engine.access.sql_accounting import admission_scope

        with admission_scope(consume_sql):
            yield
    finally:
        _current_action.reset(token)


def settle(analysis_id: str, attempt_id: str, response: dict, actual_tokens: int | None = None) -> None:
    """Finish an attempt; unknown usage retains its conservative reservation."""
    with task_store.mutate(analysis_id) as state:
        attempt = state["attempts"][attempt_id]
        if attempt["status"] != "running":
            return
        if actual_tokens is not None:
            actual_tokens = max(actual_tokens, 0)
            state["usage"]["model_tokens"] += actual_tokens - attempt["reserved_tokens"]
        # Context is already durable in state.context/task.context. Attempts
        # retain pointers instead of serializing a second full material pack.
        if response.get("packs") is not None:
            stored = {"context_ref": "context" if not attempt["task_id"] else f"tasks.{attempt['task_id']}.context"}
        elif response.get("materials") is not None:
            stored = {k: v for k, v in response.items() if k != "materials"}
            stored["context_ref"] = f"tasks.{attempt['task_id']}.context"
        else:
            stored = response
        attempt.update(status="completed", response=stored)
        if response.get("model_usage") is not None:
            event(state, "fetch", "model_request_usage", attempt["task_id"],
                  attempt_id=attempt_id, **response["model_usage"])


def replay_response(analysis_id: str, record: dict) -> dict:
    response = record.get("response") or {"status": "in_progress"}
    ref = response.get("context_ref")
    if not ref:
        return response
    state = task_store.get(analysis_id)
    if ref == "context":
        return state.get("context") or response
    task = state["tasks"][record["task_id"]]
    if "task" in response:
        from .contracts import TaskSpec
        from .fetch_service import merged_materials, relevant_public_context

        context = task.get("context")
        materials = (merged_materials(context, relevant_public_context(state, TaskSpec.model_validate(task["spec"])))
                     if context is not None else context)
        return {**response, "materials": materials}
    return task.get("context") or response


def model_ticket(analysis_id: str, *, request_id: str, input_digest: str, input_tokens: int,
                 max_output_tokens: int, delivery: bool = False) -> str:
    """Reserve a trusted host estimate once, binding the request ID to the input and limits."""
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,154}", request_id):
        raise ValueError("invalid model request_id")
    if not isinstance(input_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", input_digest):
        raise ValueError("invalid model input_digest")
    if any(type(v) is not int or not 0 < v <= 2**31 - 1 for v in (input_tokens, max_output_tokens)):
        raise ValueError("invalid model token estimate")
    ticket = "model-" + request_id
    reserve(analysis_id, ticket, model_tokens=input_tokens + max_output_tokens, delivery=delivery,
            payload={"model_input": input_digest, "input_tokens": input_tokens, "max_output_tokens": max_output_tokens})
    return ticket
