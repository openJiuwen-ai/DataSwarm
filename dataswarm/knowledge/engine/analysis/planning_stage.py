# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Require a parent synthesis of core work before supplementary exploration."""
from __future__ import annotations

from . import effort, evidence, task_store
from .contracts import CoreReview


def core_ids(state: dict) -> set[str]:
    """Return actual necessary tasks, excluding explicitly replaced history."""
    return {key for key, task in state["tasks"].items()
            if effort.required(state, task["spec"]) and not evidence.replaced(state, key)}


def exploration_ready(state: dict) -> bool:
    """A cited answer alone cannot open exploration; require current core review."""
    review = state.get("core_review")
    ids = core_ids(state)
    if not review or not ids or set(review["task_ids"]) != ids or review["answer"]["remaining_questions"]:
        return False
    planned_goals = {goal for key in ids for goal in state["tasks"][key]["spec"]["goal_ids"]}
    if effort.required_goals(state) - planned_goals:
        return False
    return _core_satisfied(state, ids) and set(
        review["answer"]["evidence_refs"]) <= set(evidence.available(state))


def _core_satisfied(state: dict, ids: set[str]) -> bool:
    resolved = {task["spec"].get("fills_gap") for task in state["tasks"].values() if evidence.usable(task)} - {"", None}
    for key in ids:
        task = state["tasks"][key]
        if evidence.usable(task):
            continue
        gaps = set((task.get("completion") or {}).get("remaining_questions", []))
        if not gaps or not gaps <= resolved:
            return False
    return True


def gap_resolved(state: dict, task_id: str) -> bool:
    """Only an accepted parent review and valid supplement can cover a partial task."""
    review = state.get("core_review") or {}
    if not review or review["answer"]["remaining_questions"] or task_id not in review["task_ids"]:
        return False
    task = state["tasks"][task_id]
    if (task.get("completion") or {}).get("status") != "partial":
        return False
    gaps = set(task["completion"].get("remaining_questions", []))
    resolved = {t["spec"].get("fills_gap") for t in state["tasks"].values() if evidence.usable(t)}
    return bool(gaps and gaps <= resolved and set(review["answer"]["evidence_refs"]) <= set(evidence.available(state)))


def review(body: dict) -> dict:
    """Save the parent's explicit synthesis after core tasks have returned."""
    from . import budget_service as budget, lifecycle

    state = lifecycle.refresh(body["analysis_id"])
    if state.get("phase") == "closing":
        return lifecycle.checkpoint(state)
    value = CoreReview.model_validate(body["core_review"]).model_dump()
    with task_store.mutate(body["analysis_id"]) as current:
        budget.active(current)
        if current.get("phase") == "closing":
            return lifecycle.checkpoint(current)
        ids = core_ids(current)
        if not ids or set(value["task_ids"]) != ids:
            raise ValueError(f"core_review.task_ids: expected={sorted(ids)}, actual={value['task_ids']}；"
                             "必须包含当前全部必要core任务；只修任务ID，不重建计划")
        pending = [key for key in ids if current["tasks"][key]["status"] in {
            "planned", "running", "repairing", "interrupted"} or current["tasks"][key].get("worker_execution")]
        if pending:
            raise ValueError(f"core_review: tasks have not returned: {sorted(pending)}；"
                             "先fetch-run收取在途结果，不重复启动或新增任务")
        available = evidence.available(current)
        refs = set(value["answer"]["evidence_refs"])
        if not refs <= set(available) or not any(available[ref]["spec"]["task_id"] in ids
                                               for ref in evidence.lineage_refs(refs, available)):
            raise ValueError(f"core_review.answer.evidence_refs: invalid={sorted(refs - set(available))}，"
                             f"available_core_evidence={sorted(ref for ref, owner in available.items() if owner['spec']['task_id'] in ids)}；"
                             "引用实际支持核心答案的证据，不猜造ID")
        inherited_gaps = []
        if not value["answer"]["remaining_questions"] and not _core_satisfied(current, ids):
            gaps = [gap for key in sorted(ids) if not evidence.usable(current["tasks"][key])
                    for gap in (current["tasks"][key].get("completion") or {}).get("remaining_questions", [])]
            inherited_gaps = list(dict.fromkeys(gaps))
            value["answer"]["remaining_questions"] = inherited_gaps
        planned_goals = {goal for key in ids for goal in current["tasks"][key]["spec"]["goal_ids"]}
        uncovered_goals = sorted(effort.required_goals(current) - planned_goals)
        current["core_review"] = value
        current["current_answer"] = value["answer"]
        current["planning_stage"] = "supplementary" if exploration_ready(current) else "core"
        budget.event(current, "interpretation", "core_reviewed", review=value, planning_stage=current["planning_stage"])
        from .behavior_policy import decision_hint, selection
        from .handoff import acceptance_ledger, question_anchor

        anchor = question_anchor(current)
        return {"ok": True, "planning_stage": current["planning_stage"], "current_answer": value["answer"],
                "question_anchor": anchor, "acceptance_ledger": acceptance_ledger(current),
                **selection(current),
                "inherited_remaining_questions": inherited_gaps, "uncovered_goals": uncovered_goals,
                "incomplete_task_ids": sorted(key for key in ids if not evidence.usable(current["tasks"][key])),
                "next_action": (("对照原问题判断是否仍需探索。" + decision_hint(current))
                                if current.get("behavior_policy_version") else
                                "核心答案已综合；对照原问题与验收对账单判断是否仍需探索，充分即finish。")
                if current["planning_stage"] == "supplementary"
                else "根据已有remaining_questions、incomplete_task_ids及uncovered_goals审阅真实缺口，或partial交付；"
                     "不得新增探索；服务不从任务名称生成业务缺口。"}
