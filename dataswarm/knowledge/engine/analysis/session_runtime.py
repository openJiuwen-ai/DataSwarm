# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Service-owned chat analysis: orchestration, task grants and persisted budgets."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import logging
import threading
from pathlib import Path
from typing import Callable

from . import budget_service as budget, fetch_service, runtime_api, task_store
from .entry import EntryRejected, validate_analysis_entry
from ..common import workspace_context
from ..common.paths import get_user_workspace_dir
from ..common.json_arguments import repair_json_arguments

logger = logging.getLogger(__name__)
_REPORT_SPEC_ONLY_FIELDS = ("title", "subtitle", "period", "kpis", "sections", "insights", "actions", "limitations")


class AnalysisSession:
    """An analysis execution owner independent of the chat rail's lifetime."""

    def __init__(self, session_id: str, workspace_id: str = "", analysis_effort: str = "standard"):
        self.session_id = session_id
        self.workspace_id = workspace_id
        self.analysis_effort = analysis_effort
        self.operation_lock = threading.Lock()
        self.analysis_id = ""
        self._initial_usage = {"model_calls": 0, "model_tokens": 0}
        self._analysis_skill_loaded = False
        self._visible_skills_provider: Callable[[], set[str]] | None = None
        self._entry_source_text = ""

    @contextmanager
    def _data_workspace_scope(self):
        token = workspace_context.set_current(self.workspace_id or None)
        try:
            yield
        finally:
            workspace_context.reset(token)

    def _visible_skills(self) -> set[str]:
        return set(self._visible_skills_provider()) if self._visible_skills_provider else set()

    async def invoke(self, action: str, payload: dict, task_id: str | None = None, *,
                     plugin_jobs: list | None = None) -> dict:
        # Admission must happen before workspace resolution or any lifecycle write.
        if task_id:
            if action not in {"fetch-prepare", "fetch-step", "fetch-run"} or payload.get("task_id", task_id) != task_id:
                return {"ok": False, "error": "ValueError", "detail": "task_id仅用于取数且必须与payload.task_id一致"}
            payload = {**payload, "task_id": task_id}
        try:
            if action == "start":
                if not self._analysis_skill_loaded:
                    raise EntryRejected("ENTRY_CAPABILITY_UNSUPPORTED", "先成功加载 dw-analysis 技能再启动分析")
                if self._visible_skills_provider is not None and "dw-analysis" not in self._visible_skills():
                    raise EntryRejected("ENTRY_CAPABILITY_UNSUPPORTED", "当前无权使用 dw-analysis")
                if self.analysis_id:
                    raise EntryRejected("ENTRY_ALREADY_RUNNING", "继续当前分析，不要重新 start 重置预算")
                validate_analysis_entry(payload.get("entry_decision"), payload.get("question_raw"),
                                        source_text=self._entry_source_text)
            elif "entry_decision" in payload:
                raise EntryRejected("ENTRY_DECISION_INVALID", "entry_decision 仅用于 start")
        except EntryRejected as exc:
            return {"ok": False, "reason": exc.reason, "detail": str(exc)}


        def run():
            with self._data_workspace_scope():
                from ..release import context as release_context

                release_id = ""
                if action != "start" and self.analysis_id:
                    try:
                        release_id = str(task_store.get(self.analysis_id).get("release_id") or "")
                    except (KeyError, ValueError, workspace_context.WorkspaceContextError):
                        release_id = ""
                with release_context.pinned(release_id):
                    body = dict(payload)
                    if {"plugin", "plugin_jobs", "grant_id"} & body.keys():
                        raise ValueError("worker delegation is controlled by the host")
                    # Tool schema unions may populate unused optional properties with null.
                    body = {key: value for key, value in body.items() if value is not None}
                    body = {key: value for key, value in body.items() if value not in ("", {}, [])}
                    if action != "finish" and body.get("summary") == "":
                        body.pop("summary", None)
                    if action == "start":
                        if "limits" in body or "analysis_effort" in body:
                            raise ValueError("分析强度由用户会话选择，不能由模型自行覆盖预算")
                        body.pop("entry_decision", None)
                        body["session_id"] = self.session_id
                        body["analysis_effort"] = self.analysis_effort
                    else:
                        if not self.analysis_id or body.get("analysis_id", self.analysis_id) != self.analysis_id:
                            raise PermissionError("分析不属于当前运行会话")
                        body["analysis_id"] = self.analysis_id
                    if action == "dispatch" and plugin_jobs is None:
                        return runtime_api.worker_unavailable()
                    if action in {"fetch-prepare", "fetch-step", "fetch-run"}:
                        # The rail already owns this session and analysis. Resolve
                        # its current lease server-side; model echoes are optional,
                        # while an explicitly supplied wrong lease stays rejected.
                        from dataswarm.knowledge.engine.analysis.recovery import reclaim_expired

                        with task_store.mutate(self.analysis_id) as current:
                            reclaim_expired(current)
                        state = task_store.get(self.analysis_id)
                        active = {key: task for key, task in state["tasks"].items()
                                  if task["status"] in {"running", "repairing", "interrupted"}}
                        if (action == "fetch-run" and not active and not body.get("task_id") and state["tasks"]
                                and not any(t["status"] == "planned" for t in state["tasks"].values())):
                            from dataswarm.knowledge.engine.analysis.handoff import parent_feedback
                            from dataswarm.knowledge.engine.analysis.behavior_policy import decision_hint

                            return {"ok": True, "status": "completed", "pending_task_ids": [],
                                    "feedback": parent_feedback(state),
                                    "next_action": ("没有在途任务，不再fetch-run。" + decision_hint(state)
                                        if state.get("behavior_policy_version") else
                                        "没有在途任务；综合已有业务结论并finish，不再fetch-run。")}
                        if not body.get("task_id") and len(active) == 1:
                            body["task_id"] = next(iter(active))
                        task = active.get(body.get("task_id"))
                        completed_task = state["tasks"].get(body.get("task_id"))
                        if task is None and not body.get("lease") and completed_task is not None:
                            from dataswarm.knowledge.engine.analysis.evidence import usable

                            if completed_task.get("completion") and completed_task["status"] in {"succeeded", "qualified"}:
                                return {"ok": True, "status": "completed", "result": completed_task["result"],
                                        "results": completed_task.get("results", []),
                                        "completion": completed_task["completion"],
                                        **({"findings": completed_task.get("findings", [])}
                                           if completed_task["completion"]["status"] == "partial" else {}),
                                        "acceptance_result": completed_task.get("acceptance_result"),
                                        "needs_parent_decision": completed_task["completion"]["status"] == "partial",
                                        "next_action": "该任务已提交完整或部分结论，不重启子任务；主管审阅缺口后决定补充探索或交付。"}
                            if usable(completed_task):
                                return {"ok": True, "status": "completed", "result": completed_task["result"],
                                        "next_action": "该任务已有合格结果，不再重复执行；按当前状态继续其他任务或finish"}
                        if task is not None and not body.get("lease"):
                            body["lease"] = task["lease"]
                        elif not body.get("lease"):
                            raise ValueError(
                                f"指定任务尚未运行或已结束；active_task_ids={list(active)}。"
                                "按当前状态对活动task_id调用fetch-run继续隔离执行；planned任务先dispatch，完成后finish；不要编造lease"
                            )
                    spec_path = body.pop("report_spec_path", None)
                    if spec_path and (action != "finish" or body.get("report_spec") is not None):
                        raise ValueError("report_spec_path仅用于finish，与report_spec二选一")
                    if spec_path:
                        folder = Path(get_user_workspace_dir()) / "artifact" / "analysis" / self.analysis_id
                        path = Path(spec_path).resolve()
                        if not path.is_relative_to(folder.resolve()) or path.suffix.lower() != ".json":
                            raise ValueError(f"report_spec_path必须为本分析目录内JSON: {folder}")
                        if path.stat().st_size > 2 * 1024 * 1024:
                            raise ValueError("report_spec_path超过2MiB")
                        text = path.read_text(encoding="utf-8-sig")
                        repaired, parse_error = repair_json_arguments(text)
                        if repaired is not None:
                            logger.warning("[AnalysisSession] repaired malformed report_spec_path JSON; path=%s error=%s",
                                           path, parse_error)
                            text = repaired
                        body["report_spec"] = json.loads(text)
                        if not isinstance(body["report_spec"], dict):
                            raise ValueError("report_spec必须为JSON对象")
                    report_spec = body.pop("report_spec", None)
                    if report_spec is not None and action != "finish":
                        raise ValueError("report_spec is supported only on finish")
                    if action == "finish" and isinstance(report_spec, dict):
                        # 模型提前闭合 report_spec 时，报告字段会落到 payload 顶层；归位到 report_spec，只记 warning。
                        stray = [key for key in _REPORT_SPEC_ONLY_FIELDS if key in body and key not in report_spec]
                        if stray:
                            logger.warning("[AnalysisSession] moved misplaced report fields into report_spec: %s", stray)
                            for key in stray:
                                report_spec[key] = body.pop(key)
                    if action == "finish" and report_spec is not None:
                        from dataswarm.knowledge.engine.analysis.evidence import refresh
                        from dataswarm.knowledge.engine.analysis.report_recovery import prepare

                        refresh(self.analysis_id)
                        prepared = prepare(self.analysis_id, report_spec)
                        if not prepared["ok"]:
                            return prepared
                        report_spec, gate = prepared["spec"], prepared["gate"]
                        report_spec["status"] = gate["status"]
                        body["report_spec"] = report_spec
                    if action == "finish" and report_spec is not None:
                        result = runtime_api.handle(action, body, prepare_report=False)
                    elif action == "fetch-run" and plugin_jobs is not None:
                        return runtime_api.handle(action, body, plugin_jobs=plugin_jobs)
                    elif action == "dispatch" and plugin_jobs is not None:
                        result = runtime_api.handle(action, body, plugin=True)
                    else:
                        result = runtime_api.handle(action, body)
                    if result.get("phase") == "closing":
                        return result
                    if action == "submit-plan":
                        from dataswarm.knowledge.engine.analysis.contracts import TaskBrief

                        result["tasks"] = [{key: value for key, value in task.items() if key in TaskBrief.model_fields}
                                           for task in result.get("tasks", [])]
                    if action == "status":
                        current = task_store.get(self.analysis_id)
                        result = {"analysis_id": self.analysis_id, "status": current["status"],
                                  "phase": current.get("phase", "exploring"), "closing_reason": current.get("closing_reason", ""),
                                  "planning_stage": current.get("planning_stage", "core"), "core_review": current.get("core_review"),
                                  "tasks": {key: {k: task.get(k) for k in ("spec", "status", "result", "results", "completion")}
                                            for key, task in current["tasks"].items()},
                                  "usage": current["usage"], "report": current.get("report"),
                                  "perspectives": current.get("perspectives", {})}
                        if not current["tasks"]:
                            if current.get("context") is None:
                                result["next_action"] = "公共召回尚未成功；调用context并提供新的attempt_id重试，成功后再submit-plan"
                            else:
                                result["next_action"] = "公共召回已完成；首次submit-plan一并提交intent和计划，保存后不可修改。"
                                result["context"] = fetch_service.model_materials(current["context"])
                    if action == "start":
                        self.analysis_id = result["analysis_id"]
                        with task_store.mutate(self.analysis_id) as current:
                            current["usage"].update(self._initial_usage)
                            budget.event(current, "request", "model_usage", **self._initial_usage)
                        from ..release import context as release_context

                        with release_context.pinned(str(result.get("release_id") or "")):
                            try:
                                result["context"] = fetch_service.model_materials(fetch_service.context({
                                    "analysis_id": self.analysis_id, "attempt_id": "public-initial"}))
                                # The start receipt already carries these immutable
                                # rules; do not duplicate them in its nested context.
                                for key in ("analysis_effort", "behavior_policy_version", "behavior_policy"):
                                    result["context"].pop(key, None)
                                from dataswarm.knowledge.engine.analysis.handoff import question_anchor

                                result["question_anchor"] = question_anchor(task_store.get(self.analysis_id))
                                if result["context"].get("packs") is not None:
                                    result["next_action"] = "结合公共语义，首次submit-plan一并提交intent与计划；保存后不支持修改意图。"
                                else:
                                    result.update({key: result["context"][key] for key in (
                                        "ok", "reason", "retryable", "status", "phase", "next_action")
                                        if key in result["context"]})
                            except (ValueError, RuntimeError, OSError) as exc:
                                result.update(ok=False, reason="retrieval_failed", detail=str(exc),
                                              next_action="context: use a new attempt_id to retry public retrieval")
                    elif action == "context":
                        result = fetch_service.model_materials(result)
                        if result.get("packs") is not None:
                            from dataswarm.knowledge.engine.analysis.handoff import question_anchor

                            result["question_anchor"] = question_anchor(task_store.get(self.analysis_id))
                    elif action in {"submit-plan", "dispatch"} or (
                            action == "fetch-step" and plugin_jobs is not None and result.get("status") == "completed"):
                        if plugin_jobs is None:
                            return {**result, **runtime_api.worker_unavailable(), "plan_saved": True}
                        ready = result if action == "dispatch" else fetch_service.dispatch(
                            {"analysis_id": self.analysis_id}, plugin=True)
                        plugin_jobs.extend(item["grant"] for item in ready.get("tasks", []))
                        if action == "dispatch":
                            result["tasks"] = [item["task"] for item in ready["tasks"]]
                        result["goal_coverage"] = {f"g{i+1}": {"goal": g, "task_ids": [k for k,t in
                            task_store.get(self.analysis_id)["tasks"].items() if f"g{i+1}" in t["spec"]["goal_ids"]]}
                            for i,g in enumerate(task_store.get(self.analysis_id)["intent"]["goals"])}
                    elif action == "fetch-prepare" and result.get("materials"):
                        result["materials"] = fetch_service.model_materials(result["materials"])
                    elif action == "finish" and report_spec is not None:
                        if result.get("status") in {"partial", "failed"}:
                            report_spec["status"] = "partial"
                            report_spec["limitations"] = list(report_spec.get("limitations") or []) + [
                                "尚未完成的目标：" + ", ".join(result.get("missing_goals", []))]
                        result = fetch_service.render_report(self.analysis_id, report_spec)
                    return result
        try:
            from dataswarm.knowledge.engine.analysis.handoff import model_feedback, parent_report_feedback

            receipt = await asyncio.to_thread(run)
            if action == "finish":
                receipt = parent_report_feedback(receipt)
            return model_feedback(receipt)
        except (ValueError, PermissionError, RuntimeError, OSError) as exc:
            from pydantic import ValidationError
            from dataswarm.knowledge.engine.common.validation_feedback import json_error, validation_errors

            if isinstance(exc, ValidationError):
                return {"ok": False, "reason": "validation", "action": action,
                        "errors": validation_errors(exc, "payload"),
                        "next_action": "仅修正errors列出的字段后重提同一动作；不重做成功查询或整份计划。"}
            if isinstance(exc, json.JSONDecodeError):
                return {"ok": False, "reason": "invalid_json", "action": action,
                        "errors": [json_error(exc, "report_spec_path")],
                        "next_action": "按line/column修正报告JSON文件，保留其他内容，再finish；不重新取数。"}
            if action == "submit-plan" and isinstance(exc, ValueError) and not isinstance(exc, (PermissionError, budget.BudgetExceeded)):
                errors = getattr(exc, "errors", None)
                return {"ok": False, "status": "revise_plan", "committed": False,
                        "errors": errors if isinstance(errors, list) else [{"path": "plan", "message": str(exc)}],
                        "next_action": "修正草案后submit-plan重提；本次未创建任务或消耗执行轮次"}
            return {"ok": False, "error": type(exc).__name__, "action": action, "detail": str(exc),
                    "next_action": "根据detail修正当前动作的具体参数；保留已成功任务和证据，不能猜造对象或重新开始分析。"}


    @staticmethod
    def worker_feedback(state: dict, result: dict) -> dict:
        """Publish the bounded parent receipt for returned workers."""
        from .effort import resources
        from .evidence import results as task_results
        from .handoff import parent_task_feedback

        for entry in result["fetch_results"]:
            if not entry.get("results"):
                saved = task_results(state["tasks"][entry["task_id"]])
                if saved:
                    entry["results"] = saved
        result["fetch_results"] = [parent_task_feedback(state, entry) for entry in result["fetch_results"]]
        result["resources"] = resources(state)
        result["planning_stage"] = state.get("planning_stage", "core")
        result["core_review"] = state.get("core_review")
        result["next_action"] = (
            "全局收尾：仅整理现有成果，未返回任务fetch-run等待，不得新查询或重规划；再finish报告。"
            if state.get("phase") == "closing" else
            "先综合已返回任务的答案与证据；尚有pending_task_ids时fetch-run收取结果，不重复启动。"
            "已能回答则finish启动其他在途任务收尾；首轮全部必要任务返回后review-core综合，"
            "允许后才规划exploration；必要缺口按回执fills_gap补齐，不因尚有任务或额度继续探索。")
        if state.get("behavior_policy_version") and state.get("phase") != "closing":
            from dataswarm.knowledge.engine.analysis.behavior_policy import decision_hint

            result["next_action"] = ("尚有pending_task_ids时fetch-run收取，不重复启动。" + decision_hint(state))
        from dataswarm.knowledge.engine.analysis.handoff import SNAPSHOT_CHANGED_NEXT_ACTION, snapshot_changed

        if snapshot_changed(state):
            result["next_action"] = SNAPSHOT_CHANGED_NEXT_ACTION
        if result["fetch_results"] or state.get("phase") == "closing":
            from dataswarm.knowledge.engine.analysis.handoff import acceptance_ledger, question_anchor

            result["acceptance_ledger"] = acceptance_ledger(state)
            result["question_anchor"] = question_anchor(state)
        return result
