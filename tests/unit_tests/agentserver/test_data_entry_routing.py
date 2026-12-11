# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Entry routing must be visible early and have no pre-admission side effects."""

from types import SimpleNamespace

import pytest
from openjiuwen.harness.prompts import SystemPromptBuilder

from jiuwenswarm.agents.harness.common.prompt.data_entry import (
    DATA_SKILLS,
    data_entry_section,
)
from jiuwenswarm.agents.harness.common.prompt.prompt_builder import (
    build_agent_identity_prompt,
)
from jiuwenswarm.agents.harness.common.rails.analysis_runtime_rail import (
    AnalysisRuntimeRail,
)
from jiuwenswarm.agents.harness.common.rails.data_entry_contracts import (
    EntryRejected,
    validate_analysis_entry,
)


def intent(kind="diagnosis", scope="focused"):
    return {
        "question_raw": "为什么客单价下降",
        "question_std": "核验客单价变化并解释原因",
        "intent": kind,
        "goals": ["解释原因"],
        "analysis_scope": scope,
    }


def entry(goal="diagnosis", basis="needs_data"):
    return {
        "answer_goal": goal,
        "evidence_text": "为什么客单价下降",
        "remaining_work": "核验变化并诊断原因",
        "input_basis": basis,
    }


def runtime(*, owner=True, skills=None):
    visible = set(DATA_SKILLS if skills is None else skills)
    rail = AnalysisRuntimeRail(
        "test-session", routing_owner=owner, visible_skills_provider=lambda: visible
    )
    builder = SystemPromptBuilder(language="cn")
    rail.init(
        SimpleNamespace(
            system_prompt_builder=builder,
            ability_manager=SimpleNamespace(add_ability=lambda *a: None),
        )
    )
    return rail, builder, visible


@pytest.mark.asyncio
@pytest.mark.parametrize("skill_mode", ["all", "auto_list"])
async def test_first_request_has_routing_before_any_skill_load(skill_mode):
    from openjiuwen.core.foundation.tool import ToolExposure

    rail, builder, _ = runtime()
    # The card stays direct for its lifetime: no false deferred-catalog removal
    # is emitted when loading its instructions. The rail controls visibility.
    assert rail._analysis_card.exposure == ToolExposure.DIRECT
    rail._agent.skill_mode = skill_mode
    ctx = SimpleNamespace(
        inputs=SimpleNamespace(
            tools=[
                SimpleNamespace(name="analysis_task"),
                SimpleNamespace(name="skill_tool"),
            ]
        )
    )
    await rail.before_model_call(ctx)
    await rail.before_model_call(ctx)
    prompt = builder.build()
    assert prompt.count("## 数据请求入口选择") == 1
    assert "根据用户整句目标" in prompt and "不按单个词分类" in prompt
    assert "dw-report" in prompt and "data-insight" in prompt
    assert [t.name for t in ctx.inputs.tools] == ["skill_tool"]
    assert not rail.analysis_id


@pytest.mark.asyncio
async def test_visibility_changes_and_non_owner_never_leak_top_level_policy():
    rail, builder, visible = runtime(skills={"dw-report"})
    ctx = SimpleNamespace(inputs=SimpleNamespace(tools=[]))
    await rail.before_model_call(ctx)
    assert "`dw-report`" in builder.build()
    assert "`dw-analysis`" not in builder.build()
    visible.clear()
    await rail.before_model_call(ctx)
    assert "数据请求入口选择" not in builder.build()
    worker, worker_builder, _ = runtime(owner=False)
    await worker.before_model_call(ctx)
    assert "数据请求入口选择" not in worker_builder.build()
    rail.uninit(rail._agent)


@pytest.mark.parametrize("language", ["cn", "en"])
def test_identity_keeps_access_guards_without_old_forced_analysis(language):
    prompt = build_agent_identity_prompt(language=language)
    assert "dwcli" in prompt
    assert "manifest" not in prompt
    assert "four-layer" not in prompt
    assert "多解先确认" not in prompt
    section = data_entry_section(set(DATA_SKILLS))
    assert section.content[language]


@pytest.mark.parametrize("kind", ["lookup", "report_only", "computation"])
def test_routing_labels_do_not_reject_supported_analysis(kind):
    assert validate_analysis_entry(entry(), intent(kind)["question_raw"]).answer_goal == "diagnosis"


@pytest.mark.parametrize(
    "decision,spec,reason",
    [
        ({}, "question", "ENTRY_DECISION_INVALID"),
        (entry(), "", "ENTRY_DECISION_INVALID"),
        (entry(basis="external_file"), "question", "ENTRY_CAPABILITY_UNSUPPORTED"),
    ],
)
def test_entry_rejects_unsupported_and_inconsistent_declarations(
    decision, spec, reason
):
    with pytest.raises(EntryRejected) as caught:
        validate_analysis_entry(decision, spec)
    assert caught.value.reason == reason


def test_optional_entry_rationale_can_paraphrase_without_blocking_execution():
    validate_analysis_entry(entry(), intent()["question_raw"], source_text="请分析为什么客单价下降")
    assert validate_analysis_entry(entry(), intent()["question_raw"], source_text="只给客单价数字") is not None


def test_optional_routing_context_and_mixed_labels_do_not_block():
    assert validate_analysis_entry(None, intent()["question_raw"]) is None
    assert validate_analysis_entry(entry("interpretation"), intent()["question_raw"]).answer_goal == "interpretation"
    assert validate_analysis_entry(entry("overview"), intent("diagnosis")["question_raw"]).answer_goal == "overview"
    validate_analysis_entry(entry(), intent()["question_raw"], source_text="为什么 客单价\n下降")


@pytest.mark.asyncio
async def test_failed_or_unrelated_read_does_not_enable_start():
    rail, _, visible = runtime()
    for arguments, result in [
        ({"skill_name": "dw-analysis"}, {"success": False, "error": "not found"}),
        (
            {"skill_name": "other", "note": "dw-analysis"},
            {"success": True, "data": {"skill_content": "dw-analysis"}},
        ),
    ]:
        await rail.after_tool_call(
            SimpleNamespace(
                inputs=SimpleNamespace(
                    tool_name="skill_tool", tool_args=arguments, tool_result=result
                )
            )
        )
        assert not rail._analysis_skill_loaded
    visible.remove("dw-analysis")
    await rail.after_tool_call(
        SimpleNamespace(
            inputs=SimpleNamespace(
                tool_name="skill_tool",
                tool_args={"skill_name": "dw-analysis"},
                tool_result={
                    "success": True,
                    "data": {"skill_content": "# dw-analysis"},
                },
            )
        )
    )
    assert not rail._analysis_skill_loaded


@pytest.mark.asyncio
async def test_loaded_skill_keeps_all_tools_and_does_not_change_model_config():
    rail, _, visible = runtime()
    config = SimpleNamespace(reasoning=None, max_tokens=32000)
    rail._agent.deep_config = SimpleNamespace(
        model=SimpleNamespace(model_config=config)
    )
    await rail.after_tool_call(
        SimpleNamespace(
            inputs=SimpleNamespace(
                tool_name="skill_tool",
                tool_args={"skill_name": "dw-analysis"},
                tool_result={
                    "success": True,
                    "data": {"skill_content": "# dw-analysis"},
                },
            )
        )
    )
    mutators = []
    ctx = SimpleNamespace(
        inputs=SimpleNamespace(
            tools=[SimpleNamespace(name="query_tool")],
            model_context=SimpleNamespace(_window_mutators=mutators),
        )
    )
    await rail.before_model_call(ctx)
    assert {t.name for t in ctx.inputs.tools} == {"query_tool", "analysis_task"}
    window = SimpleNamespace(tools=[SimpleNamespace(name="report_tool")])
    await mutators[0](None, window)
    assert {t.name for t in window.tools} == {"report_tool", "analysis_task"}
    assert config.reasoning is None
    # Loading the skill must not rewrite the system prefix or switch the tool
    # schema by phase; start validates only the request at the service boundary.
    assert "analysis_task start" in rail._agent.system_prompt_builder.build()
    assert ctx.inputs.tools[-1].parameters == rail._tool_info.parameters
    visible.remove("dw-analysis")
    result = await rail.invoke("start", {"intent": intent(), "entry_decision": entry()})
    assert result["reason"] == "ENTRY_CAPABILITY_UNSUPPORTED"


def test_planning_schema_has_no_entry_fields_or_requirements():
    rail, _, _ = runtime()
    rail.analysis_id = "a"
    schema = rail._phase_tool_info({"context": {}, "tasks": {}}).parameters
    payload = schema["properties"]["payload"]
    assert "entry_decision" not in payload["properties"]
    assert "entry_decision" not in payload["required"]
    task = payload["properties"]["tasks"]["items"]
    assert {"query_text", "purpose", "constraints", "expected_output"} <= task["properties"].keys()
    assert not {"selected_metrics", "dimensions", "time", "filters", "query_structure", "order_by", "top_n"} & task["properties"].keys()


@pytest.mark.asyncio
async def test_start_only_entry_cannot_be_reused_on_other_actions():
    rail, _, _ = runtime()
    result = await rail.invoke("status", {"entry_decision": entry()})
    assert result["reason"] == "ENTRY_DECISION_INVALID"


@pytest.mark.asyncio
async def test_real_skill_output_and_json_arguments_enable_only_root_instructions():
    import json

    from openjiuwen.harness.tools.base_tool import ToolOutput

    rail, _, _ = runtime()
    for relative_path in ("references/runtime.md", "SKILL.md"):
        await rail.after_tool_call(
            SimpleNamespace(
                inputs=SimpleNamespace(
                    tool_name="skill_tool",
                    tool_args=json.dumps(
                        {
                            "skill_name": "dw-analysis",
                            "relative_file_path": relative_path,
                        }
                    ),
                    tool_result=ToolOutput(
                        success=True,
                        data={
                            "skill_directory": "skills/dw-analysis",
                            "skill_content": "# instructions",
                        },
                    ),
                )
            )
        )
        assert rail._analysis_skill_loaded == (relative_path == "SKILL.md")
    from openjiuwen.core.foundation.tool import ToolExposure
    from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail

    assert rail._analysis_card.exposure == ToolExposure.DIRECT
    progressive = ProgressiveToolRail(SimpleNamespace())
    rail._agent.ability_manager.get = lambda name: rail._analysis_card
    ctx = SimpleNamespace(
        inputs=SimpleNamespace(tool_name="analysis_task"),
        agent=rail._agent,
        session=None,
        extra={},
    )
    await progressive.before_tool_call(ctx)
    assert not ctx.extra.get("_skip_tool")


def test_single_agent_visibility_uses_reloaded_rail_and_disable_state():
    from jiuwenswarm.server.runtime.agent_adapter.interface_deep import (
        JiuWenSwarmDeepAdapter,
    )

    adapter = object.__new__(JiuWenSwarmDeepAdapter)
    adapter._skill_rail = SimpleNamespace(
        skills_meta=[
            SimpleNamespace(name="dw-report"),
            SimpleNamespace(name="dw-analysis"),
        ],
        enabled_skills=set(),
        disabled_skills=set(),
    )
    adapter._live_skill_retrieval_disabled_skills = lambda: ["dw-analysis"]
    assert adapter._visible_data_entry_skills() == {"dw-report"}
    adapter._skill_rail = SimpleNamespace(
        skills_meta=[SimpleNamespace(name="data-insight")],
        enabled_skills=set(),
        disabled_skills=set(),
    )
    assert adapter._visible_data_entry_skills() == {"data-insight"}
