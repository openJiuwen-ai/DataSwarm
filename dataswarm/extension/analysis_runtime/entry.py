# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install the DataSwarm controller on a live JiuwenSwarm parent for one logical turn."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from weakref import WeakSet

from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime
from openjiuwen.harness.prompts import PromptSection
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail

from dataswarm.knowledge.client.analysis_rail import AnalysisRuntimeRail
from jiuwenswarm.agents.harness.common.prompt.prompt_builder import build_work_normal_sections
from jiuwenswarm.runtime.app_role import is_npc_session
from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata
from jiuwenswarm.server.runtime.skill import load_execution_disabled_skills

from .prompts import build_agent_identity_prompt, data_entry_section


def _parent(ops: Any) -> Any:
    ctx = ops.session_context
    if not ctx or not ctx.session_id or ctx.agent_id != "jiuwenswarm":
        return None
    agent = get_agent_runtime().get(ctx.session_id, agent_id="jiuwenswarm")
    if agent is None or not callable(getattr(agent, "find_rail_by_name", None)):
        return None
    return agent


def _visible(agent: Any) -> set[str]:
    rails = agent.find_rails_by_type((SkillUseRail,))
    if not rails:
        return set()
    rail = rails[0]
    names = {item.name for item in rail.skills_meta}
    enabled = set(rail.enabled_skills or ())
    disabled = set(rail.disabled_skills or ())
    roots = rail.skills_dir if isinstance(rail.skills_dir, (list, tuple)) else [rail.skills_dir]
    for root in roots:
        if root:
            disabled.update(load_execution_disabled_skills(skills_dir=Path(root)))
    return (names & enabled if enabled else names) - disabled


def _install_identity(agent: Any, rail: AnalysisRuntimeRail) -> None:
    """Replace only the stock Work role, preserving Code, custom roles and appended policy text."""
    builder = agent.system_prompt_builder
    if builder is None:
        return
    role = builder.get_section("agent_role") or builder.get_section("identity")
    if role is None:
        return
    content = dict(role.content)
    for key, value in role.content.items():
        for language in ("cn", "en"):
            native = build_work_normal_sections(language)[0].render(language).strip()
            if native and value.startswith(native):
                content[key] = build_agent_identity_prompt(language).rstrip() + value[len(native):]
                break
    if content != role.content:
        rail.previous_role = role
        rail.installed_role = PromptSection(name=role.name, priority=role.priority, content=content,
                                            category=role.category, carrier=role.carrier)
        builder.add_section(rail.installed_role)


class AnalysisController:
    """Use V2 turn events and public DeepAgent rail APIs without modifying host factories."""

    def __init__(self) -> None:
        self._mounted: WeakSet[AnalysisRuntimeRail] = WeakSet()

    def register(self, registrar: Any) -> None:
        """Keep tool admission and accounting on the owning parent only."""
        registrar.register_event_handler("turn.start", self.start, {})
        registrar.register_event_handler("turn.complete", self.complete, {})

    async def start(self, event: Any, ops: Any, event_next: Any) -> Any:
        """Register once after the session binding and before the first model step."""
        agent = _parent(ops)
        if (agent is None or agent.find_rail_by_name("AnalysisRuntimeRail")
                or agent.ability_manager.get("analysis_task") is not None):
            return await event_next(event)
        sid = ops.session_context.session_id
        metadata = get_session_metadata(sid) or {}
        if is_npc_session(metadata) or metadata.get("work_mode", "work") not in {"work", "code"}:
            return await event_next(event)
        rail = AnalysisRuntimeRail(sid, routing_owner=True, visible_skills_provider=lambda: _visible(agent),
                                   entry_renderer=data_entry_section)
        await rail.begin_turn(event.event_input.text)
        await agent.register_rail(rail)
        self._mounted.add(rail)
        try:
            _install_identity(agent, rail)
            return await event_next(event)
        except BaseException:
            await self._release(agent, rail)
            raise

    async def _release(self, agent: Any, rail: AnalysisRuntimeRail) -> None:
        if rail.previous_role is not None and agent.system_prompt_builder is not None:
            current = agent.system_prompt_builder.get_section(rail.previous_role.name)
            if current is rail.installed_role:
                agent.system_prompt_builder.add_section(rail.previous_role)
        await agent.unregister_rail(rail)
        self._mounted.discard(rail)

    async def complete(self, event: Any, ops: Any, event_next: Any) -> Any:
        """Release the tool and callbacks at the terminal boundary, including cancellation."""
        try:
            return await event_next(event)
        finally:
            agent = _parent(ops)
            if agent is not None:
                rail = agent.find_rail_by_name("AnalysisRuntimeRail")
                if (rail in self._mounted and rail.session_id == ops.session_context.session_id
                        and not rail.has_pending_workers()):
                    await self._release(agent, rail)


def create_extension() -> AnalysisController:
    """Build the system plugin."""
    return AnalysisController()
