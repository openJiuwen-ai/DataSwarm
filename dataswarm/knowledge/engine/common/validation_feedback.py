# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""模型输出的校验与反馈：JSON 容错解析的统一入口，以及不回显输入的校验诊断。

一、校验诊断（``validation_errors`` / ``json_error``）：把 pydantic 校验错误、JSON 语法错误
整理成「字段路径 + 原因」，可回喂给模型重试，不复制模型的原始输入。

二、JSON 容错解析（``loads`` / ``load_file`` / ``as_items`` / ``as_dicts`` / ``as_text_items`` /
``require``）：服务端与技能脚本共用这一份，DataSwarm 的 JSON 容错只走这里。输入有两类，漂移一样：
服务端拿到的模型回复；agent（同样是模型）通过文件、stdin、命令行参数交给技能脚本的 JSON。典型漂移：

1. 包裹 markdown 围栏，或前后附带说明文字；
2. 尾逗号、单引号、被截断等语法问题；
3. 字段类型漂移（数组写成单个对象 / 单个字符串）。

``loads()`` 负责 1、2，``as_items`` / ``as_dicts`` / ``as_text_items`` 负责 3。

这里**能失败**：解析不了或顶层类型不对时抛 ``LLMJsonError``，调用方自己决定大声失败、
降级，还是把原因回喂给模型重试；``repair=False`` 时不做 json_repair，截断的输出不会被补成
残缺结果（无条件 json_repair 会把纯文本修成空串、把截断的 JSON 补全）。每次靠容错才解析
成功都会记告警，便于追踪模型输出的稳定性。这是引擎自己的实现，不引用基座（``AGENTS.md`` 第 1 条）。

只依赖标准库（json_repair 可选，pydantic 只用于类型标注）：技能脚本子进程导入它不会拉起服务端模块。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import ValidationError


def validation_errors(exc: ValidationError, prefix: str = "") -> list[dict]:
    """Return field paths and validation reasons, excluding input and SDK URLs."""
    issues = []
    for error in exc.errors(include_input=False, include_url=False, include_context=False):
        path = prefix
        for part in error["loc"]:
            path += f"[{part}]" if isinstance(part, int) else ("." if path else "") + str(part)
        issues.append({"path": path or "$", "code": error["type"], "message": error["msg"]})
    return issues


def json_error(exc: json.JSONDecodeError, path: str = "$") -> dict:
    """Locate invalid JSON without echoing its potentially sensitive contents."""
    return {"path": path, "code": "invalid_json", "message": exc.msg,
            "line": exc.lineno, "column": exc.colno, "position": exc.pos}


# ---------------------------------------------------------------------------
# JSON 容错解析
# ---------------------------------------------------------------------------

# 整段被围栏包住（从头到尾）；正文里可以再出现 ```，取最外层
_WRAPPED_RE = re.compile(r"^\s*```[ \t]*(?:json5?)?[ \t]*\n?(.*?)\n?[ \t]*```\s*$", re.S | re.I)
# 说明文字中间夹着一段围栏
_EMBEDDED_RE = re.compile(r"```[ \t]*(?:json5?)?[ \t]*\n?(.*?)\n?[ \t]*```", re.S | re.I)
_TOP_LEVEL = ("dict", "list", "any")
_MISSING = object()  # json.loads 的哨兵：None 是合法 JSON 值（null）

# 沿用原技能侧 llm_json 的日志通道名，已有的日志检索不用改
logger = logging.getLogger("jiuwen.llm_json")


class LLMJsonError(ValueError):
    """模型生成的 JSON 无法解析或不符合类型契约。"""


def record_warning(warnings: list[str] | None, message: str) -> None:
    """记录一次「靠容错才继续」的告警。

    调用方持有告警列表时追加进去（可随结果返回给上层）；否则写 stderr 日志。
    绝不写 stdout——skill 脚本的 stdout 是与 agent 的契约。
    """
    if warnings is None:
        logger.warning("[llm_json] %s", message)
    else:
        warnings.append(message)


def _fenced_body(text: str) -> str | None:
    match = _WRAPPED_RE.match(text) or _EMBEDDED_RE.search(text)
    return match.group(1).strip() if match else None


def _outermost_span(text: str) -> str:
    """截取首个 ``{`` / ``[`` 到最后一个配对闭合符之间的片段。"""
    starts = [index for index in (text.find("{"), text.find("[")) if index >= 0]
    if not starts:
        return text
    start = min(starts)
    closer = "}" if text[start] == "{" else "]"
    end = text.rfind(closer)
    return text[start:end + 1] if end > start else text


def _repair(text: str) -> tuple[Any, str | None]:
    try:
        from json_repair import loads as repair_loads  # noqa: PLC0415
    except ImportError:
        return None, "json_repair 不可用"
    try:
        return repair_loads(text), None
    except Exception as exc:  # noqa: BLE001 - 第三方库错误类型不稳定
        return None, str(exc)


def _try_load(text: str) -> tuple[Any, str | None]:
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        return _MISSING, exc.msg


def _check(parsed: Any, expect: str | None) -> Any:
    if expect == "dict" and not isinstance(parsed, dict):
        raise LLMJsonError(f"顶层必须是对象，实际是 {type(parsed).__name__}")
    if expect == "list" and not isinstance(parsed, list):
        raise LLMJsonError(f"顶层必须是数组，实际是 {type(parsed).__name__}")
    return parsed


def loads(text: str, expect: str | None = None,
          warnings: list[str] | None = None, *, repair: bool = True) -> Any:
    """把模型输出标准化为 Python 对象。

    依次尝试：原文 → 剥围栏 → 截取 JSON 片段 → json_repair（``repair=True`` 时）。
    合法 JSON 永远原样解析，不会被剥围栏或修复改动。

    Args:
        text: 模型原始输出，可以是裸 JSON、围栏包裹或带前后说明文字。
        expect: ``"dict"`` / ``"list"`` / ``None``，校验顶层类型。
        warnings: 告警收集列表；不传则写 ``jiuwen.llm_json`` 的 warning 日志。
        repair: 是否用 json_repair 兜底。要「宁可失败重试，也不接受补全出来的残缺结果」
            的调用方传 False。

    Returns:
        解析后的对象。

    Raises:
        LLMJsonError: 所有手段都失败，或顶层类型不符。
    """
    if expect is not None and expect not in _TOP_LEVEL:
        raise ValueError(f"expect 只支持 {_TOP_LEVEL}")
    raw = (text or "").strip()
    if raw.startswith("﻿"):  # stdin / 非 utf-8-sig 读取路径残留的 BOM
        raw = raw.lstrip("﻿").lstrip()
    if not raw:
        raise LLMJsonError("JSON 内容为空")

    parsed, error = _try_load(raw)
    if parsed is not _MISSING:
        return _check(parsed, expect)

    body = _fenced_body(raw)
    if body is not None:
        record_warning(warnings, "输入带 markdown 围栏，已剥离后解析")
        raw = body
        parsed, error = _try_load(raw)
        if parsed is not _MISSING:
            return _check(parsed, expect)

    span = _outermost_span(raw)
    if span != raw:
        parsed, _ = _try_load(span)
        if parsed is not _MISSING:
            record_warning(warnings, "输入混有说明文字，已截取 JSON 片段解析")
            return _check(parsed, expect)

    if not repair:
        raise LLMJsonError(f"不是合法 JSON：{error}")
    repaired, repair_error = _repair(raw)
    if repair_error:
        raise LLMJsonError(
            "不是合法 JSON：" + "；".join(item for item in (error, repair_error) if item)
        )
    record_warning(warnings, f"JSON 语法不合法（{error}），已用 json_repair 修复")
    return _check(repaired, expect)


def load_file(path: str | Path, expect: str | None = None,
              warnings: list[str] | None = None) -> Any:
    """读取 JSON 文件并标准化（utf-8-sig 兼容 BOM）。"""
    file_path = Path(path).expanduser()
    return loads(file_path.read_text(encoding="utf-8-sig"), expect=expect, warnings=warnings)


def as_items(value: Any) -> list[Any]:
    """把「可能是单值」的字段归一化为列表。"""
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def as_dicts(value: Any) -> list[dict[str, Any]]:
    """归一化为对象列表，非对象条目丢弃。"""
    return [item for item in as_items(value) if isinstance(item, dict)]


def as_text_items(value: Any) -> list[Any]:
    """文本条目：字符串按单条处理，空值丢弃。"""
    return [item for item in as_items(value) if item not in (None, "")]


def require(value: Any, expect: type | tuple[type, ...], path: str) -> Any:
    """类型断言，失败时报出字段路径（供「大声失败」场景使用）。"""
    if not isinstance(value, expect):
        names = " / ".join(item.__name__ for item in (expect if isinstance(expect, tuple) else (expect,)))
        raise LLMJsonError(f"{path}: 必须是 {names}，实际是 {type(value).__name__}")
    return value
