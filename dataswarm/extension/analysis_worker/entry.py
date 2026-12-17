# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentServer Extensions V2 entry point for the DataSwarm analysis tool."""
from typing import Any

from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime

from .batch import SubagentBatch


class AnalysisExtension:
    """Only expose event ops within the trusted analysis tool invocation."""

    def register(self, registrar: Any) -> None:
        """Attach to the analysis tool without replacing its admission checks."""
        registrar.register_event_handler("tool.call", self.dispatch, {"tool_name": "analysis_task"})

    async def dispatch(self, event: Any, ops: Any, event_next: Any) -> Any:
        """Bind this package's batch implementation only for the current event."""
        context = ops.session_context
        if not context or not context.session_id:
            return await event_next(event)
        agent = get_agent_runtime().get(context.session_id, agent_id=context.agent_id or None)
        lookup = getattr(agent, "find_rail_by_name", None)
        controller = lookup("AnalysisRuntimeRail") if callable(lookup) else None
        if controller is None or controller.session_id != context.session_id:
            return await event_next(event)
        with controller.worker_scope(ops, SubagentBatch):
            return await event_next(event)


def create_extension() -> AnalysisExtension:
    """Create the backend extension loaded by the package registry."""
    return AnalysisExtension()
