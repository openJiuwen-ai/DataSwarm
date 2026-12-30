# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted session operations, owned and executed inside the knowledge service."""
from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from pathlib import Path

from ..engine.analysis import behavior_policy, evidence, fetch_service, lifecycle, task_store, worker_grants
from ..engine.analysis import budget_service as budget
from ..engine.analysis.handoff import runtime_status, task_summary
from ..engine.analysis.session_runtime import AnalysisSession
from ..engine.common import workspace_context

_SESSIONS: dict[tuple[str, str], AnalysisSession] = {}
_LOCK = threading.Lock()


def _session(session_id: str, workspace_id: str) -> AnalysisSession:
    with _LOCK:
        key = (workspace_id, session_id)
        if key not in _SESSIONS:
            owner = AnalysisSession(session_id, workspace_id)
            _SESSIONS[key] = owner
        return _SESSIONS[key]


def _owned(analysis_id: str, session_id: str) -> dict:
    state = task_store.get(analysis_id)
    if state.get("session_id") != session_id:
        raise PermissionError("analysis does not belong to this session")
    return state


def _state_view(state: dict) -> dict:
    """Only the chat adapter's control facts, never the full persisted ledger."""
    view = {key: state.get(key) for key in ("status", "phase", "report", "usage", "behavior_policy_version")}
    view["tasks"] = {key: {field: task.get(field) for field in ("status", "needs_revision", "completion")}
                     for key, task in state["tasks"].items()}
    return view


def _mark_sent(analysis_id: str, paths: list[str]) -> None:
    report = fetch_service.check_delivery_versions(analysis_id)
    expected = [report[key] for key in ("html_path", "md_path") if report.get(key)]
    if report.get("validation") != "passed" or not expected or {
            str(Path(path).resolve()) for path in paths} != {str(Path(path).resolve()) for path in expected}:
        raise ValueError("delivery confirmation must match the validated report files")
    with task_store.mutate(analysis_id) as state:
        if state["report"].get("delivery_status") != "sent":
            state["report"].update(delivery_status="sent", delivered_paths=expected)
            budget.event(state, "delivery", "file_sent", paths=expected)


def handle(body: dict) -> dict:
    """Execute a host operation with explicit session ownership.

    This is the engine-side entry of the host-only analysis operations. Callers reach it through the
    formal ``/v1`` interface, which already checked the loopback origin and the instance token and
    installed the workspace context; in-process callers may call it directly.
    """
    operation = str(body.get("operation") or "")
    session_id = str(body.get("session_id") or "").strip()
    if not session_id or len(session_id) > 256:
        raise ValueError("session_id is required")
    context = workspace_context.resolve(str(body.get("workspace_id") or "") or None)
    token = workspace_context.set_current(context.workspace_id or None)
    try:
        from ..engine.release import context as release_context

        aid_hint = str(body.get("analysis_id") or "")
        release_id = ""
        if aid_hint:
            try:
                release_id = str(task_store.get(aid_hint).get("release_id") or "")
            except (KeyError, ValueError):
                release_id = ""
        with release_context.pinned(release_id):
            owner = _session(session_id, context.workspace_id)
            if operation == "worker-step":
                # Long business queries must not serialize unrelated workers behind the parent lock.
                from ..engine.analysis.plugin_worker import step

                aid = str(body["analysis_id"])
                _owned(aid, session_id)
                return step(aid, body["grant_id"], body["proposal"])
            with owner.operation_lock:
                return _handle(owner, operation, body)
    finally:
        workspace_context.reset(token)


def _ensure_product_session(session_id: str, forked_from: str = "") -> None:
    """Create the product-session row on host begin and bind a Release once.

    A fork inherits the original pin (including a live session). A new task takes
    the active selection. An unbound selection must fail, never silently switch.
    """
    from ..engine.release import store as release_store
    from ..engine.sessions import service as session_service

    if session_service.get_session(session_id) is not None:
        return
    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    release_id, inherited = _inherited_binding(forked_from)
    if not inherited:
        active = release_store.get_active(workspace_id)
        release_id = str(active["release_id"]) if active else None
    session_service.bind_session(session_id, release_id=release_id)


def _inherited_binding(forked_from: str) -> tuple[str | None, bool]:
    """Return the binding a fork takes over from its source session, and whether there is one.

    An unbound source yields ``(None, True)``: the fork stays unbound. ``False`` means
    there is nothing to take over — no source, a source without a product session, not
    a temporarily unbound Release (which must fail closed) — and the caller falls back to the
    workspace's active Release.
    """
    source_id = str(forked_from or "").strip()
    if not source_id:
        return None, False
    from ..engine.sessions import service as session_service

    source = session_service.get_session(source_id)
    if source is None:
        return None, False
    release_id = str(source.get("release_id") or "")
    if not release_id:
        return None, True
    return release_id, True


def _jobs(aid: str, grants: list[dict]) -> list[dict]:
    from ..engine.analysis.plugin_worker import prepare

    jobs = []
    for grant in grants:
        try:
            jobs.append(prepare(aid, grant))
        except (ValueError, RuntimeError, OSError) as exc:
            with task_store.mutate(aid) as state:
                budget.event(state, "fetch", "prepare_failed", grant["task_id"], error=type(exc).__name__)
            jobs.append({"id": grant["id"], "task_id": grant["task_id"], "done": True})
    return jobs


def _collect(owner: AnalysisSession, receipts: list[dict], *, cancelled: bool) -> dict:
    aid = owner.analysis_id
    with task_store.mutate(aid) as state:
        fresh = any("settled" not in state.get("worker_grants", {}).get(r["id"], {}) for r in receipts)
        completed = [worker_grants.settle(state, item) for item in receipts]
    state = lifecycle.refresh(aid)
    jobs = []
    if (fresh and not cancelled and state["phase"] == "exploring"
            and all(r["status"] == "completed" for r in completed)
            and any(t["status"] == "planned" or (t["status"] == "cancelled" and
                    (t.get("last_error") or {}).get("reason") == "dependency_failed") for t in state["tasks"].values())):
        ready = fetch_service.dispatch({"analysis_id": aid}, plugin=True)
        jobs = _jobs(aid, [item["grant"] for item in ready["tasks"]])
        state = task_store.get(aid)
    result = owner.worker_feedback(state, {"fetch_results": completed, "pending_task_ids": worker_grants.pending(state)})
    return {"jobs": jobs, "receipt": result, "closing": state["phase"] == "closing"}


def _handle(owner: AnalysisSession, operation: str, body: dict) -> dict:
    aid = str(body.get("analysis_id") or "")
    if aid:
        _owned(aid, owner.session_id)
        if owner.analysis_id and owner.analysis_id != aid:
            current = task_store.get(owner.analysis_id)
            if current["status"] == "running" or worker_grants.pending(current):
                raise PermissionError("another analysis is active in this session")
        owner.analysis_id = aid
    if operation == "begin":
        _ensure_product_session(owner.session_id, forked_from=str(body.get("forked_from") or ""))
        if owner.analysis_id:
            current = _owned(owner.analysis_id, owner.session_id)
            if current["status"] != "running":
                owner.analysis_id = ""
        if not owner.analysis_id:
            # Reconstruct ownership from persistent state when the service restarted.
            candidates = task_store.list_states(limit=20, owner_session_id=owner.session_id)
            active = [s for s in candidates if s["status"] == "running"]
            if active:
                owner.analysis_id = active[0]["analysis_id"]
        return {"analysis_id": owner.analysis_id}
    if operation == "invoke":
        if not owner.analysis_id and body.get("action") == "start":
            candidates = task_store.list_states(limit=20, owner_session_id=owner.session_id)
            active = [state for state in candidates if state["status"] == "running"]
            if active:
                owner.analysis_id = active[0]["analysis_id"]
        owner.analysis_effort = str(body.get("analysis_effort") or "standard")
        usage = body.get("initial_usage") or {}
        owner._initial_usage = {key: max(0, int(usage.get(key) or 0)) for key in ("model_calls", "model_tokens")}
        owner._analysis_skill_loaded = body.get("skill_loaded") is True
        available = body.get("skill_available") is True
        owner._visible_skills_provider = lambda: {"dw-analysis"} if available else set()
        owner._entry_source_text = str(body.get("source_text") or "")
        payload = body.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        action = str(body.get("action") or "")
        if owner.analysis_id and action in {"finish", "fetch-run", "fetch-prepare", "fetch-step"}:
            from ..engine.analysis.recovery import reclaim_expired

            with task_store.mutate(owner.analysis_id) as current:
                reclaim_expired(current)
            if worker_grants.pending(current):
                if action == "finish":
                    with task_store.mutate(owner.analysis_id) as current:
                        lifecycle.transition(current, "answer_ready")
                return {"receipt": {"pending_task_ids": worker_grants.pending(current), "status": "in_progress",
                                    "next_action": "用fetch-run收取在途任务结果。"}}
        if body.get("plugin") is True and action in {"submit-plan", "dispatch", "fetch-run", "fetch-step"}:
            grants: list[dict] = []
            receipt = asyncio.run(owner.invoke(action, payload, plugin_jobs=grants))
            return {"analysis_id": owner.analysis_id, "receipt": receipt, "jobs": _jobs(owner.analysis_id, grants)}
        receipt = asyncio.run(owner.invoke(action, payload))
        return {"analysis_id": owner.analysis_id, "receipt": receipt, "executor_pid": os.getpid()}
    if not owner.analysis_id:
        raise ValueError("no analysis belongs to this session")
    aid = owner.analysis_id
    state = _owned(aid, owner.session_id)
    if operation == "worker-closing":
        with task_store.mutate(aid) as current:
            lifecycle.transition(current, "answer_ready")
        return {"analysis_id": aid}
    if operation == "worker-results":
        return _collect(owner, body["receipts"], cancelled=body.get("cancelled") is True)
    if operation == "view":
        state = lifecycle.refresh(aid)
        return {"analysis_id": aid, "state": _state_view(state),
                "snapshot": runtime_status(state, pending=bool(worker_grants.pending(state))),
                "recovery": {key: task_summary(task) for key, task in state["tasks"].items()},
                "behavior_policy": behavior_policy.receipt(state) if state.get("behavior_policy_version") else {}}
    if operation == "reserve-model":
        state = lifecycle.refresh(aid)
        delivery = bool(body.get("delivery")) or (
            state.get("phase") == "closing" or state["status"] != "running"
            or state["usage"]["model_calls"] >= state["limits"]["max_model_calls"] - 2
            or state.get("sql_budget_scope") != "task"
            and state["usage"].get("sql", 0) >= state["limits"].get("max_sql", float("inf"))
            or state["usage"].get("query_attempts", 0) >= (state["limits"].get("max_query_attempts") or float("inf"))
            or state["deadline"] - time.time() <= budget.delivery_reserve(state)
            or bool(state["tasks"]) and all(t["status"] in {"succeeded", "qualified", "failed", "cancelled"}
                                           for t in state["tasks"].values()))
        try:
            if "input_text" in body:
                raise ValueError("reserve-model requires a host estimate, not input_text")
            ticket = budget.model_ticket(aid, request_id=body.get("request_id", ""),
                input_digest=body.get("input_digest", ""), input_tokens=body.get("input_tokens", 0),
                max_output_tokens=body.get("max_output_tokens", 0), delivery=delivery)
        except budget.BudgetExceeded as exc:
            with task_store.mutate(aid) as current:
                lifecycle.transition(current, str(exc))
            return {"analysis_id": aid, "closing_snapshot": runtime_status(task_store.get(aid))}
        return {"analysis_id": aid, "ticket": ticket}
    if operation == "settle-model":
        ticket = str(body.get("ticket") or "")
        record = state.get("attempts", {}).get(ticket)
        if not record or not ticket.startswith("model-") or record.get("task_id"):
            raise PermissionError("model ticket is not a parent request in this analysis")
        actual = body.get("actual_tokens")
        if actual is not None and (isinstance(actual, bool) or not isinstance(actual, int) or actual < 0):
            raise ValueError("actual_tokens must be a nonnegative integer")
        budget.settle(aid, ticket, {"status": "model_completed"}, actual)
        return {"analysis_id": aid, "state": _state_view(task_store.get(aid))}
    if operation == "budget-report":
        return {"analysis_id": aid, "report": fetch_service.budget_report(aid, str(body.get("reason") or ""))}
    if operation == "delivery-check":
        return {"analysis_id": aid, "report": fetch_service.check_delivery_versions(aid)}
    if operation == "delivery-complete":
        _mark_sent(aid, body.get("paths") or [])
        return {"analysis_id": aid}
    if operation == "delivery-result":
        report = state.get("report") or {}
        expected = [report[key] for key in ("html_path", "md_path") if report.get(key)]
        supplied = re.sub(r"[\\/]+", "/", str(body.get("arguments") or {}))
        sent = re.search(r"成功发送\s*(\d+)\s*个文件", str(body.get("result") or ""))
        if expected and sent and int(sent.group(1)) >= len(expected) and all(
                re.sub(r"[\\/]+", "/", path) in supplied for path in expected):
            _mark_sent(aid, expected)
        return {"analysis_id": aid}
    if operation == "current-answer":
        answer = state.get("current_answer")
        if answer and set(answer["evidence_refs"]) <= set(evidence.available(state)):
            return {"analysis_id": aid, "summary": answer["summary"]}
        return {"analysis_id": aid, "summary": ""}
    raise ValueError("unknown internal analysis operation")
