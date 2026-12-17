# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Finite recovery policies; model generation and SQL execution remain separate."""
from __future__ import annotations

from typing import Any
import time


def model_failure(exc: Exception) -> dict:
    """Classify a model failure from structured codes/causes, excluding response bodies."""
    code = getattr(exc, "code", "provider_error")
    cause = exc.__cause__ or exc
    status = getattr(cause, "status_code", None)
    if isinstance(cause, TimeoutError) or "Timeout" in type(cause).__name__:
        code = "timeout"
    elif status in {401, 403}:
        code = "authentication"
    elif status == 429:
        code = "rate_limited"
    elif isinstance(cause, ConnectionError) or status in {500, 502, 503, 504}:
        code = "unavailable"
    suggestions = {"output_truncated": "缩小单次动作或代码输出，保留已有证据继续",
                   "invalid_output": "按动作schema输出JSON，不重做已成功动作",
                   "empty_output": "重新生成当前动作，保留已有证据",
                   "timeout": "重试当前模型请求，保留已有证据",
                   "unavailable": "重试当前模型请求，保留已有证据",
                   "rate_limited": "模型限流或额度不可用，恢复后续跑；现在可交付已有证据",
                   "authentication": "修复模型配置后续跑原任务"}
    suggestions["context_capacity"] = "对话容量不足，历史与证据已保留；交回主Agent整理已有结果，不重发超长请求"
    return {"category": code, "exception": type(exc).__name__, "errors": getattr(exc, "errors", []),
            "retryable": code in {"output_truncated", "invalid_output", "empty_output", "timeout", "unavailable"},
            "next_action": suggestions.get(code, "检查模型服务后续跑原任务，保留已有证据")}


def reject(task: dict, reason: str, detail: Any, *, evidence: bool = False) -> dict:
    """Return local feedback; execution rounds are admitted centrally before actions."""
    task["last_error"] = {"reason": reason, "detail": detail}
    if reason == "delivery_checkpoint":
        task["status"] = "interrupted"
        return {"ok": True, "status": "resume_task", "reason": reason, "detail": detail,
                "next_action": "先用已有证据和findings形成答案，finish提交报告并披露必要缺口"}
    if reason == "model_error":
        # A broken model response does not invalidate SQL or existing evidence.
        task["status"] = "interrupted"
        return {"ok": False, "status": "resume_task", "reason": reason, "detail": detail,
                "next_action": "fetch-run续跑当前任务并复用已有证据；不要修改SQL、supersedes或新增任务来测试状态"}
    if reason in {"authorization", "revocation", "read_only", "budget_exhausted", "deadline_exhausted",
                  "configuration", "cannot_execute", "query_indeterminate"}:
        task["status"] = "failed"
        return {"ok": False, "status": "failed", "reason": reason, "detail": detail}
    if evidence:
        return {"ok": False, "status": "need_evidence", "reason": reason, "detail": detail}
    task["repairs"] = task.get("repairs", 0) + 1
    task["status"] = "repairing"
    if reason in {"computation_error", "result_input_error"}:
        return {"ok": False, "status": "revise_computation" if reason == "computation_error" else "inspect_inputs",
                "reason": reason, "detail": detail, "repairs_used": task["repairs"],
                "rounds_used": task.get("rounds", 0),
                "next_action": "检查输入证据、代码或输出结构；保留已有证据，不因计算失败重复查询原始表"}
    return {"ok": False, "status": "revise_query", "reason": reason, "detail": detail,
            "repairs_used": task["repairs"], "rounds_used": task.get("rounds", 0),
            "next_action": "按detail中的具体失败项修正当前动作；保留成功证据，不重复已成功查询；"
                           "缺真实对象或字段才request_evidence，不猜造表列、证据ID或新任务。"}


def reclaim_expired(state: dict, now: float | None = None) -> None:
    """Release abandoned execution slots; keep evidence, rounds and token charges."""
    from . import budget_service as budget
    import uuid

    now = time.time() if now is None else now
    for task_id, task in state["tasks"].items():
        owner = task.get("worker_execution")
        attempts = [a for a in state.get("attempts", {}).values()
                    if a["task_id"] == task_id and a["status"] == "running"]
        expired = owner and owner["expires_at"] <= now
        abandoned = not owner and (
            attempts and all(now - a.get("started_at", now) >= 300 for a in attempts)
            or not attempts and task.get("leased_at") and now - task["leased_at"] >= 300)
        if not (expired or abandoned):
            continue
        if owner and owner["id"] in state.get("worker_grants", {}):
            grant = state["worker_grants"][owner["id"]]
            # Missing usage cannot safely release a reservation.
            grant["settled"] = {"model_calls": grant["calls"], "model_tokens": grant["tokens"]}
            for name, amount in grant["settled"].items():
                state["usage"][name] += amount
            grant.pop("cursor", None)
            grant.pop("environment", None)
            grant.setdefault("result", {"task_id": task_id, "status": "failed", "reason": "worker_interrupted"})
            task.pop("worker_execution", None)
        if task["status"] not in {"running", "repairing"}:
            continue
        task.update(status="interrupted", lease=uuid.uuid4().hex,
                    last_error={"reason": "worker_interrupted", "detail": "执行租约过期，可续跑原任务"})
        task.pop("worker_execution", None)
        for attempt in attempts:
            attempt.update(status="completed", response={"status": "resume_task", "reason": "worker_interrupted"})
        budget.event(state, "recovery", "resume_task", task_id, reason="worker_interrupted")
