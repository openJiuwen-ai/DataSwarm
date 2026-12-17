# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the actual V2 prompt and turn boundaries on a native Agent with no product rail preinstalled."""
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.asyncio
async def test_dynamic_controller_on_real_parent(tmp_path, monkeypatch):
    from openjiuwen.core.events import ExtensionEventBus
    from openjiuwen.core.extension.registry import Registry
    from openjiuwen.core.foundation.llm import AssistantMessage, AssistantMessageChunk
    from openjiuwen.core.foundation.llm.model import Model
    from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard
    from openjiuwen.harness.factory import create_deep_agent

    from dataswarm.knowledge.client import analysis_rail
    from jiuwenswarm.agents.harness.common.prompt.prompt_builder import build_work_normal_sections

    requests = []
    monkeypatch.setattr(analysis_rail, "get_session_metadata", lambda sid: {})

    def reply(args, kwargs):
        messages = kwargs.get("messages") or (args[0] if args else [])
        requests.append(([str(m.content) for m in messages], [t.name for t in (kwargs.get("tools") or [])],
                         agent.find_rail_by_name("AnalysisRuntimeRail")))
        return AssistantMessage(content="done")

    async def stream(*args, **kwargs):
        yield AssistantMessageChunk(**reply(args, kwargs).model_dump())

    async def invoke(*args, **kwargs):
        return reply(args, kwargs)

    monkeypatch.setattr(Model, "stream", stream)
    monkeypatch.setattr(Model, "invoke", invoke)
    bus = ExtensionEventBus()
    registry = Registry()
    await registry.init(bus)
    archive = tmp_path / "runtime.zip"
    with ZipFile(archive, "w") as zipped:
        for name in ("manifest.json", "entry.py", "prompts.py"):
            zipped.write(ROOT / "dataswarm/extension/analysis_runtime" / name, name)
    await registry.open_install_dir(tmp_path / "plugins", report_path=tmp_path / "report.yaml", domain="agentserver")
    await registry.load_installed()
    report, = await registry.install(archive)
    assert report.status == "SUCCESS", report.error
    await Runner.start()
    Runner.set_extension_bus(bus)
    try:
        agent = create_deep_agent(
            model=Model(model_client_config=ModelClientConfig(client_provider="OpenAI", api_key="test",
                                                             api_base="http://127.0.0.1:1"),
                        model_config=ModelRequestConfig(model="test")),
            card=AgentCard(id="jiuwenswarm", name="parent"),
            system_prompt_sections=build_work_normal_sections("cn"),
            max_iterations=2, workspace=str(tmp_path), enable_task_loop=False, auto_create_workspace=False,
            enable_read_image_multimodal=False)
        assert agent.find_rail_by_name("AnalysisRuntimeRail") is None
        for _ in range(2):
            await Runner.run_agent(agent=agent, inputs={"query": "hello", "conversation_id": "parent-test"})
            messages, tools, controller = requests[-1]
            assert controller is not None
            assert "dwcli" in str(messages)
            assert "analysis_task" not in tools
            assert agent.find_rail_by_name("AnalysisRuntimeRail") is None
            assert agent.ability_manager.get("analysis_task") is None
        await registry.uninstall(report.package_id)
        await Runner.run_agent(agent=agent, inputs={"query": "hello", "conversation_id": "parent-test"})
        assert requests[-1][2] is None
        assert "dwcli" not in str(requests[-1][0])
    finally:
        Runner.set_extension_bus(None)
        await Runner.stop()
        if registry.runtime.active_packages():
            await registry.uninstall(report.package_id)
        await registry.begin_shutdown()
        await registry.close()


def test_code_and_custom_role_stay_unchanged():
    from types import SimpleNamespace

    from openjiuwen.harness.prompts import SystemPromptBuilder

    from dataswarm.extension.analysis_runtime.entry import _install_identity
    from jiuwenswarm.agents.harness.code.prompt.code_prompt_builder import build_code_normal_sections

    builder = SystemPromptBuilder(language="en")
    for section in build_code_normal_sections():
        builder.add_section(section)
    before = builder.build()
    _install_identity(SimpleNamespace(system_prompt_builder=builder), SimpleNamespace())
    assert "software engineering" in before and builder.build() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_id, metadata", [
    ("worker", {}), ("jiuwenswarm", {"work_mode": "design"}),
    ("jiuwenswarm", {"work_mode": "team"}), ("jiuwenswarm", {"npc_session": True}),
])
async def test_other_profiles_do_not_receive_analysis_tools(monkeypatch, agent_id, metadata):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from dataswarm.extension.analysis_runtime import entry

    agent = SimpleNamespace(find_rail_by_name=lambda _: None, ability_manager=SimpleNamespace(get=lambda _: None),
                            register_rail=AsyncMock())
    monkeypatch.setattr(entry, "get_agent_runtime", lambda: SimpleNamespace(get=lambda *a, **k: agent))
    monkeypatch.setattr(entry, "get_session_metadata", lambda _: metadata)
    ops = SimpleNamespace(session_context=SimpleNamespace(agent_id=agent_id, session_id="test"))
    event = SimpleNamespace(event_input=SimpleNamespace(text="hello"))
    forward = AsyncMock(return_value="next")
    assert await entry.AnalysisController().start(event, ops, forward) == "next"
    agent.register_rail.assert_not_awaited()
    forward.assert_awaited_once_with(event)
