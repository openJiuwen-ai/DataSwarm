# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project authorized task data for a host worker without invoking a model."""
from __future__ import annotations

from . import budget_service as budget, fetch_service as fetch, lifecycle, task_store
from .contracts import TaskSpec


def prepare_worker(body: dict) -> dict:
    """Prepare the same task-scoped business context for the host executor."""
    analysis_id, task_id = body["analysis_id"], body["task_id"]
    state = lifecycle.refresh(analysis_id)
    task = budget.active(state, task_id, body["lease"])
    from .data_products import bind_inputs

    bind_inputs(body)
    state = task_store.get(analysis_id)
    task = budget.active(state, task_id, body["lease"])
    if task.get("context") is not None:
        spec = TaskSpec.model_validate(task["spec"])
        materials = {"task": task["spec"],
                     "materials": fetch.merged_materials(task["context"], fetch.relevant_public_context(state, spec)),
                     "assumptions": [d for d in state["assumptions"].values() if task_id in d["affected_tasks"]]}
    elif state.get("phase") == "closing":
        # Closing workers use already-owned evidence, never retrieve more semantics.
        materials = {"task": task["spec"], "materials": state.get("context") or {}}
        with task_store.mutate(analysis_id) as current:
            current["tasks"][task_id]["context"] = current.get("context") or {}
    else:
        # The lease identifies the task generation: a revised draft is
        # re-dispatched under a new lease and must not collide with the
        # previous generation's prepare attempt fingerprint.
        materials = fetch.prepare({**body, "attempt_id": f"worker-{task_id}-{body['lease']}-prepare"})
    if materials.get("status") in {"completed", "failed", "revise_plan"}:
        return materials
    if materials.get("materials"):
        materials["materials"] = fetch.model_materials(materials["materials"])
    # Preserve the original request across isolation, so a lossy task summary
    # cannot silently replace the user's conditions. Do not copy chat history.
    materials["request"] = {key: state["intent"].get(key) for key in
                            ("question_raw", "goals", "conditions", "defaults")}
    if state.get("phase") == "closing" and not task.get("results") and not task.get("result"):
        return fetch._reject(body, "delivery_checkpoint", "本任务无有效成果可整理；主Agent保留必要缺口并汇总其他任务")
    # 多源开放探索（2026-11-28 设计）：worker 不再绑定单源执行环境——
    # 每源一行概要（source_id/type/dialect）随任务下发，完整环境（capabilities/
    # identifier_quote 等）在该源首次探查/执行时由响应自然带回（按需加载）；
    # 结构型源（不可查询）的拒绝移到执行时刻按实际目标源判定
    from ..datasource import store as source_store
    from dataswarm.knowledge.engine.common import workspace_context
    from dataswarm.knowledge.engine.access.dialect_registry import db_type_of_ref, sqlglot_dialect

    environment: dict = {"sources": [], "mode": "multi_source_on_demand"}
    for row in source_store.list_sources_readonly(
            workspace_id=workspace_context.current_workspace().workspace_id or None):
        if not row.get("enabled"):
            continue
        try:
            dialect = sqlglot_dialect(db_type_of_ref(str(row.get("db_ref") or "")))
        except Exception:  # noqa: BLE001 —— 单源方言解析失败不拦清单
            dialect = ""
        environment["sources"].append({"source_id": row.get("source_id"),
                                       "type": row.get("source_type"), "dialect": dialect})
    if not environment["sources"]:
        return fetch._reject(body, "cannot_execute",
                             "当前工作空间没有已注册数据源；先注册数据源再发起取数任务")
    return {"initial": materials, "environment": environment}


def project_materials(state: dict, task_id: str, materials: dict, environment: dict,
                      remaining: float, closing: bool) -> dict:
    """Project fresh task materials before append-only dialogue synchronization."""
    task = state["tasks"][task_id]
    spec = TaskSpec.model_validate(task["spec"])
    materials["task"] = task["spec"]
    materials["materials"] = fetch.model_materials(fetch.merged_materials(
        task["context"], fetch.relevant_public_context(state, spec)))
    from .handoff import business_basis

    materials["business_basis"] = business_basis(state, task, materials["materials"])
    materials["execution_environment"] = environment
    materials["computation_docs"] = [{key: doc[key] for key in ("algorithm", "documentation")}
                                     for doc in task.get("computation_docs", {}).values()]
    materials["pending_computation"] = task.get("pending_computation")
    materials["findings"] = [] if task.get("completion") else task.get("findings", [])
    materials["remaining_seconds_for_fetch"] = round(remaining)
    from .effort import resources

    materials["analysis_resources"] = resources(state, task_id=task_id)
    materials["settlement_only"] = closing
    materials["required_outputs"] = [output.model_dump() for output in spec.required_outputs]
    from .result_tools import catalog, model_record

    materials["query_results"] = [model_record(r) for r in task.get("results") or []]
    materials["input_bindings"] = task.get("input_bindings", [])
    materials["output_requirements"] = [p["spec"] for p in state.get("data_products", {}).values()
                                         if p["spec"]["producer_task_id"] == task_id]
    materials["physical_evidence"] = task.get("evidence_requests") or []
    materials["last_error"] = task.get("last_error")
    materials["pending_empty"] = task.get("empty_result")
    from .evidence import results as task_results
    materials["result_catalog"] = catalog(state)
    dependencies = {}
    for key in spec.depends_on:
        dependency = state["tasks"][key]
        while dependency.get("replacement_id"):
            dependency = state["tasks"][dependency["replacement_id"]]
        dependencies[key] = {"completion": dependency.get("completion"),
                             "results": [model_record(r) for r in task_results(dependency)]}
    materials["dependencies"] = dependencies
    materials["assumptions"] = [d for d in state["assumptions"].values() if task_id in d["affected_tasks"]]
    materials.setdefault("sql_examples", [])
    return materials
