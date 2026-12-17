# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native analysis workers. Only business actions and final receipts cross the process boundary."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from openjiuwen.core.events.builtins.event_types.agent_spawn import AgentSpawnInput
from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
from openjiuwen.core.session import get_current_session
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.schema.config import SubAgentConfig

from .worker_context import plugin_feedback, plugin_job

logger = logging.getLogger(__name__)


class WorkerRail(DeepAgentRail):
    """Enforce one task's local grant, including failed calls without usage metadata."""

    def __init__(self, job: dict, call: Callable, output_limit: int):
        super().__init__()
        self.job = job
        self.call = call
        self.output_limit = output_limit
        self.child = ""
        self.calls = self.tokens = 0
        self.done = bool(job.get("done"))
        self.exhausted = bool(job.get("exhausted"))
        self.last_round = False

    async def before_model_call(self, ctx: Any) -> None:
        """Reserve one request locally, including the maximum possible output."""
        if self.done or ctx.session.get_session_id() != self.child:
            ctx.request_force_finish({"output": "任务已结束"})
            return
        payload = json.dumps([ctx.inputs.messages, ctx.inputs.tools], ensure_ascii=False,
                             default=lambda obj: obj.model_dump() if hasattr(obj, "model_dump") else str(obj))
        estimate = len(payload.encode("utf-8")) + len(self.job["prompt"].encode("utf-8")) + self.output_limit
        if (self.calls >= self.job["calls"] or self.tokens + estimate > self.job["tokens"]
                or time.time() >= self.job["deadline"]):
            self.exhausted = self.done = True
            ctx.request_force_finish({"output": "取数额度已到"})
            return
        self.calls += 1
        self.tokens += estimate
        self.last_round = self.calls >= self.job["calls"]
        ctx.extra["worker_estimate"] = estimate

    async def after_model_call(self, ctx: Any) -> None:
        """Replace the estimate only if the provider supplied usable counts."""
        estimate = ctx.extra.pop("worker_estimate", None)
        usage = getattr(ctx.inputs.response, "usage_metadata", None)
        if usage is not None and hasattr(usage, "model_dump"):
            usage = usage.model_dump()
        if estimate and isinstance(usage, dict):
            actual = usage.get("total_tokens")
            if not actual and all(type(usage.get(k)) is int for k in ("input_tokens", "output_tokens")):
                actual = usage["input_tokens"] + usage["output_tokens"]
            if type(actual) is int and actual > 0:
                self.tokens += actual - estimate

    async def execute(self, proposal: dict) -> str:
        """Submit a single action, never exposing the grant ID as a tool argument."""
        session = get_current_session()
        if self.done or session is None or session.get_session_id() != self.child:
            raise PermissionError("inactive worker")
        if self.last_round and proposal.get("action") not in {"complete_task", "cannot_execute"}:
            self.exhausted = self.done = True
            return "取数额度已到"
        try:
            response = await self.call("worker-step", grant_id=self.job["id"], proposal=proposal)
        except (OSError, RuntimeError):
            self.done = True
            raise
        self.done = response["done"]
        if self.done:
            return "任务已结束"
        feedback = "\n".join(plugin_feedback(response)["feedback"])
        if self.calls + 1 == self.job["calls"]:
            feedback += "\n仅余一次调用，请用已有证据 complete_task，无证据则 cannot_execute。"
        return feedback

    async def after_tool_call(self, ctx: Any) -> None:
        """A completed task needs no extra synthesis request from the child."""
        if self.done:
            ctx.request_force_finish({"output": "任务已结束"})

    def receipt(self) -> dict:
        """Return trusted counters independently of the model's text."""
        return {"id": self.job["id"], "calls": self.calls, "tokens": self.tokens, "exhausted": self.exhausted}

    async def spawn(self, ops: Any) -> None:
        """Bind a task-specific tool and rail to an isolated native child."""
        if self.done:
            return
        self.job = plugin_job(self.job)
        name = "dw_fetch_" + uuid.uuid4().hex
        card = ToolCard(id=name + "_action", name="fetch_action", description="按任务契约提交一个取数动作。",
                        input_params={"type": "object", "properties": {"proposal": {"type": "object"}},
                                      "required": ["proposal"]}, parallel_safe=False)
        config = SubAgentConfig(
            agent_card=AgentCard(id=name, name=name, description="取数任务"),
            system_prompt=self.job["prompt"] + "\n通过 fetch_action 工具提交动作 JSON，放在 proposal 字段中。",
            tools=[LocalFunction(card=card, func=self.execute)], rails=[self], skills=[],
            max_iterations=max(1, self.job["calls"]), parallel_tool_calls=False,
        )
        await ops.agent.register(config)
        spawned = await ops.agent.spawn(AgentSpawnInput(name, self.job["query"], "分析取数", "取数"))
        self.child = spawned.subagent_id
        self.job.pop("query", None)


class SubagentBatch:
    """Own child IDs across calls, never retaining a handler's ops past the event."""

    def __init__(self) -> None:
        self.pending: dict[str, WorkerRail] = {}

    async def cancel(self, call: Callable) -> None:
        """Fence further local requests and settle conservatively on parent cancellation."""
        for rail in self.pending.values():
            rail.done = True
        if self.pending:
            await call("worker-results", receipts=[r.receipt() for r in self.pending.values()], cancelled=True)
            self.pending.clear()

    async def start(self, ops: Any, jobs: list[dict], call: Callable, output_limit: int) -> None:
        """Register and enqueue each job once. A failed launch still needs settlement."""
        new = {job["id"]: WorkerRail(job, call, output_limit) for job in jobs if job["id"] not in self.pending}
        self.pending.update(new)
        for rail in new.values():
            try:
                await rail.spawn(ops)
            except Exception:
                logger.exception("Failed to launch analysis subagent")
                rail.done = True

    @staticmethod
    async def _wait(ops: Any, rail: WorkerRail) -> str:
        while rail.child:
            try:
                result = await ops.tool.call("subagent_wait", {"subagent_ids": [rail.child], "timeout_ms": 60000})
                if not result.result.success:
                    raise RuntimeError("subagent_wait failed")
                if not result.result.data["timed_out"]:
                    break
            except Exception:
                logger.exception("Unable to collect native worker")
                rail.done = True
                break
        return rail.job["id"]

    async def collect(self, ops: Any, call: Callable, output_limit: int, *, drain: bool = False) -> dict:
        """Wait for the earliest group, then release unused grants with its result confirmation."""
        entries: list[dict] = []
        result: dict = {}
        while self.pending:
            waits = [asyncio.create_task(self._wait(ops, rail)) for rail in self.pending.values()]
            try:
                mode = asyncio.ALL_COMPLETED if drain else asyncio.FIRST_COMPLETED
                done, _ = await asyncio.wait(waits, return_when=mode)
                keys = [item.result() for item in done]
            finally:
                for waiter in waits:
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
            response = await call("worker-results", receipts=[self.pending[key].receipt() for key in keys])
            result = response["receipt"]
            entries.extend(result["fetch_results"])
            await self.start(ops, response["jobs"], call, output_limit)
            for key in keys:
                rail = self.pending.pop(key)
                rail.done = True
                rail.job.clear()
                if rail.child:
                    try:
                        await ops.tool.call("subagent_close", {"subagent_id": rail.child})
                    except Exception:
                        logger.warning("Native worker handle unavailable after settlement", exc_info=True)
            drain = drain or response["closing"]
            if not drain:
                break
        return {**result, "fetch_results": entries}
