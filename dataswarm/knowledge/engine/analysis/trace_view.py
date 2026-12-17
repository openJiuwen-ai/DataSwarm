# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure, read-only projections of the analysis's actual records and contexts."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .evidence import usable
from .contracts import TraceSummary, TraceView

STAGES = {
    "request": "问题登记",
    "intent": "意图识别",
    "retrieval": "语义召回与知识扩展",
    "planning": "分析规划与指标选择",
    "fetch": "取数执行",
    "recovery": "有限恢复",
    "quality": "结果检查",
    "delivery": "报告校验与交付",
    "interpretation": "解释与范围判断",
}


def sanitize(value: Any) -> Any:
    """Never return source connection metadata, credentials or task leases to the browser."""
    if isinstance(value, dict):
        return {
            k: sanitize(v)
            for k, v in value.items()
            if k.lower()
            not in {
                "db_ref",
                "datasource_ref",
                "db",
                "password",
                "token",
                "api_key",
                "secret",
                "access_key",
                "secret_key",
                "lease",
                "empty_result",
            }
        }
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        import re

        return re.sub(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>]+", "[连接信息已隐藏]", value)
    return value


def summary(state: dict[str, Any]) -> dict[str, Any]:
    """Describe observed state without querying data sources or creating events."""
    tasks = list(state["tasks"].values())
    stage_events = [
        event for event in state["events"] if event.get("kind") not in {"model_usage", "model_request_usage"}
    ]
    return TraceSummary.model_validate(
        {
            "analysis_id": state["analysis_id"],
            "question": (state.get("request") or state.get("intent") or {})["question_raw"],
            "created_at": state["created_at"],
            "status": state["status"],
            "revision": state.get("revision", 0),
            "task_count": len(tasks),
            "completed_tasks": sum(usable(t) for t in tasks),
            "increment_batches": state["increment_batches"],
            "usage": state["usage"],
            "limits": state["limits"],
            "analysis_effort": state.get("analysis_effort", "standard"),
            "policy_version": state.get("policy_version", ""),
            "sql_budget_scope": state.get("sql_budget_scope", "analysis"),
            "behavior_policy_version": state.get("behavior_policy_version", ""),
            "phase": state.get("phase", "exploring"),
            "closing_reason": state.get("closing_reason", ""),
            "planning_stage": state.get("planning_stage", "core"),
            "current_stage": STAGES.get(stage_events[-1]["stage"], "分析") if stage_events else "分析初始化",
        }
    ).model_dump()


def detail(state: dict[str, Any]) -> dict[str, Any]:
    """Expose only executed inputs, outputs, reasons and references, never generated stories."""
    value = sanitize(deepcopy(state))
    value.pop("attempts", None)
    value.pop("worker_grants", None)
    from .handoff import progress

    for task in value["tasks"].values():
        task.pop("lease", None)
        task.pop("worker_execution", None)
        task.pop("pending_action", None)
        task.pop("worker_dialogue", None)  # Internal model history is not analysis evidence.
        task["progress"] = progress(task)
    return TraceView.model_validate(
        {
            **summary(value),
            "protocol_version": value["protocol_version"],
            "session_id": value.get("session_id", ""),
            "workspace_id": value.get("workspace_id", ""),
            "intent": value.get("intent"),
            "request": value.get("request"),
            "context": value.get("context"),
            "tasks": value["tasks"],
            "assumptions": value["assumptions"],
            "computations": value.get("computations", {}),
            "perspectives": value.get("perspectives", {}),
            "data_products": value.get("data_products", {}),
            "current_answer": value.get("current_answer"),
            "core_review": value.get("core_review"),
            "events": [{**e, "stage_label": STAGES.get(e["stage"], e["stage"])} for e in value["events"]],
            "report": value.get("report"),
            "deadline": value["deadline"],
        }
    ).model_dump(exclude_unset=True)
