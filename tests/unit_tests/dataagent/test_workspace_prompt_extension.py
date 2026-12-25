# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""运行时提示词里的「数据工作空间」附件。

会话选了数据工作空间时，每轮模型调用前作为运行时附件注入（库连接串脱敏）；
没选、切走或解析失败时清掉。插件在装配智能体时挂上这段提示，通用子智能体沿用
主智能体的会话。附件不经过系统提示词构建器，没有构建器的成员 agent 也能拿到。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentManager
from openjiuwen.harness.schema.config import SubAgentConfig

from dataswarm.knowledge.client import workspace_prompt
from dataswarm.knowledge.client.workspace_prompt import WorkspacePromptRail
from dataswarm.knowledge.engine.common import workspace_context
from jiuwenswarm.agents.harness.common.rails.runtime_prompt_rail import RuntimePromptRail

ROOT = Path(__file__).resolve().parents[3]
SESSION = "workspace-session"
BUSINESS_REF = "mysql://analyst:secret-pass@db.internal:3306/sales"
CN_LINE = "当前数据工作空间：ws-sales（销售分析）"


@pytest.fixture
def selection(monkeypatch):
    """会话 metadata 里选中的工作空间；改这个 dict 就等于用户在界面切换。"""
    selected = {"workspace_id": "ws-sales"}
    monkeypatch.setattr(workspace_prompt, "get_session_metadata",
                        lambda session_id: dict(selected) if session_id == SESSION else {})

    def resolve(workspace_id=None):
        if workspace_id != "ws-sales":
            raise workspace_context.WorkspaceContextError(f"unknown workspace {workspace_id}")
        return SimpleNamespace(
            workspace_id="ws-sales",
            name="销售分析",
            business_db_ref=BUSINESS_REF,
            metadata_db_ref="sqlite:///meta/ws-sales.db",
        )

    monkeypatch.setattr(workspace_context, "resolve", resolve)
    return selected


def _agent(language: str = "cn", *, builder: bool = True, subagents=None):
    manager = PromptAttachmentManager()
    manager.language = language
    return SimpleNamespace(
        prompt_attachment_manager=manager,
        system_prompt_builder=SimpleNamespace(language=language) if builder else None,
        deep_config=SimpleNamespace(subagents=subagents),
    )


async def _render(rail, agent, session_id: str = SESSION) -> str:
    rail.init(agent)
    await rail.before_model_call(AgentCallbackContext(
        agent=agent, session=SimpleNamespace(get_session_id=lambda: session_id)))
    manager = agent.prompt_attachment_manager
    return manager.render(await manager.collect_for_session(session_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("builder", [True, False])
@pytest.mark.parametrize(
    ("language", "expected"),
    [("cn", CN_LINE), ("en", "Current datasource workspace: ws-sales (销售分析)")],
)
async def test_selected_workspace_is_attached_with_masked_refs(selection, language, expected, builder):
    rendered = await _render(WorkspacePromptRail(), _agent(language, builder=builder))

    assert expected in rendered
    assert "secret-pass" not in rendered
    assert workspace_context.sanitize_ref(BUSINESS_REF) in rendered


@pytest.mark.asyncio
async def test_switching_away_clears_the_attachment(selection):
    rail, agent = WorkspacePromptRail(), _agent()
    assert CN_LINE in await _render(rail, agent)

    selection.clear()

    assert "当前数据工作空间" not in await _render(rail, agent)


@pytest.mark.asyncio
async def test_unresolvable_workspace_is_skipped_without_failing_the_turn(selection):
    selection["workspace_id"] = "ws-deleted"

    assert "当前数据工作空间" not in await _render(WorkspacePromptRail(), _agent())


@pytest.mark.asyncio
async def test_general_subagent_keeps_the_parent_workspace(selection):
    """子智能体在自己的会话里运行，工作空间取自主智能体；只补给带运行时提示的定义。"""
    general = SubAgentConfig(agent_card=AgentCard(name="general-purpose"), system_prompt="",
                             rails=[RuntimePromptRail()])
    browser = SubAgentConfig(agent_card=AgentCard(name="browser_agent"), system_prompt="", rails=[])
    agent, rail = _agent(subagents=[general, browser]), WorkspacePromptRail()

    await _render(rail, agent)
    await _render(rail, agent)

    shared = [item for item in agent.deep_config.subagents[0].rails if isinstance(item, WorkspacePromptRail)]
    assert len(shared) == 1
    assert general.rails == [general.rails[0]]
    assert agent.deep_config.subagents[1] is browser
    assert CN_LINE in await _render(shared[0].fork_for_agent(), _agent(), session_id="child-session")


@pytest.mark.asyncio
async def test_installed_plugin_mounts_the_section_on_a_real_agent(selection, tmp_path, monkeypatch):
    from openjiuwen.core.events import ExtensionEventBus
    from openjiuwen.core.extension.registry import Registry
    from openjiuwen.core.foundation.llm import AssistantMessage, AssistantMessageChunk
    from openjiuwen.core.foundation.llm.model import Model
    from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.factory import create_deep_agent

    requests = []

    def reply(args, kwargs):
        messages = kwargs.get("messages") or (args[0] if args else [])
        requests.append(str([message.content for message in messages]))
        return AssistantMessage(content="done")

    async def stream(*args, **kwargs):
        yield AssistantMessageChunk(**reply(args, kwargs).model_dump())

    async def invoke(*args, **kwargs):
        return reply(args, kwargs)

    monkeypatch.setattr(Model, "stream", stream)
    monkeypatch.setattr(Model, "invoke", invoke)
    bus, registry = ExtensionEventBus(), Registry()
    await registry.init(bus)
    archive = tmp_path / "prompt.zip"
    with ZipFile(archive, "w") as zipped:
        for name in ("manifest.json", "entry.py"):
            zipped.write(ROOT / "dataswarm/extension/workspace_prompt" / name, name)
    await registry.open_install_dir(tmp_path / "plugins", report_path=tmp_path / "report.yaml", domain="agentserver")
    await registry.load_installed()
    report, = await registry.install(archive)
    assert report.status == "SUCCESS", report.error

    await Runner.start()
    Runner.set_extension_bus(bus)
    try:
        for mode in ("agent", "team"):
            agent = create_deep_agent(
                model=Model(
                    model_client_config=ModelClientConfig(
                        client_provider="OpenAI", api_key="test", api_base="http://127.0.0.1:1"),
                    model_config=ModelRequestConfig(model="test")),
                card=AgentCard(id=f"{mode}-parent", name="parent"), system_prompt="analyst", language="cn",
                rails=[RuntimePromptRail()], extension_bus=bus, rail_registration_mode="event",
                rail_registration_meta={"profile": "team" if mode == "team" else "work", "mode": mode},
                max_iterations=2, workspace=str(tmp_path / mode), enable_task_loop=False,
                auto_create_workspace=False, enable_read_image_multimodal=False)
            await Runner.run_agent(agent=agent, inputs={"query": "hello", "conversation_id": SESSION})
            assert agent.find_rail_by_name("WorkspacePromptRail") is not None
            assert requests[-1].count(CN_LINE) == 1
    finally:
        await registry.uninstall(report.package_id)
        Runner.set_extension_bus(None)
        await Runner.stop()
