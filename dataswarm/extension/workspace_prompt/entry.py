# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Mount the data workspace section on every agent the host assembles."""
from __future__ import annotations

from typing import Any

from openjiuwen.core.events import HandlerLevel
from openjiuwen.core.events.builtins.event_types.rail_register import (
    RAIL_REGISTER,
    RailEntry,
    RailRegisterOutput,
)

from dataswarm.knowledge.client.workspace_prompt import WorkspacePromptRail


class WorkspacePromptExtension:
    """Append one workspace rail to each assembled agent, including team members."""

    def register(self, registrar: Any) -> None:
        registrar.register_event_handler(RAIL_REGISTER, self.add_rail, {}, HandlerLevel.USER)

    async def add_rail(self, event: Any, ops: Any, next_handler: Any) -> RailRegisterOutput:
        output = await next_handler(event)
        if any(entry.rail_type == WorkspacePromptRail.__name__ for entry in output.rails):
            return output
        name = WorkspacePromptRail.__name__
        return RailRegisterOutput(rails=(*output.rails, RailEntry(name, name, WorkspacePromptRail())))


def create_extension() -> WorkspacePromptExtension:
    """Create the backend extension loaded by the package registry."""
    return WorkspacePromptExtension()
