# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Analysis task lifecycle and bounded fetch actions using existing SQL guards.

The LLM path accepts executable SQL, never a QuerySpec for the metric compiler.
All remote work happens outside the short metadata transaction.
"""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import time
from typing import Any
import uuid

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.common.paths import AGENT_SKILLS_PARTS, get_user_workspace_dir

from . import budget_service as budget, checks, compile_provider, execute, recovery, result_check, service, task_store
from .contracts import AnalysisPerspective, AnalysisRequest, AssumptionDecision, FetchAction, IntentSpec, TaskSpec
from . import effort
from . import lifecycle
from . import behavior_policy


def _release_for_start(session_id: str) -> str:
    """Resolve the Release pinned by a new analysis: the session's binding only.

    A bound session validates and uses its own Release. An unbound session (or one
    without a row — manual starts) runs live on the Working Copy: binding and
    unbound are both terminal, so nothing falls back to the active Release here
    (F_44). Instances running with ``DATASWARM_REQUIRE_RELEASE`` reject unbound
    starts instead of reading live.
    """
    from ..release import context as release_context
    from ..sessions import service as session_service

    workspace_id = workspace_context.current_workspace().workspace_id or "default"
    session = session_service.get_session(session_id) if session_id else None
    if session is not None:
        if session.get("status") == "closed":
            raise session_service.SessionClosedError(session_id)
        if session.get("release_id"):
            release_id = str(session["release_id"])
            release_context.validate(workspace_id, release_id)
            return release_id
    if release_context.require_release():
        raise session_service.SessionUnboundError(
            "本实例已开启 DATASWARM_REQUIRE_RELEASE：会话未固定语义版本不能开始分析；请先发布 Release 或绑定版本")
    return ""


def start(body: dict) -> dict:
    """Register the original request before semantic retrieval and interpretation."""
    if "intent" in body:
        raise ValueError("start仅登记question_raw；公共语义返回后，在首次submit-plan提交intent和计划")
    request = AnalysisRequest.model_validate({"question_raw": body.get("question_raw")})
    effort_name = body.get("analysis_effort") or "standard"
    limits = effort.resolve(effort_name, body.get("limits"))
    # Fail before creating state if the versioned skill resource is unavailable.
    behavior_policy.rules(behavior_policy.VERSION)
    analysis_id = "analysis-" + uuid.uuid4().hex
    session_id = str(body.get("session_id") or "")
    release_id = _release_for_start(session_id)
    state = {
        "analysis_id": analysis_id, "protocol_version": 1,
        "workspace_id": workspace_context.current_workspace().workspace_id or "default",
        "created_at": task_store.now(), "status": "running", "request": request.model_dump(), "intent": None,
        "limits": limits.model_dump(), "deadline": time.time() + limits.wall_seconds,
        "analysis_effort": effort_name, "policy_version": effort.POLICY_VERSION,
        "sql_budget_scope": "task",
        "behavior_policy_version": behavior_policy.VERSION,
        "current_answer": None,
        "phase": "exploring", "closing_reason": "",
        "planning_stage": "core", "core_review": None,
        "usage": {"sql": 0, "schema_sql": 0, "query_attempts": 0, "tools": 0, "model_calls": 0, "model_tokens": 0},
        "increment_batches": 0, "tasks": {}, "assumptions": {}, "events": [], "attempts": {},
        "context": None, "perspectives": {}, "data_products": {}, "report": None, "revision": 0,
        "session_id": session_id, "release_id": release_id,
    }
    budget.event(state, "request", "registered", question=request.question_raw)
    task_store.create(state, session_id)
    return {"analysis_id": analysis_id, "limits": limits.model_dump(), "status": "running",
            "phase": "exploring",
            "sql_budget_scope": "task", "release_id": release_id,
            "analysis_effort": effort_name, "policy_version": effort.POLICY_VERSION,
            "behavior_policy_version": behavior_policy.VERSION, "behavior_policy": behavior_policy.receipt(state)}


def context(body: dict) -> dict:
    """Retrieve public semantic materials before task planning."""
    analysis_id, attempt_id = body["analysis_id"], body["attempt_id"]
    state = lifecycle.refresh(analysis_id)
    if state.get("phase") == "closing":
        return lifecycle.checkpoint(state)
    payload_scope = body.get("source_ids") or []
    terminal = [a.get("response") or {} for a in state.get("attempts", {}).values()
                if not a.get("task_id") and (a.get("response") or {}).get("reason") == "retrieval_failed"
                and (a.get("response") or {}).get("retryable") is False
                and (a.get("response") or {}).get("source_ids", []) == payload_scope]
    if terminal:
        return terminal[-1]
    reserved = budget.reserve(analysis_id, attempt_id, payload=body)
    if reserved["replay"]:
        result = budget.replay_response(analysis_id, reserved)
        if result.get("packs") is not None:
            return {**result, **behavior_policy.selection(state), "behavior_policy": behavior_policy.receipt(state)}
        return result
    try:
        result = _public_context(analysis_id, body)
    except Exception as exc:
        from .transient import is_transient

        retryable = is_transient(exc)
        response = {"ok": False, "reason": "retrieval_failed", "detail": str(exc), "retryable": retryable,
                    "source_ids": payload_scope, "next_action": (
                        "瞬时连接失败，可有限重试context；持续失败保留缺口并结束。" if retryable else
                        "当前输入与环境下无法恢复；停止重复context，不换attempt循环。保留缺口并finish说明失败。")}
        budget.settle(analysis_id, attempt_id, response)
        if not retryable:
            with task_store.mutate(analysis_id) as current:
                lifecycle.transition(current, "retrieval_invalid")
            return response
        raise
    budget.settle(analysis_id, attempt_id, result)
    return result


def _retrieve(question: str, **kwargs) -> dict:
    from .transient import is_transient

    for index in range(2):
        try:
            return service.build_context(question, **kwargs)
        except Exception as exc:
            if index or not is_transient(exc):
                raise
    raise RuntimeError("unreachable retrieval retry")


def _full_task_materials(context: dict) -> dict:
    """Small-catalog fast path: derive task materials from the full public context.

    The ``full_context`` scale gate already proved the whole authorized catalog
    fits the model token budget, so a per-task similarity recall can only
    return a lossy subset of what planning saw. 多源开放探索（2026-11-28 设计）：
    不再按任务源过滤——材料覆盖工作空间全源，目录类 outline 每源封顶 50 个表名
    （超出给计数提示），完整结构经 describe/list_tables 按需获取。
    """
    packs = dict(context.get("packs") or {})
    outline = packs.get("schema_outline") or []
    if outline:
        capped: list[dict] = []
        per_source: dict[str, list[dict]] = {}
        for entry in outline:
            per_source.setdefault(str(entry.get("source_id") or ""), []).append(entry)
        for source_id, entries in per_source.items():
            capped.extend(entries[:_OUTLINE_CAP_PER_SOURCE])
            if len(entries) > _OUTLINE_CAP_PER_SOURCE:
                (packs.setdefault("outline_cap_notes", [])
                 .append({"source_id": source_id, "shown": _OUTLINE_CAP_PER_SOURCE,
                          "total": len(entries),
                          "hint": "目录仅展示前 50 张表；其余表用 probe/list_tables 按需获取"}))
        packs["schema_outline"] = capped
    warnings = list(context.get("warnings") or [])
    warnings.append("full_context路由：任务材料为全量公共语义（多源开放探索，未按源过滤），未执行取数召回")
    return {**context, "packs": packs, "warnings": warnings}


#: 目录 outline 每源封顶表名数（2026-11-28 review 拍板：50）
_OUTLINE_CAP_PER_SOURCE = 50


def _public_context(analysis_id: str, body: dict) -> dict:
    state = task_store.get(analysis_id)
    from .handoff import question_anchor
    from ..datasource import store as source_store

    question = question_anchor(state)["question_raw"]
    result = _retrieve(question, source_ids=body.get("source_ids"))
    result["source_catalog"] = [
        {key: source.get(key) for key in ("source_id", "name", "description", "source_type")}
        for source in source_store.list_sources_readonly(state["workspace_id"]) if source.get("enabled")]
    if not any(result.get("packs", {}).get(k) for k in ("metrics_candidates", "metrics_selected", "schema_tables")):
        _catalog_outline(result, body.get("source_ids"))
    _planning_schema_outline(result, body.get("source_ids"))
    from ..semantic.eligibility import recheck_packs
    from .views import material_views

    rejected = recheck_packs(state["workspace_id"], result.get("packs", {}), source_ids=body.get("source_ids"))
    result.setdefault("warnings", []).extend(
        f"eligibility_rejected:{item['kind']}:{item['id']}:{item['reason']}" for item in rejected)
    result["materials"] = material_views(result.get("packs", {}))
    from ..semantic.workbench import attach_context

    try:
        attach_context(result, body.get("source_ids"))
    except Exception as exc:  # noqa: BLE001 — preserve base retrieval and surface missing modeling context
        result.get("packs", {}).pop("ontology_context", None)
        result.setdefault("warnings", []).append(f"ontology_context_unavailable:{type(exc).__name__}")
    with task_store.mutate(analysis_id) as state:
        budget.active(state)
        state["context"] = result
        budget.event(state, "retrieval", "completed", question=question,
                     route=result.get("route"), context_ref="context")
    return {**result, **behavior_policy.selection(state), "behavior_policy": behavior_policy.receipt(state)}


def _planning_schema_outline(result: dict, source_ids: list[str] | None) -> None:
    """Show bounded physical alternatives before the model commits to a metric binding."""
    from ..metrics import semantic_link

    _refs, snapshots = semantic_link.current_snapshots([])
    recalled = {t.get("source_id") for t in result.get("packs", {}).get("schema_tables", [])}
    relevant_tables = {(item.get("source_id"), item.get("table"))
                       for item in result.get("packs", {}).get("schema_tables", [])}
    allowed = set(source_ids or recalled or snapshots)
    result.setdefault("packs", {})["schema_outline"] = [
        {"source_id": sid, "table": table.name,
         "columns": [c.name for c in table.columns if c.status == "active"][:40]}
        for sid, snapshot in snapshots.items() if sid in allowed
        for table in sorted(snapshot.tables, key=lambda t: (sid, t.name) not in relevant_tables)
        if table.status == "active"
    ][:16]
    service._attach_execution_identities({"packs": {"schema_tables": result["packs"]["schema_outline"]}}, snapshots)
    packs = result["packs"]
    from ..metrics import store as metric_store

    wid = workspace_context.current_workspace().workspace_id
    source_map = semantic_link.resolve_source_map(wid)
    published = metric_store.list_effective_published(wid)
    # No metric fallback injection: a missed recall is the recall verdict.
    # Planners explore by real table columns instead of registry-ordered metrics.
    # Search hits can be ranking summaries. Planning needs the same published
    # definition the compiler uses, including its explicit time dimension.
    by_key = {metric.metric_key: revision for metric, revision in published}
    for key in ("metrics_candidates", "metrics_selected"):
        for candidate in packs.get(key, []):
            resolved_revision = by_key.get(candidate.get("metric_key"))
            if resolved_revision is None or candidate.get("revision_id") not in (None, resolved_revision.revision_id):
                continue
            bindings = metric_store.list_bindings(resolved_revision.revision_id)
            if not any(source_map.get(b.datasource_ref) in allowed for b in bindings):
                continue
            candidate["revision_id"] = resolved_revision.revision_id
            candidate["definition"] = resolved_revision.definition_payload()
            candidate["bindings"] = [{"source_id": source_map.get(b.datasource_ref),
                "source_table": b.source_table, "column_map": b.column_map} for b in bindings
                if source_map.get(b.datasource_ref) in allowed]


def _catalog_outline(result: dict, source_ids: list[str] | None) -> None:
    """A broad business question gets a bounded authorized catalog, never an invented topic."""
    from ..metrics import store as metric_store, semantic_link
    from .field_context import attach
    from .views import material_views

    wid = workspace_context.current_workspace().workspace_id
    _refs, snapshots = semantic_link.current_snapshots([])
    source_map = semantic_link.resolve_source_map(wid)
    metrics: list[dict[str, Any]] = []
    for metric, revision in metric_store.list_effective_published(wid)[:10]:
        bindings = metric_store.list_bindings(revision.revision_id)
        if source_ids and not any(source_map.get(b.datasource_ref) in source_ids for b in bindings):
            continue
        metrics.append({"metric_key": metric.metric_key, "display_name": revision.display_name or metric.name,
            "revision_id": revision.revision_id, "definition": revision.definition_payload(),
            "bindings": [{"source_id": source_map.get(b.datasource_ref), "source_table": b.source_table,
                          "column_map": b.column_map} for b in bindings], "matched_on": ["catalog_outline"]})
    tables: list[dict[str, Any]] = []
    bound_tables = {b["source_table"].split(".")[-1] for m in metrics for b in m["bindings"]}
    for sid, snapshot in snapshots.items():
        if source_ids and sid not in source_ids:
            continue
        for table in sorted(snapshot.tables, key=lambda t: t.name not in bound_tables):
            if table.status == "active" and len(tables) < 8:
                tables.append({"source_id": sid, "snapshot_id": snapshot.snapshot_id, "table_id": table.node_id,
                    "table": table.name, "comment": table.comment, "columns": [
                        {"name": c.name, "type": c.data_type, "comment": c.comment, "node_id": c.node_id}
                        for c in table.columns[:30] if c.status == "active"]})
    result["packs"]["metrics_candidates"] = metrics
    result["packs"]["schema_tables"] = tables
    result["catalog_outline"] = {"reason": "broad_question_without_retrieval_hits", "bounded": True}
    result["materials"] = material_views(result["packs"])
    attach(result)
    service._attach_execution_identities(result, snapshots)


def model_materials(context: dict) -> dict:
    """Compact model projection; full retrieval facts remain in the trace state."""
    from .trace_view import sanitize

    if context.get("ok") is False:
        return sanitize(context)

    packs = context.get("packs", {})
    result = {key: packs.get(key, []) for key in ("metrics_selected", "metrics_candidates", "glossary",
                                                 "knowledge_rules", "knowledge_assets", "schema_outline")}
    if packs.get("ontology_context"):
        result["ontology_context"] = packs["ontology_context"]
    result["schema_tables"] = []
    bound = {b.get("source_table", "").split(".")[-1] for m in result["metrics_candidates"] for b in m.get("bindings", [])}
    tables = packs.get("schema_tables", [])
    # Metric bindings rank tables, but must not hide the other recalled facts
    # needed for cross-table exploration (e.g. payment vs item price).
    # Small-catalog fast path: the scale gate already budgeted the whole
    # structure against the single-request token limit, so the projection must
    # not claw it back — pass every gate-approved table/column through.
    full = context.get("route") == "full_context"
    ranked = sorted(tables, key=lambda t: t.get("table") not in bound)
    chosen = ranked if full else ranked[:8]
    for table in chosen:
        projected = {k: table[k] for k in ("table", "table_id", "source_id", "snapshot_id", "comment", "dataset", "sql_identifier", "sql_dialect", "queryable") if k in table}
        columns = table.get("columns", []) if full else table.get("columns", [])[:30]
        projected["columns"] = [{k: column[k] for k in ("name", "type", "comment", "node_id", "field_context",
                                                       "value_candidates")
                                 if k in column} for column in columns]
        projected["joins"] = table.get("joins", [])
        result["schema_tables"].append(projected)
    serialized = json.dumps(result, ensure_ascii=False, default=str)
    if len(serialized) > 20000:
        # Values can be large, but the model still needs the statistics and
        # sample boundary. No separate tool can recover a stripped profile.
        for table in result["schema_tables"]:
            for column in table["columns"]:
                field = column.get("field_context")
                if field is not None:
                    column["field_context"] = {key: field[key] for key in ("status", "snapshot_id", "profile")
                                               if key in field}
                    column["field_context"]["observed_values_omitted"] = True
        result["field_supplements"] = "画像统计和采样范围已保留；观测值因体量省略，具体缺值可用probe补查"
    if not full and len(json.dumps(result, ensure_ascii=False, default=str)) > 25000:
        bound = {b.get("source_table", "").split(".")[-1] for m in result["metrics_candidates"] for b in m.get("bindings", [])}
        result["schema_outline"] = [
            {"table": table["table"], "source_id": table.get("source_id"),
             "columns": [column["name"] for column in table["columns"]]}
            for table in result["schema_tables"]
        ]
        result["schema_tables"] = sorted(result["schema_tables"], key=lambda t: t["table"] not in bound)[:3]
    policy = {key: context[key] for key in ("analysis_effort", "behavior_policy_version", "behavior_policy")
              if key in context}
    return sanitize({"packs": result, "semantic_versions": context.get("semantic_versions"), **policy,
                     "ambiguities": context.get("ambiguities", []),
                     "warnings": context.get("warnings", []), "route": context.get("route"),
                     # 多源开放探索：可用源清单进 worker 上下文（动作 source_id 的取值域）
                     "execution_environment": context.get("execution_environment"),
                     "source_catalog": context.get("source_catalog")})


def _record_assumptions(state: dict, decisions: list[AssumptionDecision], task_ids: set[str], *, drafts: bool = False) -> None:
    for decision in decisions:
        if not set(decision.affected_tasks) <= task_ids:
            raise ValueError("assumption references an unknown task")
        previous = state["assumptions"].get(decision.decision_id)
        value = decision.model_dump()
        if previous and previous != value:
            affected = set(previous["affected_tasks"]) | set(value["affected_tasks"])
            editable = drafts and all(key not in state["tasks"] or (
                state["tasks"][key]["status"] == "planned" and not state["tasks"][key].get("rounds", 0)
                and not state["tasks"][key].get("execution_started")) for key in affected)
            if not editable:
                raise ValueError(f"assumptions[{decision.decision_id}]: assumption is immutable; "
                                 f"affected_tasks={sorted(affected)}；只为新决策使用新decision_id，保留已有执行历史")
        state["assumptions"][decision.decision_id] = value


def submit_plan(body: dict) -> dict:
    """Validate a detached draft completely; commit atomically only on success."""
    from copy import deepcopy

    original = lifecycle.refresh(body["analysis_id"])
    if original.get("phase") == "closing":
        return lifecycle.checkpoint(original)
    candidate = deepcopy(original)
    candidate.setdefault("current_answer", None)
    if candidate.get("context") is None:
        raise ValueError("retrieve public context before planning")
    if "intent" in body:
        intent = IntentSpec.model_validate(body["intent"]).model_dump()
        if original.get("intent") is not None and intent != original["intent"]:
            raise ValueError("intent已保存，不支持修改；沿用当前意图规划")
        from .handoff import question_anchor

        if intent["question_raw"] != question_anchor(original)["question_raw"]:
            raise ValueError("intent.question_raw必须保留start登记的原问题")
        candidate["intent"] = intent
    if candidate.get("intent") is None:
        raise ValueError("首次submit-plan须结合公共语义提交intent和计划")
    if original.get("intent") is None:
        budget.event(candidate, "intent", "completed", intent=candidate["intent"])
    result = _plan_candidate(candidate, body)
    with task_store.mutate(body["analysis_id"]) as current:
        budget.active(current)
        if current.get("phase") == "closing":
            return lifecycle.checkpoint(current)
        if current.get("revision", 0) != original.get("revision", 0):
            raise ValueError("analysis changed during validation; reload current draft before resubmitting")
        for key in ("intent", "tasks", "assumptions", "perspectives", "data_products", "increment_batches", "events", "current_answer", "core_review", "planning_stage"):
            current[key] = candidate[key]
    return result


def _plan_candidate(state: dict, body: dict) -> dict:
    """Pure state proposal except bounded checks on already owned evidence."""
    from .planning import PlanValidationError, metric_parameters

    _record_answer(state, body)
    state.setdefault("core_review", None)
    state.setdefault("planning_stage", "core")

    tasks: list[TaskSpec] = []
    errors: list[dict] = []
    for index, raw in enumerate(body["tasks"]):
        try:
            task = TaskSpec.model_validate(raw)
            _canonical_metric_parameters(task, state.get("context") or {})
            metric_parameters(task, state.get("context") or {})
            tasks.append(task)
        except ValueError as exc:
            from pydantic import ValidationError
            from dataswarm.knowledge.engine.common.validation_feedback import validation_errors

            issues = validation_errors(exc, f"tasks[{index}]") if isinstance(exc, ValidationError) else [
                {"path": f"tasks[{index}]", "message": str(exc)}]
            errors.extend({**issue, "task_id": raw.get("task_id") if isinstance(raw, dict) else None}
                          for issue in issues)
    if errors:
        raise PlanValidationError(errors)
    decisions = [AssumptionDecision.model_validate(d) for d in body.get("assumptions", [])]
    ids = {task.task_id for task in tasks}
    if len(ids) != len(tasks) or not ids:
        raise ValueError("tasks must be non-empty and have unique identifiers")
    budget.active(state)
    if state["context"] is None:
        raise ValueError("retrieve public context before planning")
    existing = state["tasks"]
    from . import data_products

    data_products.plan(state, body, tasks)
    editing = ids.intersection(existing)
    for tid in editing:
        old = existing[tid]
        if (old["status"] != "planned" or old.get("rounds", 0) or old.get("result")
                or old.get("execution_started") or any(a.get("task_id") == tid and a.get("status") == "running"
                                                      for a in state.get("attempts", {}).values())):
            raise ValueError(f"tasks[{tid}]: task identifiers cannot be reused to reset execution history; "
                             f"status={old['status']}；only unexecuted drafts are editable；"
                             "已完成任务直接复用，活动任务fetch-run续跑；仅真实新业务缺口才新增任务")
    # A plan can evolve before or after evidence arrives. Execution admission,
    # dependencies and shared budgets constrain work, not artificial batches.
    incremental = bool(existing) and bool(ids - editing)
    batch = state["increment_batches"] + int(incremental)
    initial_count = len(existing)
    reused_tasks = {}
    all_ids = ids | set(existing)
    _record_assumptions(state, decisions, all_ids, drafts=True)
    versions = state["context"].get("semantic_versions") or {}
    digests = {t["digest"] for tid, t in existing.items() if tid not in editing}
    goal_ids = {f"g{i + 1}" for i in range(len(state["intent"]["goals"]))}
    perspectives = state.setdefault("perspectives", {})
    proposed = [AnalysisPerspective.model_validate(p) for p in body.get("perspectives", [])]
    if len({p.perspective_id for p in proposed}) != len(proposed):
        raise ValueError("perspective identifiers must be unique")
    for perspective in proposed:
        if not set(perspective.goal_ids) <= goal_ids:
            raise ValueError("perspective references an unknown goal")
        value = perspective.model_dump()
        value["required"] = effort.required(state, value)
        if perspective.perspective_id in perspectives and perspectives[perspective.perspective_id] != value:
            used = [t for t in existing.values() if perspective.perspective_id in t["spec"].get("perspective_ids", [])]
            if any(t.get("rounds", 0) or t.get("execution_started") or t.get("result") for t in used):
                raise ValueError(f"perspectives[{perspective.perspective_id}]: existing executed analysis perspective "
                                 f"cannot be overwritten；已有定义={perspectives[perspective.perspective_id]}；"
                                 "重提计划时省略未变化视角，新业务问题使用新ID")
        perspectives[perspective.perspective_id] = value
    for task in tasks:
        task.required = effort.required(state, task.model_dump())
        from .planning_stage import exploration_ready

        if task.scope == "exploration" and not exploration_ready(state):
            raise ValueError("先review-core综合全部必要任务；current_answer不能代替首轮综合回执")
        if task.required and task.task_id not in existing and state.get("core_review"):
            if task.fills_gap not in state["core_review"]["answer"]["remaining_questions"]:
                raise ValueError("新增core任务必须用fills_gap引用首轮综合的必要缺口；新方向应标exploration")
        if (task.required and task.task_id not in existing and not task.supersedes and not state.get("core_review")
                and any(t.get("rounds", 0) or t.get("execution_started") or t.get("completion") for t in existing.values())):
            raise ValueError("首轮任务已开始执行；新增必要任务前先review-core综合并声明具体缺口")
        goals_by_text = {text: f"g{i + 1}" for i, text in enumerate(state["intent"]["goals"])}
        task.goal_ids = [goals_by_text.get(g, g.lower() if g.lower() in goal_ids else g) for g in task.goal_ids]
        if task.top_n is not None and not task.order_by:
            raise ValueError("top_n必须显式指定order_by，不能截取未排序结果")
        if task.supersedes:
            old = existing.get(task.supersedes)
            if not old or old["status"] != "failed" or old.get("replacement_id"):
                raise ValueError(f"tasks[{task.task_id}].supersedes={task.supersedes}: "
                                 "supersedes只能指向尚未替代的失败任务；"
                                 f"eligible={sorted(key for key, value in existing.items() if value['status'] == 'failed' and not value.get('replacement_id'))}；"
                                 "活动任务fetch-run续跑，已完成任务复用；不伪造替代关系")
            reason = (old.get("last_error") or {}).get("reason")
            if reason in {"authorization", "revocation", "read_only", "budget_exhausted",
                          "deadline_exhausted", "task_rounds_exhausted", "no_progress"}:
                raise ValueError("安全/预算失败不能通过替代任务绕过")
            fixed = ("query_text", "source_id", "selected_metrics", "reference_metrics", "dimensions", "assumption_ids",
                     "time", "filters", "goal_ids", "perspective_ids", "required",
                     "order_by", "top_n", "constraints", "expected_output")
            if any(task.model_dump().get(k) != old["spec"].get(k, [] if k in {
                "order_by", "reference_metrics", "dimensions", "filters", "perspective_ids", "assumption_ids", "constraints"} else None) for k in fixed):
                raise ValueError("替代任务必须保留原口径、目标、期间、过滤、粒度和排序；不同业务需求另行规划，不能抹掉原缺口")
            if task.row_limit < old["spec"].get("row_limit", 500):
                raise ValueError("替代任务不能降低取数行数上限掩盖截断")
            old["replacement_id"] = task.task_id
        # 多源开放探索（2026-11-28 设计）：任务不再声明/校验 source_id——
        # 探索范围恒为工作空间全源，逐条执行经动作 source_id + execute 授权检查约束；
        # 结构型源（不可查询）的拒绁移到执行时刻按实际目标源判定
        for decision in state["assumptions"].values():
            if task.task_id in decision["affected_tasks"] and decision["decision_id"] not in task.assumption_ids:
                task.assumption_ids.append(decision["decision_id"])
        candidates = {m.get("metric_key") for m in
                      state["context"].get("packs", {}).get("metrics_candidates", [])}
        candidates.update(m.get("metric_key") for m in
                          state["context"].get("packs", {}).get("metrics_selected", []))
        if not set(task.selected_metrics + task.reference_metrics) <= candidates:
            unknown = set(task.selected_metrics + task.reference_metrics) - candidates
            raise ValueError(f"metric references must come from recalled definitions; "
                             f"unknown={sorted(unknown)}, available={sorted(k for k in candidates if k)}; "
                             "没有指标时 selected_metrics/reference_metrics 均填 []，按真实表列探索，不虚构指标 key")
        if not set(task.goal_ids) <= goal_ids or not set(task.depends_on) <= all_ids:
            raise ValueError(f"unknown goal or dependency; goal_ids must be {sorted(goal_ids)}, "
                             f"task IDs must be {sorted(all_ids)}")
        if task.task_id in task.depends_on:
            raise ValueError("a task cannot depend on itself")
        if not set(task.perspective_ids) <= set(perspectives):
            raise ValueError(f"tasks[{task.task_id}].perspective_ids: unknown analysis perspective; unknown="
                             f"{sorted(set(task.perspective_ids) - set(perspectives))}，available={sorted(perspectives)}；"
                             "使用已规划ID或声明真正的新问题，不改已有执行视角")
        relevant = []
        for decision_id in task.assumption_ids:
            decision = state["assumptions"].get(decision_id)
            if not decision or task.task_id not in decision["affected_tasks"]:
                raise ValueError(f"task assumption is missing or out of scope: task={task.task_id}, "
                                 f"decision_id={decision_id}, affected_tasks={decision.get('affected_tasks') if decision else []}; "
                                 "assumption_ids只能引用已声明且affected_tasks包含本任务的决策；"
                                 "没有真实歧义填[]，新任务需以新decision_id声明，不能修改已有决策")
            relevant.append(decision)
        digest = task.digest(versions, relevant)
        is_producer = any(p["spec"]["producer_task_id"] == task.task_id
                          for p in state.get("data_products", {}).values())
        if digest in digests and not task.supersedes and task.task_id not in editing and not is_producer:
            same = next(t for t in existing.values() if t["digest"] == digest)
            reused_tasks[task.task_id] = same["spec"]["task_id"]
            same["spec"]["goal_ids"] = sorted(set(same["spec"]["goal_ids"] + task.goal_ids))
            same["spec"]["perspective_ids"] = sorted(set(same["spec"].get("perspective_ids", []) + task.perspective_ids))
            same["spec"]["assumption_ids"] = sorted(set(same["spec"]["assumption_ids"] + task.assumption_ids))
            if task.required:
                same["spec"].update(required=True, scope="core")
            for decision in state["assumptions"].values():
                decision["affected_tasks"] = list(dict.fromkeys(
                    same["spec"]["task_id"] if key == task.task_id else key for key in decision["affected_tasks"]))
            # A duplicate proposal is an alias to the same execution, including dependency references.
            for candidate in tasks:
                candidate.depends_on = [same["spec"]["task_id"] if d == task.task_id else d
                                        for d in candidate.depends_on]
            continue
        digests.add(digest)
        previous = existing.get(task.task_id)
        existing[task.task_id] = {"spec": task.model_dump(), "digest": digest, "status": "planned",
                                  "batch": batch, "repairs": 0, "explorations": 0,
                                  "rounds": 0,
                                  "empty_diagnoses": 0, "context": None, "result": {}, "results": [], "lease": ""}
        if task.required:
            state["planning_stage"] = "core"
        if previous:
            existing[task.task_id]["batch"] = previous["batch"]
            budget.event(state, "planning", "draft_revised", task.task_id, previous_spec=previous["spec"])
        if task.supersedes:
            original = existing[task.supersedes]
            existing[task.task_id].update(rounds=original["rounds"], repairs=original["repairs"],
                                          explorations=original["explorations"],
                                          sql_used=budget.task_sql_used(state, task.supersedes))
    if len(existing) > state["limits"]["max_tasks"]:
        raise budget.BudgetExceeded("task_limit")
    if len(existing) > initial_count:
        state["increment_batches"] = batch
    _validate_dependencies(existing)
    data_products.validate_plan(state)
    promoted = effort.promote_uncovered_tasks(state)
    for task_id in promoted:
        budget.event(state, "planning", "required_goal_task_promoted", task_id,
                     reason="required goal has no other required core task")
    planned_goals = {g for t in existing.values() for g in t["spec"]["goal_ids"]}
    planned_goals.update(g for view in perspectives.values() for g in view["goal_ids"])
    unplanned = goal_ids - set(state["intent"].get("optional_goal_ids", [])) - planned_goals
    budget.event(state, "planning", "completed", tasks=list(ids), batch=state["increment_batches"],
                 rationale=str(body.get("summary") or ""), perspectives=list(perspectives.values()))
    from .handoff import question_anchor

    return {"ok": True, "tasks": [t["spec"] for t in existing.values() if t["status"] == "planned"],
            "batch": state["increment_batches"], "reused_tasks": reused_tasks,
            "unplanned_goals": sorted(unplanned), "data_products": list(state["data_products"].values()),
            "promoted_task_ids": promoted,
            "question_anchor": question_anchor(state)}


def _record_answer(state: dict, body: dict) -> None:
    """Keep the coordinator's evidence-backed answer before further exploration."""
    if body.get("current_answer") is None:
        return
    from .contracts import CurrentAnswer
    from .evidence import available

    answer = CurrentAnswer.model_validate(body["current_answer"])
    if not set(answer.evidence_refs) <= set(available(state)):
        raise ValueError("current_answer must cite existing valid evidence")
    value = answer.model_dump()
    if value != state.get("current_answer"):
        state["current_answer"] = value
        budget.event(state, "interpretation", "answer_updated", answer=value)


def _canonical_metric_parameters(task: TaskSpec, context: dict) -> None:
    """Normalize unambiguous compiler parameter spelling, without semantic guesses."""
    if not task.selected_metrics:
        return
    metrics = {m["metric_key"]: m for key in ("metrics_candidates", "metrics_selected")
               for m in context.get("packs", {}).get(key, [])}
    definitions = [metrics[k].get("definition") or {} for k in task.selected_metrics if k in metrics]
    dimensions = {d for definition in definitions for d in definition.get("allowed_dimensions", [])}
    task.dimensions = [next(iter(matches)) if len(matches := {d for d in dimensions if d.split(".")[-1] == value}) == 1
                       else value for value in task.dimensions]
    if task.time:
        values = dict(task.time)
        fields = {d["time_dimension"] for d in definitions if d.get("time_dimension")}
        if not values.get("dimension") and len(fields) == 1:
            values["dimension"] = next(iter(fields))
        if not values.get("dimension"):
            raise ValueError("发布指标时间请求缺少 time.dimension；从本次召回 definition.time_dimension 填写，"
                             "多个指标时间维度不一致时拆任务，不从 query_text 猜测")
        if values.get("dimension"):
            task.dimensions = [d for d in task.dimensions if d != values["dimension"]]
        if values.get("end") and not values.get("end_exclusive"):
            from datetime import date, timedelta

            values["end_exclusive"] = (date.fromisoformat(values.pop("end")) + timedelta(days=1)).isoformat()
        if values.get("grain") in {"none", ""}:
            values.pop("grain", None)
        task.time = values


def _validate_dependencies(tasks: dict) -> None:
    visiting, visited = set(), set()

    def visit(task_id: str) -> None:
        if task_id in visiting:
            raise ValueError("task dependency cycle")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency in tasks[task_id]["spec"]["depends_on"]:
            visit(dependency)
        visiting.remove(task_id)
        visited.add(task_id)

    for task_id in tasks:
        visit(task_id)


def dispatch(body: dict, *, include_optional: bool = False, plugin: bool = False) -> dict:
    """Lease dependency-ready tasks with one shared concurrency boundary."""
    from .evidence import usable
    from .data_products import ready

    initial = lifecycle.refresh(body["analysis_id"])
    if initial.get("phase") == "closing":
        return {**lifecycle.checkpoint(initial), "tasks": []}
    with task_store.mutate(body["analysis_id"]) as state:
        budget.active(state)
        if state.get("phase") == "closing":
            return {**lifecycle.checkpoint(state), "tasks": []}
        if state.get("intent") is None:
            raise ValueError("先submit-plan提交首次intent和计划，再dispatch")
        _record_answer(state, body)
        recovery.reclaim_expired(state)
        for task_id in effort.promote_uncovered_tasks(state):
            budget.event(state, "planning", "required_goal_task_promoted", task_id,
                         reason="required goal has no other required core task")
        running = sum(t["status"] in {"running", "repairing"} for t in state["tasks"].values())
        selected = []
        # Optional work is an explicit next decision, not an automatic tail
        # appended to the critical path. Required consumers still need producers.
        needed = {key for key, task in state["tasks"].items() if effort.required(state, task["spec"])}
        while True:
            expanded = needed | {dependency for key in needed
                                 for dependency in state["tasks"][key]["spec"]["depends_on"]}
            if expanded == needed:
                break
            needed = expanded
        core_pending = any(key in needed and not usable(task)
                           and task["status"] not in {"failed", "cancelled"}
                           for key, task in state["tasks"].items())
        tasks = sorted(state["tasks"].items(), key=lambda x: not effort.required(state, x[1]["spec"]))
        for task_id, task in tasks:
            if running >= state["limits"]["max_concurrent"]:
                break
            retry_dependency = (task["status"] == "cancelled" and not task.get("execution_started")
                                and not task.get("rounds")
                                and (task.get("last_error") or {}).get("reason") == "dependency_failed")
            if (task["status"] != "planned" and not retry_dependency) or task.get("needs_revision"):
                continue
            if task["spec"].get("scope") == "exploration":
                from .planning_stage import exploration_ready

                if not exploration_ready(state):
                    continue
            if not include_optional and task_id not in needed:
                continue
            if core_pending and task_id not in needed:
                continue
            if task_id not in needed:
                from .planning_stage import exploration_ready

                if not exploration_ready(state):
                    continue
            dependencies = []
            for original in task["spec"]["depends_on"]:
                dependency = original
                while state["tasks"][dependency].get("replacement_id"):
                    dependency = state["tasks"][dependency]["replacement_id"]
                dependencies.append(dependency)
            from .evidence import available

            valid_owners = {owner["spec"]["task_id"] for owner in available(state).values()
                            if owner["spec"]["source_id"] == task["spec"]["source_id"]}
            strict_producers = {state["data_products"][f"{item['product_id']}:{item.get('version', 1)}"]
                                ["spec"]["producer_task_id"] for item in task["spec"].get("required_inputs", [])}

            def dependency_ready(key):
                upstream = state["tasks"][key]
                return key in valid_owners and (usable(upstream) or (key not in strict_producers
                    and upstream["status"] in {"succeeded", "qualified"}
                    and (upstream.get("completion") or {}).get("status") == "partial"
                    and not (upstream.get("completion") or {}).get("unverified_evidence_refs")
                    and (upstream.get("acceptance_result") or {}).get("status") != "failed"))

            if any(state["tasks"][d]["status"] in {"failed", "cancelled"} or (
                    state["tasks"][d]["status"] in {"succeeded", "qualified"} and not dependency_ready(d))
                   for d in dependencies):
                task.update(status="cancelled", last_error={"reason": "dependency_failed", "detail": "依赖任务未完成"})
                continue
            if any(state["tasks"][d]["status"] not in {"succeeded", "qualified"} for d in dependencies):
                continue
            if not ready(state, task):
                continue
            if retry_dependency:
                task.pop("last_error", None)
                budget.event(state, "recovery", "dependency_ready", task_id,
                             reason="upstream now has usable evidence")
            task.update(status="running", lease=uuid.uuid4().hex, leased_at=time.time())
            running += 1
            selected.append({"task": task["spec"], "lease": task["lease"]})
            budget.event(state, "fetch", "started", task_id, purpose=task["spec"]["purpose"])
        if plugin:
            from .worker_grants import allocate

            allocate(state, selected)
        return {"tasks": selected, "drafts": [{"task_id": tid, "errors": task.get("validation_errors", [])}
                for tid, task in state["tasks"].items() if task.get("needs_revision")]}


def _selected_metric_source(spec: TaskSpec, materials: dict) -> str:
    """Return the one data source the task's selected metrics are bound to; "" when unclear."""
    selected = set(spec.selected_metrics)
    sources = {str(binding.get("source_id") or "") for key in ("metrics_selected", "metrics_candidates")
               for metric in (materials.get("packs") or {}).get(key) or []
               if metric.get("metric_key") in selected for binding in metric.get("bindings") or []}
    sources.discard("")
    return sources.pop() if len(sources) == 1 else ""


def prepare(body: dict) -> dict:
    """Retrieve semantics by this task's query; small catalogs reuse the full read."""
    analysis_id, task_id = body["analysis_id"], body["task_id"]
    attempt_id = body["attempt_id"]
    initial = task_store.get(analysis_id)
    if attempt_id in initial.get("attempts", {}):
        replay = budget.reserve(analysis_id, attempt_id, task_id=task_id, lease=body["lease"], payload=body)
        return budget.replay_response(analysis_id, replay)
    initial = lifecycle.refresh(analysis_id)
    if initial.get("phase") == "closing":
        return lifecycle.checkpoint(initial)
    task = budget.active(initial, task_id, body["lease"])
    spec = TaskSpec.model_validate(task["spec"])
    reserved = budget.reserve(analysis_id, attempt_id, task_id=task_id, lease=body["lease"], payload=body)
    if reserved["replay"]:
        return budget.replay_response(analysis_id, reserved)
    task = task_store.get(analysis_id)["tasks"][task_id]
    spec = TaskSpec.model_validate(task["spec"])
    public = task_store.get(analysis_id).get("context") or {}
    if public.get("route") == "full_context":
        materials = _full_task_materials(public)
    else:
        try:
            materials = _retrieve(spec.query_text, mode="recall_more")
        except Exception as exc:
            budget.settle(analysis_id, attempt_id, {"ok": False, "reason": "retrieval_failed", "detail": str(exc)})
            raise
    try:
        from .data_products import bind_inputs

        input_bindings = bind_inputs(body)
        with task_store.mutate(analysis_id) as state:
            current = budget.active(state, task_id, body["lease"])
            current["context"] = materials
            budget.event(state, "retrieval", "completed", task_id, question=spec.query_text,
                         context_ref=f"tasks.{task_id}.context", route=materials.get("route"))
        state_now = task_store.get(analysis_id)
        merged = merged_materials(materials, relevant_public_context(state_now, spec))
        response: dict[str, Any] = {"status": "build_query", "task": spec.model_dump(),
                    "materials": merged,
                    "assumptions": [d for d in state_now["assumptions"].values()
                                    if task_id in d["affected_tasks"]]}
        response["sql_examples"] = _examples(spec, materials)
        response["input_bindings"] = input_bindings
    except Exception as exc:
        budget.settle(analysis_id, attempt_id, {"ok": False, "reason": "prepare_failed", "detail": str(exc)})
        raise
    budget.settle(analysis_id, attempt_id, response)
    if spec.selected_metrics:
        compiled = compile_provider.compile_request(
            {"analysis_id": analysis_id, "component": spec.component(),
             "source_id": spec.source_id or _selected_metric_source(spec, merged)})
        if not compiled.get("covered") and compiled.get("action") == "fix_plan":
            response = _draft_revision(body, str(compiled.get("detail")))
            with task_store.mutate(analysis_id) as state:
                state["attempts"][attempt_id]["response"] = response
            return response
        response = step({**body, "attempt_id": attempt_id + "-compile", "compile": True,
                         "_prepared_compile": compiled})
        with task_store.mutate(analysis_id) as state:
            state["attempts"][attempt_id]["response"] = response
    return response


def _draft_revision(body: dict, detail: str) -> dict:
    """No SQL has run: release the lease and return an editable proposal."""
    with task_store.mutate(body["analysis_id"]) as state:
        task = budget.active(state, body["task_id"], body["lease"])
        if task.get("execution_started") or task.get("rounds", 0):
            return recovery.reject(task, "query_error", detail)
        error = {"path": f"tasks.{body['task_id']}", "message": detail}
        task.update(status="planned", lease="", needs_revision=True, validation_errors=[error],
                    last_error={"reason": "draft_validation", "detail": detail})
        budget.event(state, "planning", "needs_revision", body["task_id"], errors=[error])
    return {"ok": False, "status": "revise_plan", "task_id": body["task_id"], "errors": [error],
            "next_action": "submit-plan更新该task_id草案；已执行任务不重提，不需要新建替代任务"}


def _examples(spec: TaskSpec, materials: dict) -> list[dict]:
    if not spec.reference_metrics or spec.selected_metrics:
        return []
    from ..metrics import store as metric_store
    from . import sql_examples
    from .source import source_type_of
    from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

    wid = workspace_context.current_workspace().workspace_id
    revisions = [metric_store.published_revision_of(wid, key) for key in spec.reference_metrics]
    snapshots = materials.get("semantic_versions", {}).get("snapshots", [])
    snapshot_id = next((s["snapshot_id"] for s in snapshots if s.get("snapshot_id")), "")
    if not all(revisions) or not snapshot_id:
        return []
    return sql_examples.match(spec.model_dump(), metric_store.list_verified_sql(wid, limit=100),
        dialect=sqlglot_dialect(source_type_of(str(snapshots[0].get("source_id") or ""), "")) if snapshots else "",
        revision_ids=[r.revision_id for r in revisions if r is not None], snapshot_id=snapshot_id,
        requirements=sql_examples.requirements(spec.model_dump()))


def fetch_reject_source(body: dict, exc: ValueError) -> dict:
    # 漏声明 source_id 是可修正口径错误（补上即可），走 revise_query 修复分支；
    # 越权访问才是 authorization 致命（由 execute guard 3 判定）
    return _reject(body, "revise_query", str(exc))


def _declared_source(spec: TaskSpec, action: FetchAction | None = None) -> str:
    """Return the data source declared for an action.

    The order is the action's own ``source_id``, then one inside its ``arguments``, then the task's
    legacy field. Tasks created since multi-source exploration carry none, so the result may be empty.
    """
    candidates = [getattr(action, "source_id", None) if action else None,
                  (action.arguments or {}).get("source_id") if action else None,
                  spec.source_id]
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _undeclared_source_error() -> ValueError:
    """Build the rejection for an action that must name a data source but does not."""
    from ..datasource import store as source_store

    available = sorted(str(row.get("source_id")) for row in source_store.list_sources_readonly(
        workspace_id=workspace_context.current_workspace().workspace_id or None))
    return ValueError(f"source_id: 本动作未声明目标数据源；available={available}；"
                      "从工作空间源目录选择并在动作 source_id 字段声明")


def _effective_source(spec: TaskSpec, action: FetchAction | None = None) -> str:
    """本动作的目标源：动作显式声明 > 动作 arguments 内声明 > 任务遗留口径（兼容存量任务）。

    多源开放探索（2026-11-28 设计）：新任务 spec 不再声明源，动作必须自带 source_id；
    都缺时给出带可用源清单的结构化错误，不静默挑源。
    """
    declared = _declared_source(spec, action)
    if not declared:
        raise _undeclared_source_error()
    return declared


def _request(body: dict, spec: TaskSpec, task: dict, sql: str = "", *, source_id: str = "") -> dict:
    from ..datasource import store as source_store

    target = source_id or spec.source_id
    source = source_store.find_local_source(target, workspace_id=workspace_context.current_workspace().workspace_id)
    if not source or not source.get("enabled"):
        raise ValueError(f"source {target} is no longer available")
    return {"analysis_id": body["analysis_id"], "component_id": spec.task_id, "source_id": target,
            "source_generation": int(source.get("binding_generation") or 1),
            "sql": sql, "selected": [{"metric_key": key} for key in spec.selected_metrics],
            "time": spec.time, "temp_scope": task.get("temp_scope") or None,
            "limit": max(spec.row_limit, spec.top_n or 0)}


def _versions_current(context: dict, source_id: str) -> bool:
    from ..semantic import repository

    expected = next((s.get("snapshot_id") for s in context.get("semantic_versions", {}).get("snapshots", [])
                     if s.get("source_id") == source_id), None)
    if expected is None:
        return True
    snapshot = repository.latest_published_snapshot(source_id)
    return snapshot is not None and snapshot.snapshot_id == expected


# 只有访问数据库的动作、以及为一次业务查询登记结果的动作，必须在动作上声明目标数据源；
# 其余动作只处理已经取得的结果。
_SOURCE_REQUIRED_ACTIONS = frozenset({"propose_query", "request_evidence", "compile_metric", "confirm_empty"})


def _context_current(context: dict) -> bool:
    """Return whether every data map version handed to a task is still the latest one."""
    return all(_versions_current(context, str(item.get("source_id") or ""))
               for item in context.get("semantic_versions", {}).get("snapshots", []))


def step(body: dict) -> dict:
    """Compile published metrics or validate and execute LLM SQL in the fetch task."""
    from sqlglot.errors import SqlglotError

    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError
    analysis_id, task_id, attempt_id = body["analysis_id"], body["task_id"], body["attempt_id"]
    state = lifecycle.refresh(analysis_id)
    if attempt_id in state.get("attempts", {}):
        replay = budget.reserve(analysis_id, attempt_id, task_id=task_id, lease=body["lease"], payload=body, task_round=True)
        return replay["response"] or {"status": "in_progress"}
    task = budget.active(state, task_id, body["lease"])
    spec = TaskSpec.model_validate(task["spec"])
    if not body.get("compile") and task["rounds"] < state["limits"]["max_task_rounds"]:
        # Invalid tool structure is not an SQL attempt. Validate before quota
        # reservation so a corrected payload does not inherit fake retries.
        FetchAction.model_validate(body.get("proposal") or {})
    completing = not body.get("compile") and (body.get("proposal") or {}).get("action") == "complete_task"
    reading_compute = not body.get("compile") and (body.get("proposal") or {}).get("action") == "describe_compute"
    state = lifecycle.refresh(analysis_id)
    action_name = (body.get("proposal") or {}).get("action")
    settling = state.get("phase") == "closing" or bool(task.get("exploration_stopped"))
    if task.get("completion_revision") and action_name not in {"complete_task", "describe_compute"}:
        return {"ok": False, "status": "revise_completion",
                "next_action": "仅修正complete_task的证据引用与字段绑定，已有数据不需要新查询。"}
    if settling and (body.get("compile") or action_name not in lifecycle.SETTLEMENT_ACTIONS):
        if state.get("phase") != "closing":
            return {"ok": True, "status": "delivery_checkpoint", "task_id": task_id,
                    "reason": task.get("exploration_stop_reason", "task_exploration_stopped"),
                    "next_action": "本任务停止新增SQL，继续读取、计算已有证据并complete_task；其他任务继续。"}
        return {**lifecycle.checkpoint(state), "status": "delivery_checkpoint"}
    reserved = budget.reserve(analysis_id, attempt_id, task_id=task_id, lease=body["lease"], payload=body,
                              task_round=not completing and not settling and not reading_compute,
                              delivery=completing or settling)
    if reserved["replay"]:
        return reserved["response"] or {"status": "in_progress"}
    task = task_store.get(analysis_id)["tasks"][task_id]
    try:
        with budget.action_scope(analysis_id, attempt_id):
            if body.get("compile") or (body.get("proposal") or {}).get("action") in {"propose_query", "compile_metric"}:
                budget.reserve_query(analysis_id, attempt_id, task_id, body["lease"])
            response = _step(body, spec, task)
    except budget.BudgetExceeded as exc:
        lifecycle.refresh(analysis_id)
        response = _reject(body, "delivery_checkpoint" if str(exc) in {
            "analysis_closing", "delivery_time_reserved", "query_attempts_exhausted", "sql_exhausted",
            "task_sql_exhausted"} else "budget_exhausted", str(exc))
    except PermissionError:
        response = _reject(body, "authorization", "当前任务无权访问所需对象")
    except (ValueError, RuntimeError, SqlglotError, QueryValidationError) as exc:
        response = _reject(body, "query_error", str(exc))
    except Exception as exc:
        # A failed operation must release its reservation even when an
        # unexpected infrastructure exception is propagated to the caller.
        budget.settle(analysis_id, attempt_id, {"ok": False, "reason": "action_error", "detail": type(exc).__name__})
        raise
    budget.settle(analysis_id, attempt_id, response)
    return response


def _step(body: dict, spec: TaskSpec, task: dict) -> dict:
    if not body.get("compile") and (body.get("proposal") or {}).get("action") == "describe_compute":
        from .algorithm_tools import describe

        action = FetchAction.model_validate(body["proposal"])
        existing = task.get("computation_docs", {}).get(action.algorithm)
        if existing is not None:
            return {"ok": True, "status": "computation_described", "computation_doc": existing, "reused": True}
        try:
            contract = describe(action.algorithm)
        except (ValueError, OSError) as exc:
            return {"ok": False, "status": "invalid_computation_topic", "detail": str(exc),
                    "next_action": "按计算能力目录选择名称；读取说明不执行查询或计算。"}
        with task_store.mutate(body["analysis_id"]) as current:
            active = budget.active(current, spec.task_id, body["lease"])
            contract = active.setdefault("computation_docs", {}).setdefault(action.algorithm, contract)
            budget.event(current, "fetch", "computation_described", spec.task_id,
                         algorithm=action.algorithm, documentation_hash=contract["sha256"])
        return {"ok": True, "status": "computation_described", "computation_doc": contract, "reused": False}
    if task.get("context") is None:
        raise ValueError("prepare the task context first")
    from . import rule_checks
    from .source import source_type_of
    from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

    if not body.get("compile"):
        action = FetchAction.model_validate(body["proposal"])
        # 多源开放探索：访问数据库的动作按动作解析目标源（无声明时给出可用源清单的结构化错误）；
        # 只处理已有结果的动作不要求声明，未声明时按任务拿到的整份数据地图检查是否过期
        try:
            target_source = (_effective_source(spec, action) if action.action in _SOURCE_REQUIRED_ACTIONS
                             else _declared_source(spec, action))
        except ValueError as exc:
            return _reject(body, "revise_query", str(exc))
        maps_current = (_versions_current(task["context"], target_source) if target_source
                        else _context_current(task["context"]))
        if not maps_current:
            from .handoff import SNAPSHOT_CHANGED

            return _reject(body, "revocation", SNAPSHOT_CHANGED)
        current = task_store.get(body["analysis_id"])
        if current.get("phase") == "closing" and action.action not in lifecycle.SETTLEMENT_ACTIONS:
            return {**lifecycle.checkpoint(current), "status": "delivery_checkpoint"}
        if action.assumptions:
            if any(set(d.affected_tasks) != {spec.task_id} for d in action.assumptions):
                raise ValueError("fetch decisions may only affect the current task")
            with task_store.mutate(body["analysis_id"]) as state:
                _record_assumptions(state, action.assumptions, set(state["tasks"]))
        if action.findings:
            from .evidence import available

            with task_store.mutate(body["analysis_id"]) as state:
                current = budget.active(state, spec.task_id, body["lease"])
                valid_ids = set(available(state))
                for finding in action.findings:
                    if not set(finding.evidence_refs) <= valid_ids:
                        raise ValueError("findings must cite existing valid evidence; available="
                                         + json.dumps(sorted(valid_ids))
                                         + "；本次尚未成功的查询不能预先引用，先执行，收到evidence_id后再记录发现")
                    value = finding.model_dump()
                    if value not in current.setdefault("findings", []):
                        current["findings"].append(value)
        if action.action == "complete_task":
            return _complete_task(body, action)
        if action.row_limit is not None:
            spec = spec.model_copy(update={"row_limit": action.row_limit})
        if action.action in {"inspect_result", "reuse_result", "compute"}:
            from . import result_tools

            try:
                return result_tools.execute(body, spec, action, source_id=target_source)
            except (ValueError, OSError) as exc:
                if action.action == "compute" and action.code:
                    with task_store.mutate(body["analysis_id"]) as state:
                        current = budget.active(state, spec.task_id, body["lease"])
                        current["pending_computation"] = {"code": action.code, "params": action.params,
                                                          "evidence_refs": action.evidence_refs}
                return _reject(body, "computation_error" if action.action == "compute" else "result_input_error", str(exc))
        if action.action == "compile_metric":
            from .planning import metric_parameters

            # 多源开放探索：目标源由动作声明，任务规格不再携带；登记与编译都要用这个值
            spec = TaskSpec.model_validate({**spec.model_dump(), **action.metric_query.model_dump(),
                                            "source_id": target_source})
            materials = merged_materials(task["context"], relevant_public_context(
                task_store.get(body["analysis_id"]), spec))
            candidates = {m.get("metric_key") for k in ("metrics_candidates", "metrics_selected")
                          for m in materials.get("packs", {}).get(k, [])}
            if not set(spec.selected_metrics) <= candidates:
                raise ValueError("compile_metric must select published metrics from task materials")
            _canonical_metric_parameters(spec, materials)
            metric_parameters(spec, materials)
            body = {**body, "compile": True}
    if body.get("compile"):
        if not spec.selected_metrics:
            raise ValueError("only selected published metrics use QuerySpec compilation")
        compiled = body.get("_prepared_compile") or compile_provider.compile_request(
            {"analysis_id": body["analysis_id"], "component": spec.component(), "source_id": spec.source_id})
        if not compiled.get("covered"):
            reason = "authorization" if compiled.get("action") == "blocked" else str(compiled.get("action"))
            return _reject(body, reason, compiled.get("detail"))
        # 指标编译路径：执行目标源 = 指标绑定解析出的 db_ref 对应源；存量任务口径兜底
        target_source = spec.source_id
        if not target_source and compiled.get("db_ref"):
            from ..datasource import store as source_store

            for row in source_store.list_sources_readonly(
                    workspace_id=workspace_context.current_workspace().workspace_id or None):
                if row.get("db_ref") == compiled.get("db_ref"):
                    target_source = str(row.get("source_id") or "")
                    break
        if not target_source:
            return _reject(body, "authorization",
                           "指标编译结果未携带可解析的数据源绑定；核对指标 source_bindings 后重试")
        dialect = str(compiled.get("dialect") or "") or sqlglot_dialect(source_type_of(target_source, ""))
        request = _request(body, spec, task, source_id=target_source)
        request.update(compile_query_id=compiled["query_id"], sql_template=compiled["sql_template"],
                       params=compiled["params"])
        rule_results = rule_checks.check(compiled["sql"], spec.model_dump(), task["context"], dialect)
        if any(c["status"] == "fail" for c in rule_results):
            return _reject(body, "knowledge_rule", rule_results)
        _mark_execution(request)
        result = _execute_with_retry(request)
        result["query_checks"] = rule_results
        return _execution_result({**body, "_source_generation": request["source_generation"]},
                                 spec, compiled["sql"], result, source_id=target_source)
    if action.action == "propose_query":
        query_hash = hashlib.sha256(json.dumps({"sql": (action.sql or "").strip(),
            "row_limit": spec.row_limit,
            "evidence_count": len(task.get("evidence_requests", []))}, sort_keys=True).encode()).hexdigest()
        with task_store.mutate(body["analysis_id"]) as state:
            current = budget.active(state, spec.task_id, body["lease"])
            if (query_hash in current.get("query_hashes", [])
                    and (current.get("last_error") or {}).get("reason") != "worker_interrupted"):
                return recovery.reject(current, "no_progress", "相同 SQL 已尝试，请根据已有反馈修正")
            current.setdefault("query_hashes", []).append(query_hash)
    if action.action == "cannot_execute":
        return _reject(body, "cannot_execute", action.reason)
    if action.action == "request_evidence":
        return _evidence(body, spec, task, action)
    if action.action == "confirm_empty":
        previous = task.get("empty_result")
        valid_refs = {item["evidence_id"] for item in task.get("evidence_requests", [])}
        if not previous or not action.evidence_refs or not set(action.evidence_refs) <= valid_refs:
            raise ValueError("confirm_empty requires the prior empty result and diagnostic evidence references")
        return _complete(body, TaskSpec.model_validate(previous.get("spec") or spec.model_dump()),
                         previous["sql"], previous["result"], "valid_empty", action.reason or "",
                         source_id=target_source)
    if spec.selected_metrics:
        raise ValueError("selected published metrics must use the compiler; revise the task instead of bypassing it")
    # The LLM SQL path never calls the published-metric compiler.
    request = _request(body, spec, task, action.sql or "", source_id=target_source)
    checked = checks.check_request(request)
    checked["checks"].extend(rule_checks.check(action.sql or "", spec.model_dump(), task["context"],
                                               sqlglot_dialect(source_type_of(target_source, ""))))
    fails = [c for c in checked["checks"] if c["status"] == "fail"]
    if fails:
        return _reject(body, "sql_check_failed", fails)
    _mark_execution(request)
    result = _execute_with_retry(request)
    result["query_checks"] = checked["checks"]
    return _execution_result({**body, "_source_generation": request["source_generation"]},
                             spec, action.sql or "", result, source_id=target_source)


def _mark_execution(request: dict) -> None:
    with task_store.mutate(request["analysis_id"]) as state:
        state["tasks"][request["component_id"]]["execution_started"] = True


def _execute_with_retry(request: dict) -> dict:
    """One transport retry of the identical read-only request; both SQLs charged."""
    from .transient import is_transient

    for index in range(2):
        try:
            result = execute.execute_request(request)
        except (ConnectionError, TimeoutError):
            if index:
                raise
            continue
        if result.get("ok") or index or not is_transient(result.get("error")) or any(
                g.get("status") == "fail" for g in result.get("guard", [])):
            return result
        if result.get("shared_query_id"):
            return result  # The query owner owns retries; consumers never fan out.
    raise RuntimeError("unreachable SQL retry")


def _reject(body: dict, reason: str, detail: Any) -> dict:
    with task_store.mutate(body["analysis_id"]) as state:
        task = state["tasks"][body["task_id"]]
        if task.get("lease") != body["lease"]:
            raise budget.BudgetExceeded("invalid_task_lease")
        result = recovery.reject(task, reason, detail)
        budget.event(state, "recovery", result["status"], body["task_id"], reason=reason, detail=detail,
                     repairs_used=task["repairs"], rounds_used=task["rounds"],
                     rounds_limit=state["limits"]["max_task_rounds"])
        return result


def _execution_result(body: dict, spec: TaskSpec, sql: str, result: dict, *, source_id: str = "") -> dict:
    if not result.get("ok"):
        failures = [g for g in result.get("guard", []) if g["status"] == "fail"]
        reason = failures[0]["name"] if failures else "execution_error"
        return _reject(body, reason, failures or result.get("error"))
    preview = [row if isinstance(row, dict) else dict(zip(result.get("columns", []), row))
               for row in result.get("rows", [])[:20]]
    from ..semantic import repository

    snapshot = repository.latest_published_snapshot(source_id or spec.source_id)
    baselines = {t.name: t.row_count for t in snapshot.tables if isinstance(t.row_count, int)} if snapshot else {}
    rc = result_check.run_result_checks({**result, "sql": sql, "time": spec.time, "preview_rows": preview},
                                        table_baselines=baselines)
    failures = [c for c in rc["checks"] if c["status"] == "fail"]
    if result.get("row_count", 0) == 0:
        with task_store.mutate(body["analysis_id"]) as state:
            task = state["tasks"][spec.task_id]
            task["empty_diagnoses"] += 1
            task.update(status="repairing", empty_result={"sql": sql, "result": result, "spec": spec.model_dump()})
            budget.event(state, "quality", "needs_diagnosis", spec.task_id, checks=rc["checks"])
        return {"status": "diagnose_empty", "checks": rc["checks"],
                "hint": "核对原条件后修正SQL，或引用诊断证据confirm_empty；不要删过滤制造结果"}
    if failures:
        return _reject(body, "result_quality", failures)
    quality = "qualified" if any(c["status"] == "unknown" for c in
                                rc["checks"] + result.get("query_checks", [])) else "usable"
    result["result_checks"] = rc["checks"]
    result["result_checks"].extend(result.get("query_checks", []))
    return _complete(body, spec, sql, result, quality, source_id=source_id or spec.source_id)


def _artifact_dir(analysis_id: str, task_id: str) -> Path:
    root = Path(get_user_workspace_dir()) / "artifact" / "analysis"
    folder = root / analysis_id / task_id
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _complete(body: dict, spec: TaskSpec, sql: str, result: dict, quality: str, note: str = "",
              *, provenance: dict | None = None, source_id: str = "") -> dict:
    from ..datasource import store as source_store

    executed_source = source_id or spec.source_id
    source = source_store.find_local_source(executed_source, workspace_id=workspace_context.current_workspace().workspace_id)
    if not source or not source.get("enabled"):
        raise ValueError(f"source {executed_source} is no longer available")
    if body.get("_source_generation") is not None and int(source.get("binding_generation") or 1) != int(
            body["_source_generation"]):
        raise ValueError(f"source {executed_source} changed during execution")
    current_state = task_store.get(body["analysis_id"])
    task_context = current_state["tasks"][spec.task_id].get("context") or {}
    materials = merged_materials(task_context, relevant_public_context(current_state, spec)).get("packs", {})
    versions = {m["metric_key"]: m["revision_id"] for key in ("metrics_selected", "metrics_candidates")
                for m in materials.get(key, []) if m.get("metric_key") in spec.selected_metrics and m.get("revision_id")}
    record = result_record(body, spec.task_id, sql, result, quality, note, provenance={
        "semantic_versions": task_context.get("semantic_versions", {}), "metric_versions": versions,
        "selected_metrics": spec.selected_metrics,
        "source_bindings": [{"source_id": executed_source,
                             "binding_generation": int(source.get("binding_generation") or 1)}],
        **(provenance or {})})
    with task_store.mutate(body["analysis_id"]) as state:
        task = budget.active(state, spec.task_id, body["lease"])
        task.setdefault("results", []).append(record)
        task.update(result=record, status="running")
        task.pop("empty_result", None)
        kind = "result_reused" if record["kind"] == "reuse" else (
            "computation_succeeded" if record["kind"] == "computation" else "query_succeeded")
        budget.event(state, "quality", kind, spec.task_id, result=record)
    return {"ok": True, "status": "query_succeeded", "result": record}


def result_record(body: dict, owner_id: str, sql: str, result: dict, quality: str, note: str = "",
                  *, provenance: dict | None = None) -> dict:
    """Write and validate an immutable CSV result for a task or parent computation."""
    folder = _artifact_dir(body["analysis_id"], owner_id)
    # compute 证据无 SQL，用 "compute:" 前缀避免所有 compute 结果共享 sha256("") 的前 16 位
    if not sql:
        digest = hashlib.sha256(("compute:" + body['attempt_id']).encode()).hexdigest()[:16]
    else:
        digest = hashlib.sha256(sql.encode("utf-8")).hexdigest()[:16]
    attempt_digest = hashlib.sha256(body['attempt_id'].encode()).hexdigest()[:16]
    # 文件名顺序与 evidence_id 一致（sql摘要-attempt摘要），方便从 ID 直接拼路径
    file = folder / f"{digest}-{attempt_digest}.csv"
    columns = [str(c) for c in result.get("columns", [])]
    with file.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        for row in result.get("rows", []):
            writer.writerow([row.get(c) for c in columns] if isinstance(row, dict) else row)
    record = {"quality": quality, "artifact": str(file), "row_count": result.get("row_count", 0),
              "columns": columns, "checks": result.get("result_checks", []), "note": note,
              "authoritative": bool(result.get("authoritative")), "sql": sql,
              "evidence_id": f"{owner_id}-{digest}-{attempt_digest}", "limitations": [],
              "data_scope": result.get("data_scope", {})}
    record["preview_rows"] = [row if isinstance(row, dict) else dict(zip(columns, row))
                              for row in result.get("rows", [])[:20]]
    record["artifact_hash"] = hashlib.sha256(file.read_bytes()).hexdigest()
    record["shared_query_id"] = result.get("shared_query_id", "")
    record["query_reused"] = bool(result.get("query_reused"))
    if provenance:
        record.update(provenance)
    for field in ("truncated", "sample_truncated", "materialize_truncated"):
        if result.get(field):
            record["limitations"].append(field)
            record["quality"] = "qualified"
    if record.get("data_scope") and record["data_scope"].get("complete") is not True:
        record["limitations"].append("input_scope_incomplete" if record["data_scope"].get("complete") is False
                                     else "input_scope_unknown")
        record["quality"] = "qualified"
    from .contracts import TaskResult

    return TaskResult.model_validate(record).model_dump()


def _complete_task(body: dict, action: FetchAction) -> dict:
    """Close a business task explicitly without discarding successful queries."""
    from .evidence import available, results
    from .task_citations import bind

    action, citation_errors = bind(body, action)

    if action.output_bindings:
        from .result_tools import load_inputs

        initial = task_store.get(body["analysis_id"])
        load_inputs(initial, None,
                    [item.evidence_id for item in action.output_bindings])

    from .task_acceptance import evaluate

    initial = task_store.get(body["analysis_id"])
    acceptance = evaluate(initial, initial["tasks"][body["task_id"]], action)

    with task_store.mutate(body["analysis_id"]) as state:
        task = budget.active(state, body["task_id"], body["lease"])
        records = {eid: owner["result"] for eid, owner in available(state).items()
                   if owner["spec"]["task_id"] == body["task_id"]}
        invalid_refs = (set(action.evidence_refs) - records.keys()) | set(citation_errors)
        binding_errors = [check for check in acceptance["checks"]
                          if check["status"] == "fail" and check.get("category") == "binding"]
        if invalid_refs or binding_errors:
            task["completion_candidate"] = {"summary": action.reason, "evidence_refs": action.evidence_refs,
                "remaining_questions": action.remaining_questions, "citation_errors": citation_errors}
            evidence_failed = any(check["status"] == "fail" and check.get("category") == "evidence"
                                  for check in acceptance["checks"])
            if not task.get("completion_revision") and not (invalid_refs and evidence_failed):
                task["completion_revision"] = True
                return {"ok": False, "status": "revise_completion", "invalid_evidence_refs": sorted(invalid_refs),
                        "available_evidence": [{"evidence_id": eid, "columns": r.get("columns", [])}
                                               for eid, r in records.items()],
                        "required_outputs": task["spec"].get("required_outputs", []),
                        "acceptance_result": acceptance,
                        "citation_errors": citation_errors,
                        "next_action": "只修正complete_task引用和逻辑角色绑定，不再SQL、计算或探索。"}
            if invalid_refs:
                acceptance = {"status": "failed", "checks": [*acceptance["checks"], {"output_id": "completion", "kind": "binding",
                    "status": "fail", "detail": "完成声明引用未修正；保留已有数据，由主管审阅"}],
                    "semantic_review_required": True}
                action = action.model_copy(update={"evidence_refs": sorted(set(action.evidence_refs) - invalid_refs),
                                                   "completion_status": "partial"})
        from .data_products import complete

        failed = acceptance["status"] == "failed"
        if not failed:
            complete(state, body["task_id"], action, records)
        gaps = list(action.remaining_questions)
        if failed:
            gaps.extend("产物验收未满足：" + check["output_id"] + " / " + check.get("kind", "binding")
                        + "；" + check["detail"]
                        for check in acceptance["checks"] if check["status"] == "fail")
        completion: dict[str, Any] = {"status": "partial" if failed else action.completion_status, "summary": action.reason,
                      "evidence_refs": action.evidence_refs, "remaining_questions": list(dict.fromkeys(gaps)),
                      "followup_questions": action.followup_questions}
        if invalid_refs:
            completion["unverified_evidence_refs"] = sorted(invalid_refs)
            completion["summary_verification"] = "citation_errors"
            completion["citation_errors"] = citation_errors
        task["completion"] = completion
        task["deliverable_bindings"] = [binding.model_dump() for binding in action.deliverable_bindings]
        task["acceptance_result"] = acceptance
        task.pop("completion_revision", None)
        task.pop("completion_candidate", None)
        task.pop("last_error", None)
        # Execution ended successfully; quality belongs to evidence and business
        # coverage belongs to completion, rather than overloading "qualified".
        task["status"] = "succeeded"
        budget.event(state, "fetch", "completed", body["task_id"], completion=completion)
        from .handoff import progress

        return {"ok": True, "status": "completed", "completion": completion,
                "acceptance_result": acceptance, "needs_parent_decision": failed,
                "next_action": ("脚本验收未满足；保留已有结论与证据并返回父Agent，禁止子任务自行补查。"
                                "父Agent决定是否在原目标内补充任务或以partial交付。" if failed else
                                "已回答交接问题，返回父Agent综合；额外线索仅为后续候选。"),
                "result": task["result"], "results": results(task), "progress": progress(task),
                "findings": task.get("findings", [])}


def _evidence(body: dict, spec: TaskSpec, task: dict, action: FetchAction) -> dict:
    from . import explore
    from ..datasource import store as source_store

    with task_store.mutate(body["analysis_id"]) as state:
        current = budget.active(state, spec.task_id, body["lease"])
        current["explorations"] += 1
    try:
        target_source = _effective_source(spec, action)
    except ValueError as exc:
        return fetch_reject_source(body, exc)
    args = {**action.arguments, "source_id": target_source}
    evidence_key = hashlib.sha256(json.dumps({"tool": action.tool, "args": args}, sort_keys=True).encode()).hexdigest()
    previous = next((item for item in task.get("evidence_requests", [])
                     if item.get("request_digest") == evidence_key), None)
    if previous is not None:
        return {"status": "build_query", "tool": action.tool, "evidence_id": previous["evidence_id"],
                "evidence": previous["response"], "reused": True}
    if action.tool == "probe":
        response = explore.probe_request(args)
    elif action.tool == "join":
        response = explore.check_join_request(args)
    else:
        source = source_store.find_source(target_source, workspace_id=workspace_context.current_workspace().workspace_id)
        if not source:
            raise PermissionError("data source unavailable")
        ref = execute._authorized_ref(workspace_context.current_workspace().workspace_id, target_source, "")
        if not ref:
            raise PermissionError("data source unavailable")
        table = str(args.get("table") or "")
        if action.tool == "describe" and not table:
            raise ValueError("describe requires a specific table")
        budget.consume_sql(metadata=True)
        if action.tool == "list_tables":
            from ..datasource.access import read

            catalog = read({"operation": "catalog", "source_id": target_source})
            response = {"tables": [item["sql_identifier"] for item in catalog["datasets"]], "complete": True}
        else:
            from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError
            from ..datasource.access import read

            try:
                raw = read({"operation": "schema", "source_id": target_source, "dataset": table})
            except QueryValidationError as exc:
                # 找不到表、或同名表无法确定，属于参数问题：交回分析员改正表名，不中断任务
                raise ValueError(f"找不到表 {table}，请检查表名；可先用 list_tables 查看可用的表") from exc
            response = {"table": raw["sql_identifier"], "columns": raw["columns"]}
    with task_store.mutate(body["analysis_id"]) as state:
        current = budget.active(state, spec.task_id, body["lease"])
        if action.tool == "describe":
            current.setdefault("temp_scope", {"tables": {}})["tables"][table] = [c["name"] for c in response["columns"]]
        evidence_id = "physical-" + evidence_key[:16]
        current.setdefault("evidence_requests", []).append({"tool": action.tool, "missing": action.missing,
                                                           "evidence_id": evidence_id, "request_digest": evidence_key,
                                                           "response": response})
        budget.event(state, "recovery", "evidence_received", spec.task_id, tool=action.tool, missing=action.missing)
    return {"status": "build_query", "tool": action.tool, "evidence_id": evidence_id, "evidence": response}


def relevant_public_context(state: dict, spec: TaskSpec) -> dict:
    """Pass actual shared definitions to a worker, bounded by task references.

    多源开放探索（2026-11-28）：任务无声明源，公共结构不再按源过滤；
    材料体积由召回 top_k 与 outline 封顶控制。
    """
    packs = (state.get("context") or {}).get("packs") or {}
    result = {}
    from ..knowledge.selection import target_refs

    refs = set(spec.material_refs + spec.selected_metrics + spec.reference_metrics)
    for key in ("schema_tables", "schema_outline"):
        result[key] = list(packs.get(key) or [])
    for key in ("glossary", "knowledge_rules", "knowledge_assets", "metrics_candidates", "metrics_selected"):
        items = packs.get(key) or []
        if key == "metrics_candidates":
            items = [{**m, "inherited_candidate": m.get("metric_key") not in
                      spec.selected_metrics + spec.reference_metrics}
                     for m in items if m.get("metric_key") in spec.selected_metrics + spec.reference_metrics
                     or (spec.source_id and any(binding.get("source_id") == spec.source_id
                                               for binding in m.get("bindings") or []))]
        elif key == "metrics_selected":
            items = [m for m in items if m.get("metric_key") in spec.selected_metrics + spec.reference_metrics]
        elif key.startswith("knowledge"):
            shared_items = []
            for item in items:
                scope = item.get("scope") or {}
                adopted = scope.get("workspace_wide") or target_refs(scope) & refs or item.get("asset_id") in refs
                if adopted:
                    shared_items.append(item)
            items = shared_items
        elif key == "glossary":
            items = [{**item, "inherited_candidate": True} if not (item.get("term_id") in refs or (
                item.get("name") and item["name"] in spec.query_text)) else item for item in items]
        result[key] = items
    # A public shortcut selects a metric for the whole request. A worker still
    # decides whether that definition fits its own query; retain it as a candidate.
    inherited = result["metrics_candidates"]
    known = {m.get("metric_key") for m in inherited}
    for metric in packs.get("metrics_selected") or []:
        if (metric.get("metric_key") not in known and metric.get("metric_key") not in
                spec.selected_metrics + spec.reference_metrics and
                any(binding.get("source_id") == spec.source_id for binding in metric.get("bindings") or [])):
            inherited.append({**metric, "inherited_candidate": True})
            known.add(metric.get("metric_key"))
    return result


_ADOPTED_PACKS = {
    "glossary": ("term_id", "definition"),
    "knowledge_rules": ("asset_id", "revision"),
    "knowledge_assets": ("asset_id", "revision"),
    "metrics_candidates": ("metric_key", "revision_id"),
    "metrics_selected": ("metric_key", "revision_id"),
}


def merged_materials(materials: dict, public: dict) -> dict:
    """Union shared candidates and planning-adopted objects with task recall.

    The model must be able to tell deterministic planning choices from
    probabilistic recall candidates: adopted objects replace same-identity
    recall items (the planning version wins; drift surfaces as a warning
    instead of silently mixing calibers) and carry ``planning_adopted``.
    Recall-only items stay untagged. The stored task context is never
    mutated; the merge exists only in the model-facing response.

    Args:
        materials: Per-task retrieval result (also stored as task context).
        public: Planning-adopted subset from :func:`relevant_public_context`.

    Returns:
        Shallow copy of ``materials`` with merged, tagged packs and warnings.
    """
    merged = {**materials, "packs": dict(materials.get("packs") or {})}
    warnings = list(merged.get("warnings") or [])
    merged["warnings"] = warnings
    # A metric revision recalled under either pack is the drift baseline for
    # the adopted revision, regardless of which pack the adopted copy is in.
    recalled_revisions = {m.get("metric_key"): m.get("revision_id")
                          for pack in ("metrics_candidates", "metrics_selected")
                          for m in merged["packs"].get(pack) or []}
    for key, (identity, version) in _ADOPTED_PACKS.items():
        adopted = public.get(key) or []
        if not adopted:
            continue
        items = list(merged["packs"].get(key) or [])
        positions = {item.get(identity): index for index, item in enumerate(items)}
        for source in adopted:
            if source.get("inherited_candidate"):
                # Recall-only candidates are shared discovery, not a commitment.
                # Fresh task recall wins when it has the same identity.
                if key == "metrics_candidates" and any(
                        item.get(identity) == source.get(identity)
                        for item in merged["packs"].get("metrics_selected") or []):
                    continue
                if source.get(identity) not in positions:
                    positions[source.get(identity)] = len(items)
                    items.append(source)
                elif items[positions[source.get(identity)]].get(version) != source.get(version):
                    warnings.append(f"{key}:{source.get(identity)} 父候选版本 {source.get(version)} 与子召回版本 "
                                    f"{items[positions[source.get(identity)]].get(version)} 不同；保留子召回版本，执行前核对")
                continue
            tagged = {**source, "planning_adopted": True}
            index = positions.get(source.get(identity))
            if index is None:
                positions[source.get(identity)] = len(items)
                items.append(tagged)
                recalled_version = None
            else:
                recalled_version = items[index].get(version)
                items[index] = tagged
            if key.startswith("metrics_"):
                recalled_version = recalled_revisions.get(source.get("metric_key"))
            if recalled_version is not None and recalled_version != source.get(version):
                note = (f"{key}:{source.get(identity)} 规划采用版本 {source.get(version)} "
                        f"与本次召回版本 {recalled_version} 不一致；保留采用版本作为来源，执行前核对现行发布状态与适用范围")
                if note not in warnings:
                    warnings.append(note)
        merged["packs"][key] = items
    for key in ("schema_tables", "schema_outline"):
        items = list(merged["packs"].get(key) or [])
        identities = {(table.get("source_id"), table.get("table")) for table in items}
        items.extend(table for table in public.get(key, [])
                     if (table.get("source_id"), table.get("table")) not in identities)
        merged["packs"][key] = items
    # An adopted published metric is a caliber commitment, not an exploration
    # candidate: drop the untagged duplicate so the model sees one object.
    selected_keys = {m.get("metric_key") for m in merged["packs"].get("metrics_selected") or []
                     if m.get("planning_adopted")}
    if selected_keys:
        merged["packs"]["metrics_candidates"] = [
            m for m in merged["packs"].get("metrics_candidates") or []
            if m.get("planning_adopted") or m.get("metric_key") not in selected_keys]
    if merged["packs"].get("ontology_context"):
        from ..semantic.workbench import attach_context

        try:
            attach_context(merged)
        except Exception as exc:  # noqa: BLE001 — omit stale optional context before new model material
            merged["packs"].pop("ontology_context", None)
            warnings.append(f"ontology_context_unavailable:{type(exc).__name__}")
    return merged


def finish(body: dict, *, _rebuild: bool = False) -> dict:
    """Check evidence coverage and materialize assumption disclosures without new SQL."""
    from .evidence import available, refresh, usable, replaced

    invalidated = refresh(body["analysis_id"])
    with task_store.mutate(body["analysis_id"]) as state:
        if (state["status"] != "running" and not invalidated and not _rebuild
                and (state.get("report") or {}).get("validation") != "invalidated"
                and not (body.get("report_spec") is not None
                         and (state.get("report") or {}).get("validation") != "passed")):
            return state["report"] or {"status": state["status"]}
        from .report_contract import answered_goal_ids, normalize_evidence_refs, goal_coverage

        report_spec = body["report_spec"] if "report_spec" in body else state.get("report_spec")
        report_spec = report_spec or {}
        if report_spec:
            report_spec, _, errors = normalize_evidence_refs(report_spec, state)
            if errors:
                raise ValueError("; ".join(errors))
        if "report_spec" in body or report_spec:
            state["report_spec"] = report_spec
        goals = effort.required_goals(state)
        from .planning_stage import gap_resolved
        evidence = available(state)
        covered = {g for t in state["tasks"].values() if usable(t)
                   for g in t["spec"]["goal_ids"]}
        unfinished = [t["spec"]["task_id"] for t in state["tasks"].values()
                      if effort.required(state, t["spec"]) and not usable(t) and not replaced(state, t["spec"]["task_id"])
                      and not gap_resolved(state, t["spec"]["task_id"])]
        status = "partial" if goals - covered or unfinished else "completed"
        from .perspectives import coverage

        breadth = coverage(state, report_spec.get("sections", []))
        covered.update(g for view in breadth["items"] if view["status"] == "answered" for g in view["goal_ids"])
        covered.update(answered_goal_ids(report_spec, goals, set(evidence)))
        goal_state = goal_coverage(state, report_spec, covered, unfinished)
        status = "partial" if goal_state["has_gap"] else "completed"
        # Perspective IDs describe report coverage, not semantic correctness.
        # Missing author-supplied tracking labels must not block delivery or
        # downgrade otherwise complete task evidence.
        if report_spec.get("status") == "partial":
            status = "partial"
        if not evidence:
            status = "failed"
            goal_state["missing_goals"] = sorted(goals)
            goal_state["unconfirmed_goals"] = []
        report = {"status": status, "summary": str(body.get("summary") or ""),
                  "missing_goals": goal_state["missing_goals"],
                  "unconfirmed_goals": goal_state["unconfirmed_goals"], "unfinished_tasks": unfinished,
                  "perspectives": breadth,
                  "assumptions": list(state["assumptions"].values()),
                  "evidence": [t["result"] for t in evidence.values()],
                  "delivery_status": "not_sent"}
        if state.get("report_recovery"):
            report["recovery"] = state["report_recovery"]
        state.update(status=status, report=report, phase="delivered")
        for task in state["tasks"].values():
            if task["status"] in {"planned", "running", "repairing", "interrupted"}:
                task["status"] = "cancelled"
        budget.event(state, "delivery", "report_checked", report=report)
    folder = _artifact_dir(body["analysis_id"], "report").parent
    from .trace_view import sanitize

    snapshot = sanitize(task_store.get(body["analysis_id"]))
    snapshot.pop("attempts", None)
    snapshot["evidence"] = report["evidence"]
    target = folder / "analysis.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    temporary.replace(target)
    # The report resolver's session binding is part of the native lifecycle,
    # not a legacy pointer: always point at an owned protocol-v1 snapshot.
    if snapshot.get("session_id"):
        pointer = folder.parent / "by-session" / (hashlib.sha256(snapshot["session_id"].encode()).hexdigest() + ".json")
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pending = pointer.with_suffix(".tmp")
        pending.write_text(json.dumps({"analysis_id": body["analysis_id"], "manifest_path": str(target)}), "utf-8")
        pending.replace(pointer)
    report["manifest_path"] = str(target)
    report["analysis_id"] = body["analysis_id"]
    with task_store.mutate(body["analysis_id"]) as state:
        state["report"] = report
    return report


def _refresh_finished_report(analysis_id: str) -> dict:
    state = task_store.get(analysis_id)
    previous = state.get("report") or {}
    spec = state.get("report_spec")
    # Older sessions persist the renderer input beside the owned snapshot.
    if spec is None:
        folder = _artifact_dir(analysis_id, "report").parent
        for name in ("report_input.json", "report_spec.json"):
            path = folder / name
            if path.is_file():
                spec = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(spec, dict):
                    raise ValueError("saved report spec must be an object")
                break
    return finish({"analysis_id": analysis_id, "summary": previous.get("summary", ""),
                   "report_spec": spec or {}}, _rebuild=True)


def check_delivery_versions(analysis_id: str) -> dict:
    """Reject stale report delivery even when publication changes after rendering."""
    from .evidence import refresh, results

    if refresh(analysis_id):
        _refresh_finished_report(analysis_id)
        raise ValueError("evidence changed before delivery; rebuild from current evidence")
    state = task_store.get(analysis_id)
    report = state.get("report") or {}
    if report.get("validation") == "invalidated" or (any(
            result.get("quality") == "stale" for task in state["tasks"].values() for result in results(task))
            and (report.get("validation") != "passed" or not report.get("html_path"))):
        raise ValueError("report evidence is invalidated")
    return report


def render_report(analysis_id: str, report_spec: dict) -> dict:
    """Use the existing report renderer and verifier; no second report implementation."""
    import os
    import subprocess
    import sys

    from .evidence import refresh
    from .report_validation import chart_requirement_errors, report_gate

    if refresh(analysis_id):
        # Recompute coverage and snapshot with stale results excluded.
        _refresh_finished_report(analysis_id)
    state = task_store.get(analysis_id)
    report = state.get("report")
    if not report or not report.get("manifest_path"):
        raise ValueError("finish data collection before rendering a report")
    folder = Path(report["manifest_path"]).parent
    spec = {**report_spec, "report_type": "analysis", "analysis_id": analysis_id,
            "manifest_path": report["manifest_path"]}
    from .report_contract import normalize_evidence_refs

    spec, _, normalization_errors = normalize_evidence_refs(spec, state)
    if normalization_errors:
        raise ValueError("; ".join(normalization_errors))
    # Structural coverage cannot overrule the model's explicit semantic gap.
    spec["status"] = "partial" if report.get("status") != "completed" or spec.get("status") == "partial" else "completed"
    gate = report_gate(spec, state, verify_versions=True)
    if not gate["ok"]:
        raise ValueError("report_gate failed: " + json.dumps(gate, ensure_ascii=False))
    presentation_errors = chart_requirement_errors(spec, state)
    if presentation_errors:
        raise ValueError("; ".join(presentation_errors))
    input_file = folder / "report_input.json"
    input_file.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    script = Path(get_user_workspace_dir()).joinpath(*AGENT_SKILLS_PARTS, "dw-report", "scripts", "dw_report.py")
    if not script.is_file():
        raise RuntimeError("dw-report skill is not installed")
    env = dict(os.environ, JIUWENSWARM_WORKSPACE_ID=state["workspace_id"],
               JIUWENSWARM_SESSION_ID=state.get("session_id", ""), PYTHONUTF8="1")
    output = folder / "report.html"
    markdown = folder / "report.md"
    command = [sys.executable, str(script), "render", "--spec", str(input_file),
               "--html", str(output), "--md", str(markdown)]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    if completed.returncode:
        raise ValueError((completed.stderr or completed.stdout)[-2000:])
    # render includes the spec, evidence and HTML checks. Keep file existence
    # and live publication checks here without starting a second verifier.
    if not output.is_file() or not output.stat().st_size:
        raise ValueError("HTML report is missing or empty")
    if not markdown.is_file() or not markdown.read_text(encoding="utf-8").strip():
        raise ValueError("Markdown report is missing or empty")
    # Publication can change while the renderer is running. Do not publish paths
    # until the same live policy accepts the final evidence again.
    if refresh(analysis_id):
        _refresh_finished_report(analysis_id)
        raise ValueError("evidence changed during report rendering; rebuild from current evidence")
    with task_store.mutate(analysis_id) as current:
        # Reuse the validated report's actual conclusions for the final chat
        # receipt, without an extra inference or exposing local paths as prose.
        saved_spec = json.loads((folder / "report_spec.json").read_text(encoding="utf-8-sig"))
        conclusions = [item.get("text", "") for item in saved_spec.get("summary", []) if isinstance(item, dict)]
        if not conclusions:
            conclusions = [item.get("conclusion", "") for item in saved_spec.get("sections", []) if isinstance(item, dict)]
        answer_summary = "\n\n".join(str(text).strip() for text in conclusions[:3] if str(text).strip())
        if (current.get("report_recovery") or {}).get("exhausted"):
            answer_summary = "本报告含待核验部分，已逐节标明核验缺口，相关草稿不作为已证实结论。\n\n" + answer_summary
        current["report"].update(html_path=str(output), md_path=str(markdown), validation="passed",
                                 delivery_status="rendered", answer_summary=answer_summary, status=gate["status"])
        current["status"] = gate["status"]
        budget.event(current, "delivery", "artifact_verified", html_path=str(output), md_path=str(markdown))
    return {**report, "status": gate["status"], "html_path": str(output), "md_path": str(markdown), "validation": "passed",
            "delivery_status": "rendered", "answer_summary": answer_summary}


def budget_report(analysis_id: str, reason: str) -> dict:
    """Preserve evidence when report generation fails; never send a stitched report."""
    from .evidence import refresh

    invalidated = refresh(analysis_id)
    if reason != "model_returned_no_deliverable":
        state = task_store.get(analysis_id)
        if state["status"] != "running":
            if invalidated or (state.get("report") or {}).get("validation") == "invalidated":
                return _refresh_finished_report(analysis_id)
            return state.get("report") or {"status": state["status"]}
        with task_store.mutate(analysis_id) as current:
            lifecycle.transition(current, reason)
        return lifecycle.checkpoint(task_store.get(analysis_id))
    summary = "报告整理未能完成，已保留取得的数据和证据，尚未生成可交付报告。"
    finish({"analysis_id": analysis_id, "summary": summary, "report_spec": {"status": "partial"}}, _rebuild=True)
    with task_store.mutate(analysis_id) as current:
        current["report"]["stop_reason"] = reason
        current["report"]["generation_error"] = "model_returned_no_deliverable"
        budget.event(current, "delivery", "report_generation_failed", reason=reason)
        return dict(current["report"])
