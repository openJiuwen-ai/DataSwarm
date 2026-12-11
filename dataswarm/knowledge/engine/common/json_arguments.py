# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Repair malformed report JSON without importing the host application."""
import json
from typing import Any

from . import validation_feedback


def repair_json_arguments(arguments: Any) -> tuple[str | None, str]:
    """修复模型输出的格式错误 tool 参数 JSON（多/少括号、尾随字符等）。

    框架只会补缺失的右括号；多出的 ``}``、提前闭合等格式错误会被当成工具失败，
    长参数（如内联报告 spec）上模型会原样重试多次。这里在执行前经统一入口
    ``validation_feedback.loads`` 修复，只修复成非空对象才采用，调用方打 warning 日志后继续执行。

    Returns:
        (修复后的 JSON 文本, 原始解析错误)；无需修复或无法修复时第一项为 None。
    """
    if not isinstance(arguments, str) or not arguments.strip():
        return None, ""
    try:
        json.loads(arguments)
        return None, ""
    except (ValueError, TypeError) as exc:
        error = str(exc)
    try:
        repaired = validation_feedback.loads(arguments, expect="dict", warnings=[])
    except validation_feedback.LLMJsonError:  # 修复失败时保留原文，交给框架报错
        return None, error
    if not repaired:
        return None, error
    return json.dumps(repaired, ensure_ascii=False), error
