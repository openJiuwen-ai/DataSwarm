# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Record the data workspace of a scheduled task created on the task page.

The host's task definition has fixed fields, so the page reports the pair after the task exists.
Execution sessions read the same record when they are created.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from agent_gateway.extensions_v2.models import EVENT_GATEWAY_REQUEST, GatewayRequestOutput, GatewayRoute
from openjiuwen.core.events import HandlerLevel

from jiuwenswarm.runtime.cron.workspace_binding import bind_cron_workspace

logger = logging.getLogger(__name__)

METHOD = "dataswarm.cron.bind_workspace"


def _deny(code: str, message: str) -> GatewayRequestOutput:
    return GatewayRequestOutput(handled=True, route=GatewayRoute.DENY.value,
                                error={"code": code, "message": message})


class CronWorkspaceExtension:
    """Answer the page's binding request without passing it to the agent server.

    A failure is reported to the page and leaves the task itself in place.
    """

    def register(self, registrar: Any) -> None:
        registrar.register_event_handler(EVENT_GATEWAY_REQUEST, self.bind, {"method": METHOD}, HandlerLevel.USER)

    async def bind(self, event: Any, ops: Any, next_handler: Any) -> GatewayRequestOutput:
        params = event.event_input.params
        job_id, workspace_id = (str(params.get(key) or "").strip() for key in ("job_id", "workspace_id"))
        if not job_id or not workspace_id:
            return _deny("BAD_REQUEST", "job_id and workspace_id are required")
        try:
            await asyncio.to_thread(bind_cron_workspace, job_id, workspace_id)
        except Exception:
            logger.warning("[dataswarm-cron] workspace not recorded: job=%s", job_id, exc_info=True)
            return _deny("WORKSPACE_NOT_RECORDED", "the task's workspace could not be recorded")
        return GatewayRequestOutput(handled=True, route=GatewayRoute.CONSUME.value,
                                    response={"job_id": job_id, "workspace_id": workspace_id})


def create_extension() -> CronWorkspaceExtension:
    """Create the backend extension loaded by the package registry."""
    return CronWorkspaceExtension()
