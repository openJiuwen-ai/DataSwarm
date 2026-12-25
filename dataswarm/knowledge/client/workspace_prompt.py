# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tell the model which data workspace the current session works in."""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentKind
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.schema.config import SubAgentConfig

from dataswarm.knowledge.engine.common import workspace_context
from jiuwenswarm.agents.harness.common.rails.runtime_prompt_rail import RuntimePromptRail
from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

logger = logging.getLogger(__name__)

SECTION = "datasource.workspace"
SOURCE = "dataswarm.workspace.prompt"

_CN = (
    "# 数据工作空间\n\n"
    "- 当前数据工作空间：{workspace_id}（{name}）\n"
    "- 业务库：{business}\n"
    "- 系统元数据库：{metadata}\n\n"
    "规则：\n"
    "- 这是用户在界面选中的数据工作空间，所有数据库操作都必须针对它。\n"
    "- bash 子进程已自动注入 `JIUWENSWARM_WORKSPACE_ID`：`dwcli` 会自动按它"
    "解析库，禁止手动传 workspace 参数覆盖。\n"
    "- 业务取数须指定 `source_id`。用 `dwcli datasource current` 查当前空间的 `sources`，"
    "从中选择与问题相关的源。\n"
    "- 用户切换工作空间后本节会自动更新，无需提醒用户重开会话。"
)
_EN = (
    "# Datasource Workspace\n\n"
    "- Current datasource workspace: {workspace_id} ({name})\n"
    "- Business database: {business}\n"
    "- Metadata database: {metadata}\n\n"
    "Rules:\n"
    "- This is the workspace the user selected in the UI; all database operations "
    "must target it.\n"
    "- Bash subprocesses already carry `JIUWENSWARM_WORKSPACE_ID`: `dwcli` "
    "resolves databases from it automatically. Never pass workspace arguments "
    "to override it.\n"
    "- Business queries require a `source_id`. Run `dwcli datasource current` and select "
    "a source relevant to the question from the workspace's `sources`.\n"
    "- This section updates automatically when the user switches workspaces."
)


def workspace_section(session_id: str, language: str) -> str | None:
    """Render the session's workspace with masked database refs; ``None`` when there is nothing to show."""
    try:
        workspace_id = str((get_session_metadata(session_id) or {}).get("workspace_id") or "").strip()
        if not workspace_id:
            return None
        context = workspace_context.resolve(workspace_id)
        return (_CN if language == "cn" else _EN).format(
            workspace_id=context.workspace_id,
            name=context.name,
            business=workspace_context.sanitize_ref(context.business_db_ref),
            metadata=workspace_context.sanitize_ref(context.metadata_db_ref),
        )
    except Exception as exc:  # noqa: BLE001 - an unreadable workspace only drops this section
        logger.debug("[WorkspacePromptRail] workspace unavailable: session_id=%s error=%s", session_id, exc)
        return None


class WorkspacePromptRail(DeepAgentRail):
    """Keep the workspace section in step with the session before every model call.

    A subagent runs in its own session, which has no workspace of its own, so the copy
    placed in its definition keeps the parent's session id.
    """

    def __init__(self, session_id: str = "") -> None:
        super().__init__()
        self._session_id = session_id
        self._agent: Any = None

    def fork_for_agent(self) -> WorkspacePromptRail:
        """Give each subagent its own rail that still reads the parent's session."""
        return WorkspacePromptRail(self._session_id)

    def init(self, agent: Any) -> None:
        self._agent = agent

    def uninit(self, agent: Any) -> None:
        self._agent = None

    async def before_model_call(self, ctx: Any) -> None:
        session_id = self._session_id or (ctx.session.get_session_id() if ctx.session is not None else "")
        manager = getattr(self._agent, "prompt_attachment_manager", None)
        if not session_id or manager is None:
            return
        self._share_with_subagents(session_id)
        writer = manager.bind_context(ctx)
        content = workspace_section(session_id, self._language(manager))
        if content is None:
            await writer.clear_section(SECTION)
        else:
            await writer.add_section(SECTION, content, PromptAttachmentKind.RUNTIME, SOURCE,
                                     priority=90, content_kind="text/markdown")

    def _language(self, manager: Any) -> str:
        builder = getattr(self._agent, "system_prompt_builder", None)
        return "cn" if (builder.language if builder is not None else manager.language) == "cn" else "en"

    def _share_with_subagents(self, session_id: str) -> None:
        """Add the section to subagents that carry the host's runtime prompt.

        The host may rebuild these definitions between turns, so this runs before each model
        call, which is also the only point where a subagent can be requested.
        """
        config = getattr(self._agent, "deep_config", None)
        specs = list(getattr(config, "subagents", None) or ())
        changed = False
        for index, spec in enumerate(specs):
            if not isinstance(spec, SubAgentConfig):
                continue
            rails = list(spec.rails or ())
            own = [rail for rail in rails if isinstance(rail, WorkspacePromptRail)]
            if own:
                for rail in own:
                    rail._session_id = session_id
            elif any(isinstance(rail, RuntimePromptRail) for rail in rails):
                specs[index] = replace(spec, rails=[*rails, WorkspacePromptRail(session_id)])
                changed = True
        if changed:
            config.subagents = specs


__all__ = ["SECTION", "WorkspacePromptRail", "workspace_section"]
