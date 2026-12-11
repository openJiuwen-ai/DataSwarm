# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Make the origin of business requirements explicit without inventing constraints."""
from __future__ import annotations

#: 任务因数据地图（语义快照）更新而无法继续时，写进任务错误里的说明。
SNAPSHOT_CHANGED = "语义快照已变更，不能沿用旧字段上下文执行"
#: 这种情况不属于不能换工具绕过的安全边界：流程内的任务无法继续，Agent 可以结束分析后自行取数。
SNAPSHOT_CHANGED_NEXT_ACTION = (
    "数据地图已更新，本分析中依据旧地图的任务无法继续，已返回的结果仍可用。"
    "尚有在途任务先用fetch-run收取；然后调用finish结束当前分析（只传summary），改用取数技能自行完成剩余问题。"
)


def snapshot_changed(state: dict) -> bool:
    """判断是否有任务因数据地图更新而终止。"""
    return any((task.get("last_error") or {}).get("reason") == "revocation"
               and task["last_error"].get("detail") == SNAPSHOT_CHANGED
               for task in (state.get("tasks") or {}).values())


def question_anchor(state: dict) -> dict:
    """Remind the coordinator of the original question at decision boundaries."""
    request = state.get("request") or state.get("intent") or {}
    return {"question_raw": request.get("question_raw", "")}


def acceptance_ledger(state: dict) -> list[dict]:
    """Summarize necessary work for synthesis without enforcing report wording."""
    from . import effort
    from .evidence import replaced

    ledger = []
    for task_id in sorted(state.get("tasks") or {}):
        task = state["tasks"][task_id]
        spec = task["spec"]
        if not effort.required(state, spec) or replaced(state, task_id):
            continue
        completion = task.get("completion") or {}
        ledger.append({"task_id": task_id, "scope": spec.get("scope", "core"),
                       "status": task["status"], "completion": completion.get("status", "pending"),
                       "acceptance": list(spec.get("acceptance") or [spec.get("expected_output", "")]),
                       "remaining_questions": list(completion.get("remaining_questions") or [])})
    return ledger


def business_basis(state: dict, task: dict, materials: dict) -> dict:
    """Separate user requirements, published definitions and coordinator choices."""
    intent, spec = state["intent"], task["spec"]
    definitions = []
    for pack in ("glossary", "metrics_selected", "metrics_candidates", "knowledge_rules", "knowledge_assets"):
        for item in materials.get("packs", {}).get(pack, []):
            definitions.append({"ref": item.get("metric_key") or item.get("term_id") or item.get("asset_id"),
                                "kind": pack, "planning_adopted": bool(item.get("planning_adopted")),
                                "origin": "published_definition"})
    # Prose in a task brief is never promoted to user instruction by its field name.
    return {"user": {"question_raw": intent["question_raw"], "conditions": intent.get("conditions", {})},
            "definitions": definitions,
            "coordinator": {"constraints": spec.get("constraints", []),
                            "expected_output": spec["expected_output"], "proposed_goals": intent["goals"],
                            "acceptance": spec.get("acceptance") or [spec["expected_output"]],
                            "required_outputs": spec.get("required_outputs", []),
                            "exploration_authority": "parent_only",
                            "goal_basis": intent.get("goal_basis", {}),
                            "scope": spec.get("scope", "core"), "requirement_basis": spec.get("requirement_basis", "")},
            "assumptions": [d for d in state.get("assumptions", {}).values()
                            if spec["task_id"] in d["affected_tasks"]],
            "defaults": intent.get("defaults", [])}


def progress(task: dict) -> dict:
    """Project independent execution, business completion and evidence usability."""
    from .evidence import results, valid

    records = results(task)
    completion = task.get("completion") or {}
    return {"execution": task["status"], "completion": completion.get("status", "pending"),
            "remaining_questions": completion.get("remaining_questions", []),
            "valid_results": sum(valid(r) for r in records),
            "qualified_results": sum(valid(r) and r["quality"] == "qualified" for r in records)}


def parent_feedback(state: dict) -> str:
    """Keep authoritative completion changes beside the latest tool response."""
    import json
    from .behavior_policy import decision_hint, selection

    pending = [key for key, task in state["tasks"].items()
               if task["status"] in {"running", "repairing", "interrupted"}]
    return json.dumps({"analysis_id": state["analysis_id"], "revision": state.get("revision"),
        "phase": state.get("phase", "exploring"), **selection(state),
        "pending_task_ids": pending,
        "tasks": {key: {"status": task["status"], "completion": task.get("completion"),
                        "acceptance_result": task.get("acceptance_result")} for key, task in state["tasks"].items()},
        "next_action": "综合已返回结论；仍有在途任务才fetch-run等待，可finish提前收尾。" if pending else
                       "没有在途任务，不再fetch-run。" + (decision_hint(state) if state.get("behavior_policy_version") else
                       "综合业务答案并finish；进一步探索先review-core。")}, ensure_ascii=False)


def task_summary(task: dict) -> dict:
    """Expose each result once; completed answers supersede interim findings."""
    from .contracts import TaskBrief
    from .evidence import results
    from .result_tools import model_record

    completion = task.get("completion")
    return {"spec": {key: value for key, value in task["spec"].items() if key in TaskBrief.model_fields},
            "status": task["status"], "results": [{**model_record(r), "artifact": r.get("artifact")}
                                                for r in results(task)],
            "completion": completion, "last_error": task.get("last_error"), "progress": progress(task),
            **({"completion_candidate": task["completion_candidate"]} if task.get("completion_candidate") else {}),
            "findings": [] if completion and completion.get("status") == "completed" else task.get("findings", []),
            "acceptance_result": task.get("acceptance_result")}


def model_feedback(value):
    """Compact new tool results before publication, without changing durable evidence."""
    if isinstance(value, list):
        return [model_feedback(item) for item in value]
    if not isinstance(value, dict):
        return value
    from .result_tools import model_record

    if "evidence_id" in value and "artifact_hash" in value and "columns" in value:
        return model_record(value)
    # Evidence is part of finish's public result contract. Compact its records
    # through the same projection, but never discard the collection itself.
    result = {key: model_feedback(item) for key, item in value.items()}
    if result.get("results") and isinstance(result.get("result"), dict):
        if any(item.get("evidence_id") == result["result"].get("evidence_id")
               for item in result["results"] if isinstance(item, dict)):
            # Keep the compatibility pointer without copying the last table twice.
            result["result"] = {"evidence_id": result["result"].get("evidence_id")}
    return result


def _result_index(record: dict) -> dict:
    """Keep discoverable evidence metadata; SQL and row values remain in owned artifacts."""
    return {key: record[key] for key in (
        "evidence_id", "artifact", "kind", "columns", "row_count", "quality", "authoritative",
        "limitations", "data_scope", "input_evidence_refs", "selected_metrics", "invalidation_reasons")
        if key in record}


def parent_task_feedback(state: dict, entry: dict) -> dict:
    """Return conclusions and a result index before immutable parent publication."""
    from .evidence import results

    task = state["tasks"][entry["task_id"]]
    receipt = dict(entry)
    records = entry.get("results") or results(task)
    if records:
        receipt["results"] = [_result_index(record) for record in records]
    if entry.get("result"):
        receipt["result"] = ({"evidence_id": entry["result"]["evidence_id"]} if records
                             else _result_index(entry["result"]))
    completion = task.get("completion")
    if completion and entry.get("status") == "completed":
        receipt["completion"] = completion
        if completion.get("status") == "completed":
            receipt.pop("findings", None)
        else:
            receipt["findings"] = task.get("findings") or entry.get("findings", [])
    elif task.get("completion_candidate"):
        receipt["completion_candidate"] = task["completion_candidate"]
        receipt["findings"] = task.get("findings") or entry.get("findings", [])
    return receipt


def parent_report_feedback(receipt: dict) -> dict:
    """Keep finish status, paths and validation feedback without repeating evidence data."""
    if "evidence" not in receipt:
        return receipt
    return {**receipt, "evidence": [_result_index(record) for record in receipt["evidence"]]}


def runtime_status(state: dict, *, pending: bool = False) -> dict:
    """Keep the volatile tail to control state; business evidence stays in receipts."""
    from .effort import resources
    from .behavior_policy import decision_hint, selection
    from .evidence import results

    tasks = {}
    for key, task in state["tasks"].items():
        completion = task.get("completion") or {}
        item = {"status": task["status"], "completion": completion.get("status", "pending"),
                "evidence": [{"id": r["evidence_id"], "quality": r.get("quality")}
                             for r in results(task) if r.get("evidence_id")]}
        if completion.get("remaining_questions"):
            item["remaining_questions"] = completion["remaining_questions"]
        if task.get("last_error"):
            item["last_error"] = {"reason": task["last_error"].get("reason")}
        if task.get("needs_revision"):
            item["draft_errors"] = task.get("validation_errors", [])
        tasks[key] = item
    phase = state.get("phase", "exploring")
    if snapshot_changed(state):
        next_action = SNAPSHOT_CHANGED_NEXT_ACTION
    elif phase == "closing":
        next_action = "仅整理已有证据；在途任务fetch-run收尾，然后正常finish报告。禁止新查询或规划。"
    elif pending:
        next_action = "fetch-run收取在途结果；已充分可finish，不重复启动。"
    elif not tasks:
        if state.get("context") is None:
            next_action = "context重试公共召回。"
        elif state.get("intent") is None:
            next_action = "结合公共语义，首次submit-plan一并提交intent和计划；意图保存后不可修改。"
        else:
            next_action = "公共语义见start/context回执；submit-plan规划。"
    elif any(t["status"] == "planned" for t in tasks.values()):
        next_action = "按必要缺口dispatch或修订草案；已有答案充分可finish。"
    elif any(t["status"] in {"running", "repairing", "interrupted"} for t in tasks.values()):
        next_action = "fetch-run续跑已有任务；不要重建任务。"
    else:
        next_action = "结论与证据见已返回回执，充分则finish；补充探索先review-core。"
        if state.get("behavior_policy_version"):
            next_action = decision_hint(state)
    result = {"analysis_id": state["analysis_id"], "status": state["status"], "phase": phase,
              **selection(state),
              "planning_stage": state.get("planning_stage", "core"), "tasks": tasks,
              "resources": {key: value for key, value in resources(state).items() if key in {
                  "remaining_query_attempts", "remaining_model_calls", "remaining_sql", "remaining_tasks",
                  "remaining_seconds", "close_optional_exploration", "sql_budget_scope",
                  "max_sql_per_task", "task_sql_usage", "model_token_budget_scope"}}, "next_action": next_action}
    if state.get("closing_reason"):
        result["closing_reason"] = state["closing_reason"]
    if state.get("report_recovery"):
        recovery = state["report_recovery"]
        result["report_revision"] = {key: recovery.get(key) for key in (
            "failed_submissions", "max_revisions", "exhausted", "last_errors")}
    return result
