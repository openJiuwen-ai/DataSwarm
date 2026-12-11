# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One-way exploration-to-closing transition shared by parent and workers."""
from __future__ import annotations

import time

from . import task_store

SETTLEMENT_ACTIONS = {"inspect_result", "reuse_result", "compute", "complete_task", "cannot_execute", "describe_compute"}


def transition(state: dict, reason: str) -> None:
    """Stop new exploration without cancelling tasks or discarding evidence."""
    if state.get("phase", "exploring") != "exploring":
        return
    from .budget_service import event

    state.update(phase="closing", closing_reason=reason)
    event(state, "interpretation", "closing_started", reason=reason, usage=dict(state["usage"]))


def _reason(state: dict) -> str:
    from .budget_service import delivery_reserve

    if state["status"] != "running" or state.get("phase", "exploring") != "exploring":
        return ""
    limits, usage = state["limits"], state["usage"]
    workers = sum(t["status"] in {"running", "repairing", "interrupted"} for t in state["tasks"].values())
    calls_reserved = min(max(6, workers + 4), max(1, limits["max_model_calls"] - 1))
    tokens_reserved = min(limits["max_model_tokens"] // 3, max(12000, (workers + 1) * 16000))
    return (
        "exploration_time_reserved" if state["deadline"] - time.time() <= delivery_reserve(state) else
        "sql_exhausted" if state.get("sql_budget_scope") != "task" and usage.get("sql", 0) >= limits.get("max_sql", float("inf")) else
        "query_attempts_exhausted" if usage.get("query_attempts", 0) >= (limits.get("max_query_attempts") or float("inf")) else
        "model_calls_reserved" if usage["model_calls"] >= limits["max_model_calls"] - calls_reserved else
        "model_tokens_reserved" if usage["model_tokens"] >= limits["max_model_tokens"] - tokens_reserved else "")


def refresh(analysis_id: str) -> dict:
    """Persist resource-triggered closing; a read with no transition stays read-only."""
    initial = task_store.get(analysis_id)
    if not _reason(initial):
        return initial
    with task_store.mutate(analysis_id) as state:
        reason = _reason(state)
        if reason:
            transition(state, reason)
        return state


def checkpoint(state: dict) -> dict:
    """Tell both agents to synthesize existing evidence, never replan fetches."""
    from .handoff import acceptance_ledger, question_anchor

    return {"ok": True, "status": "closing", "phase": "closing",
            "reason": state.get("closing_reason", "exploration_stopped"),
            "next_action": "停止新增任务、派发与查询；子任务整理已有证据，主管按正常报告流程finish。"
                           "报告整理沿用对话超时，不再受探索额度限制；完成度按已回答内容判断，披露必要缺口。",
            "acceptance_ledger": acceptance_ledger(state), "question_anchor": question_anchor(state)}
