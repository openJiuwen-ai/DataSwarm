# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Analysis scope and server-owned resource profiles."""
from __future__ import annotations

from .contracts import BudgetLimits

POLICY_VERSION = "effort-v5"
PROFILES = {
    "quick": {"max_tasks": 2, "max_sql": 8, "max_model_calls": 32,
              "max_model_tokens": 1200000, "max_task_rounds": 16, "wall_seconds": 600},
    "standard": {},
    "deep": {"max_tasks": 5, "max_sql": 32, "max_model_calls": 100,
             "max_model_tokens": 6000000, "max_task_rounds": 48, "wall_seconds": 1800},
}


def resolve(name: str = "standard", overrides: dict | None = None) -> BudgetLimits:
    """Resolve a profile; explicit native API limits remain an operator override."""
    if name not in PROFILES:
        raise ValueError("analysis_effort must be quick, standard or deep")
    return BudgetLimits.model_validate({**PROFILES[name], **(overrides or {})})


def required_goals(state: dict) -> set[str]:
    """Exclude coordinator exploration from the user's completion requirements."""
    intent = state.get("intent") or {}
    optional = set(intent.get("optional_goal_ids", []))
    optional.update(key for key, basis in intent.get("goal_basis", {}).items()
                    if basis["origin"] == "exploration")
    return {f"g{i+1}" for i in range(len(intent.get("goals", [])))} - optional


def required(state: dict, spec: dict) -> bool:
    """A model's optional investigation cannot become a delivery blocker."""
    return bool(spec.get("required", True) and spec.get("scope", "core") == "core"
                and ("goal_ids" not in spec or set(spec["goal_ids"]) & required_goals(state)))


def promote_uncovered_tasks(state: dict) -> list[str]:
    """Keep declared user goals from being covered only by unscheduled core tasks.

    Optional alternatives remain optional when a required task already covers
    their goal. Only unexecuted core tasks can be promoted; exploration is untouched.
    """
    tasks = state["tasks"]
    covered = {goal for task in tasks.values() if required(state, task["spec"])
               and task["status"] != "cancelled" for goal in task["spec"].get("goal_ids", [])}
    missing = required_goals(state) - covered
    promoted = []
    for key, task in tasks.items():
        spec = task["spec"]
        if (task["status"] == "planned" and spec.get("scope", "core") == "core"
                and not task.get("needs_revision") and missing.intersection(spec.get("goal_ids", []))):
            spec["required"] = True
            missing.difference_update(spec["goal_ids"])
            promoted.append(key)
    return promoted


def resources(state: dict, *, task_id: str = "") -> dict:
    """Compact remaining resources and early-close guidance for both agents."""
    import time

    limits, usage = state["limits"], state["usage"]
    query_limit = limits.get("max_query_attempts")
    queries = max(0, query_limit - usage.get("query_attempts", 0)) if query_limit is not None else None
    calls = max(0, limits["max_model_calls"] - usage["model_calls"])
    task_scope = state.get("sql_budget_scope") == "task"
    from .budget_service import task_sql_used

    sql_used = task_sql_used(state, task_id) if task_scope and task_id else usage.get("sql", 0)
    sql = max(0, limits.get("max_sql", 100) - sql_used) if not task_scope or task_id else None
    from .behavior_policy import decision_hint, selection

    return {**selection(state),
            "model_token_budget_scope": "analysis",
            "phase": state.get("phase", "exploring"), "closing_reason": state.get("closing_reason", ""),
            "remaining_query_attempts": queries, "remaining_model_calls": calls,
            "remaining_sql": sql,
            "sql_budget_scope": "task" if task_scope else "analysis",
            **({"max_sql_per_task": limits["max_sql"], "task_sql_usage": {
                key: {"used": task_sql_used(state, key), "limit": limits["max_sql"],
                      "remaining": max(0, limits["max_sql"] - task_sql_used(state, key))}
                for key in state["tasks"]}} if task_scope else {}),
            "remaining_tasks": max(0, limits["max_tasks"] - len(state["tasks"])),
            "remaining_seconds": round(max(0, state["deadline"] - time.time())),
            "budget_scope": "exploration",
            "closing_runtime": "conversation_timeout" if state.get("phase") == "closing" else None,
            "close_optional_exploration": (queries is not None and queries <= query_limit * .25)
                or (sql is not None and sql <= limits.get("max_sql", 100) * .25)
                or calls <= limits["max_model_calls"] * .25,
            "priority": decision_hint(state) if state.get("behavior_policy_version") else
                        "先充分回答原始问题并解释；额度是上限，不是待用配额。新增探索应改变判断。"}
