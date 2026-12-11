# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""分析流程取回的结果不被上下文卸载：受保护名单写在配置模板里，由基座卸载器直接使用。"""
from pathlib import Path

import yaml
from openjiuwen.core.context_engine.processor.forked.offloader.message_offloader import (
    MessageSummaryOffloader,
    MessageSummaryOffloaderConfig,
)
from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall, ToolMessage

_PROTECTED_RESULT_READ = "analysis_task:read-results"
_TEMPLATE = Path(__file__).resolve().parents[3] / "jiuwenswarm" / "resources" / "config.yaml"


def _template_offloader_config() -> dict:
    text = _TEMPLATE.read_text(encoding="utf-8")
    return yaml.safe_load(text)["react"]["context_engine_config"]["message_summary_offloader_config"]


def test_template_protects_analysis_result_reads_without_changing_other_settings():
    config = _template_offloader_config()
    assert _PROTECTED_RESULT_READ in config["protected_tool_names"]
    assert config["add_message_threshold_ratio"] == 0.1
    assert config["ttl_seconds"] == 300


def test_offloader_keeps_analysis_result_reads_inline_and_offloads_other_actions():
    processor = MessageSummaryOffloader(MessageSummaryOffloaderConfig(**_template_offloader_config()))
    for action, expected in [("read-results", True), ("status", False), ("fetch-run", False)]:
        call = AssistantMessage(content="", tool_calls=[ToolCall(
            id="read", type="function", name="analysis_task",
            arguments='{"action":"' + action + '","payload":{}}')])
        result = ToolMessage(content="full result" * 10000, tool_call_id="read")
        assert processor._is_protected_tool_message(result, [call, result]) is expected
