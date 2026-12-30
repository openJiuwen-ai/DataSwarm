# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fresh analysis protocol actions; no legacy manifest or SQL-spec generation adapters."""
from __future__ import annotations

from . import fetch_service, task_store, trace_view
from . import lifecycle


def worker_unavailable() -> dict:
    """An unavailable host cannot delegate model execution to the data service."""
    return {"ok": False, "reason": "analysis_worker_unavailable", "status": "blocked",
            "next_action": "取数需要宿主的分析取数插件。保留现有计划和证据，恢复插件后用dispatch派发计划或fetch-run续跑。"}


def handle(action: str, body: dict, *, prepare_report: bool = True, plugin: bool = False,
           plugin_jobs: list[dict] | None = None) -> dict:
    """Dispatch an action; a trusted session rail may supply a prepared report.

    prepare_report is internal and is never accepted in the HTTP/tool payload.
    Rendering and delivery retain their own evidence integrity checks.
    """
    if action == "review-core" and isinstance(body, dict) and {"task_ids", "answer"} & body.keys():
        body = dict(body)
        review = dict(body.get("core_review") or {})
        for key in ("task_ids", "answer"):
            if key in body:
                if key in review and review[key] != body[key]:
                    raise ValueError(f"review-core conflicting {key}; keep one core_review value")
                review[key] = body.pop(key)
        body["core_review"] = review
    allowed = {
        "start": {"question_raw", "limits", "session_id", "analysis_effort"},
        "context": {"analysis_id", "attempt_id", "source_ids"},
        "submit-plan": {"analysis_id", "intent", "tasks", "assumptions", "summary", "perspectives", "data_products", "current_answer"},
        "dispatch": {"analysis_id", "include_optional", "current_answer"}, "status": {"analysis_id"},
        "review-core": {"analysis_id", "core_review"},
        "compute-results": {"analysis_id", "attempt_id", "proposal"},
        "read-results": {"analysis_id", "read_requests"},
        "fetch-prepare": {"analysis_id", "attempt_id", "task_id", "lease"},
        "fetch-step": {"analysis_id", "attempt_id", "task_id", "lease", "proposal", "compile"},
        "fetch-run": {"analysis_id", "task_id", "lease"},
        "finish": {"analysis_id", "summary", "report_spec"},
    }
    if action not in allowed or not isinstance(body, dict):
        raise ValueError("unknown analysis action or invalid payload")
    if set(body) - allowed[action]:
        raise ValueError("unsupported action fields: " + ", ".join(sorted(set(body) - allowed[action]))
                         + f"; {action} accepts only: " + ", ".join(sorted(allowed[action]))
                         + ("; 服务自动选择就绪任务，无需提交任务列表" if action == "dispatch" else ""))
    required = {
        "start": {"question_raw"}, "context": {"analysis_id", "attempt_id"},
        "review-core": {"analysis_id", "core_review"},
        "compute-results": {"analysis_id", "attempt_id", "proposal"},
        "read-results": {"analysis_id", "read_requests"},
        "submit-plan": {"analysis_id", "tasks"}, "dispatch": {"analysis_id"}, "status": {"analysis_id"},
        "fetch-prepare": {"analysis_id", "attempt_id", "task_id", "lease"},
        "fetch-step": {"analysis_id", "attempt_id", "task_id", "lease"},
        "fetch-run": {"analysis_id", "task_id", "lease"}, "finish": {"analysis_id"},
    }
    if required[action] - set(body):
        missing = sorted(required[action] - set(body))
        hint = ""
        if "attempt_id" in missing:
            hint = ("；attempt_id 由调用方为本次输入指定唯一ID；重传同一输入沿用，修改输入换新ID"
                    if action in {"context", "compute-results"} else
                    "；attempt_id 由 dispatch 或 fetch-prepare 返回，直接用返回值，不要自造")
        raise ValueError("missing action fields: " + ", ".join(missing) + hint)
    if action == "fetch-step" and not body.get("compile") and "proposal" not in body:
        raise ValueError("fetch-step requires proposal or compile=true")
    if action == "fetch-step" and body.get("compile") and "proposal" in body:
        raise ValueError("fetch-step accepts compile or proposal, not both")
    from ..common import workspace_context
    from ..release import context as release_context

    release_id = ""
    if action != "start":
        try:
            release_id = str(task_store.get(str(body["analysis_id"])).get("release_id") or "")
        except workspace_context.WorkspaceContextError:
            release_id = ""
    with release_context.pinned(release_id):
        return _run_action(action, body, prepare_report=prepare_report, plugin=plugin, plugin_jobs=plugin_jobs)


def _run_action(action: str, body: dict, *, prepare_report: bool = True, plugin: bool = False,
                plugin_jobs: list[dict] | None = None) -> dict:
    """Execute one validated analysis action inside its pinned Release context."""
    if action in {"submit-plan", "dispatch", "context", "fetch-prepare", "review-core"}:
        state = lifecycle.refresh(body["analysis_id"])
        if state.get("phase") == "closing":
            result = lifecycle.checkpoint(state)
            return {**result, "tasks": []} if action == "dispatch" else result
    actions = {
        "start": fetch_service.start, "context": fetch_service.context,
        "submit-plan": fetch_service.submit_plan, "dispatch": fetch_service.dispatch,
        "fetch-prepare": fetch_service.prepare, "fetch-step": fetch_service.step,
        "finish": fetch_service.finish,
    }
    if action == "status":
        return trace_view.detail(task_store.get(body["analysis_id"]))
    if action == "review-core":
        from .planning_stage import review as review_core

        return review_core(body)
    if action == "compute-results":
        from .parent_compute import execute

        return execute(body)
    if action == "read-results":
        from .result_reader import execute

        return execute(body)
    if action == "fetch-run":
        if plugin_jobs is None:
            return worker_unavailable()
        from .worker_grants import resume

        return resume(body, plugin_jobs)
    if action == "dispatch":
        return fetch_service.dispatch(body, include_optional=body.get("include_optional", False), plugin=plugin)
    if action not in actions:
        raise ValueError("unknown analysis action")
    if action == "finish" and body.get("report_spec") and prepare_report:
        from .report_recovery import prepare

        prepared = prepare(body["analysis_id"], body["report_spec"])
        if not prepared["ok"]:
            return prepared
        body = {**body, "report_spec": prepared["spec"]}
    return actions[action](body)
