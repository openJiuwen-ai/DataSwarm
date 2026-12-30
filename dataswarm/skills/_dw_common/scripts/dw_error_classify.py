#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dw_error_classify.py —— 跨 skill 错误分类纯函数（唯一真相源）。

从 nl2sql/_db_client.py classify_error 提升而来（方言收敛批次 2-G7，
轻量版）。nl2sql 保留薄委托，其他 skill
（execute_sql 等）按需 import，不再各自裸抛异常文本。

error_phase 三值（输出统一阶段归因，帮 Agent 判断失败发生在哪一层）：
  - SQL_VALIDATION：生成期静态校验（render / plan_to_tasks 校验器）
  - SQL_DRY_RUN：执行前预检（EXPLAIN / LIMIT 0 包装）
  - SQL_EXECUTION：真执行报错（本文件的分类目标）

分类顺序：`/v1` 稳定错误码（服务端把码放在消息开头，见 ``dw_client._err_msg``）
→ 数据库错误文本启发式。稳定码的 retry 与服务端 ``errors.py`` 的登记值一致，
一致性由 tests/unit_tests/dwcli/test_dw_error_classify.py 对照登记表锁住；
服务端新增码时先在这里补一行，别让它落进 UNKNOWN 的默认可重试。
"""
from __future__ import annotations

import re
import subprocess

# SQL 执行错误分类（error_phase=SQL_EXECUTION）
_TABLE_NOT_FOUND_RE = re.compile(
    r"Catalog Error: Table with name .+ does not exist|"
    r"Catalog Error: Table with name .+ not found"
)
_COLUMN_NOT_FOUND_RE = re.compile(r"Catalog Error: Column with name .+ does not exist")
# 裸表名在多个 schema 下同名：不是拼写错误，也不是服务故障——改写全限定名即可。
_AMBIGUOUS_TABLE_RE = re.compile(r"is ambiguous across schemas", re.IGNORECASE)
_SYNTAX_RE = re.compile(
    r"errCode\s*=\s*2|mismatched input|Parse error|Syntax error|syntax error"
    r"|\(1064,|\(1105,|ParserException|Binder Error|Catalog Error",
    re.IGNORECASE,
)

#: `/v1` 稳定错误码 → (kind, retryable)。消息以「码: 」开头时按前缀锚定匹配，
#: 不会误伤同族码（``QUERY_VALIDATION_FAILED`` 不匹配 ``VALIDATION_FAILED``）。
#: retry 必须与服务端登记的 retryable 一致（测试锁住）。刻意不登记的：
#: ``CONNECTOR_ERROR``（数据库原文在 detail 里，交给文本启发式）和
#: ``QUERY_VALIDATION_FAILED``（见 classify_error 里的特例）。
_STABLE_CODES: dict[str, tuple[str, bool]] = {
    "VALIDATION_FAILED": ("VALIDATION_FAILED", False),
    "ACCESS_DENIED": ("PERMISSION_DENIED", False),
    "SOURCE_DISABLED": ("PERMISSION_DENIED", False),
    "AUTHENTICATION_FAILED": ("AUTHENTICATION_FAILED", False),
    "GRANT_INVALID": ("AUTHENTICATION_FAILED", False),
    "SOURCE_NOT_FOUND": ("SOURCE_NOT_FOUND", False),
    "WORKSPACE_NOT_FOUND": ("WORKSPACE_NOT_FOUND", False),
    "WORKSPACE_CONTEXT_ERROR": ("WORKSPACE_CONTEXT_ERROR", False),
    "DB_REF_NOT_ALLOWED": ("WORKSPACE_CONTEXT_ERROR", False),
    "NOT_FOUND": ("NOT_FOUND", False),
    "ANALYSIS_NOT_FOUND": ("NOT_FOUND", False),
    "SESSION_NOT_FOUND": ("NOT_FOUND", False),
    "METRIC_NOT_FOUND": ("NOT_FOUND", False),
    "RELEASE_NOT_FOUND": ("NOT_FOUND", False),
    "TASK_NOT_FOUND": ("NOT_FOUND", False),
    "ARTIFACT_NOT_FOUND": ("NOT_FOUND", False),
    "ARTIFACT_EXPIRED": ("NOT_FOUND", False),
    "TASK_NOT_FINALIZABLE": ("TASK_CONFLICT", False),
    "TASK_CONFLICT": ("TASK_CONFLICT", False),
    "CAPABILITY_UNSUPPORTED": ("CAPABILITY_UNSUPPORTED", False),
    "FILE_ACCESS_DENIED": ("FILE_ACCESS_DENIED", False),
    "IDEMPOTENCY_CONFLICT": ("IDEMPOTENCY_CONFLICT", False),
    "IDEMPOTENCY_KEY_REQUIRED": ("BAD_REQUEST", False),
    "PAYLOAD_TOO_LARGE": ("PAYLOAD_TOO_LARGE", False),
    "BAD_REQUEST": ("BAD_REQUEST", False),
    "INVALID_JSON": ("BAD_REQUEST", False),
    "INVALID_PAGE_TOKEN": ("BAD_REQUEST", False),
    "METHOD_NOT_ALLOWED": ("BAD_REQUEST", False),
    "INTERNAL_ERROR": ("INTERNAL_ERROR", False),
    "CONNECTOR_DEPENDENCY_MISSING": ("CONNECTOR_DEPENDENCY_MISSING", False),
    "IDEMPOTENCY_IN_PROGRESS": ("IDEMPOTENCY_IN_PROGRESS", True),
    "SOURCE_UNAVAILABLE": ("SERVICE_UNAVAILABLE", True),
    "METADATA_UNAVAILABLE": ("SERVICE_UNAVAILABLE", True),
    "CREDENTIAL_UNAVAILABLE": ("SERVICE_UNAVAILABLE", True),
    "GRAPH_UNAVAILABLE": ("SERVICE_UNAVAILABLE", True),
    "OBJECT_STORAGE_UNAVAILABLE": ("SERVICE_UNAVAILABLE", True),
    "IDEMPOTENCY_STORE_UNAVAILABLE": ("SERVICE_UNAVAILABLE", True),
    "SERVICE_UNAVAILABLE": ("SERVICE_UNAVAILABLE", True),
    "RATE_LIMITED": ("RATE_LIMITED", True),
    "REQUEST_TIMEOUT": ("TIMEOUT", True),
    "UPSTREAM_TIMEOUT": ("TIMEOUT", True),
}


def _stable_kind(msg: str) -> tuple[str, bool] | None:
    """按消息开头的稳定码查表；没有稳定码或码不在开头时返回 ``None``。"""
    for code, kind in _STABLE_CODES.items():
        if msg == code or msg.startswith(f"{code}: "):
            return kind
    return None


def classify_error(exc: Exception) -> tuple[str, str, bool]:
    """按错误文本分类异常 → (error_type, message, retryable)。

    MySQL 错误码走 ``(code,`` 前缀匹配（pymysql 文本形态）；DuckDB 走
    ParserException / Binder Error / Catalog Error 文本（无错误码）。
    Catalog Error 表/列分支先于通用 not found——列不存在要改 SELECT，
    表不存在要换表，修复动作不同。
    """
    msg = str(exc)
    stable = _stable_kind(msg)
    if stable is not None:
        return stable[0], msg, stable[1]
    if msg.startswith("QUERY_VALIDATION_FAILED:"):
        # 服务端把这个码同时用于参数校验（dataset 歧义、values 列名、只读校验）
        # 和数据库原文拒绝。数据库原文走文本启发式（改 SQL 才有用）；其余按契约
        # 不可重试——同样的请求重发必然同样失败，按消息修正请求参数。
        by_text = _classify_by_text(msg, exc)
        if by_text is not None:
            return by_text
        return "QUERY_VALIDATION_FAILED", msg, False
    by_text = _classify_by_text(msg, exc)
    return by_text if by_text is not None else ("UNKNOWN", msg, True)


def _classify_by_text(msg: str, exc: Exception) -> tuple[str, str, bool] | None:
    """数据库错误文本启发式；匹配不到返回 ``None``（调用方决定兜底）。"""

    def _has_code(*codes: int) -> bool:
        return any(f"({c}," in msg for c in codes)

    if _has_code(1142, 1143) or "Access denied" in msg:
        return "PERMISSION_DENIED", msg, False
    if isinstance(exc, subprocess.TimeoutExpired):
        return "SERVICE_TIMEOUT", "CLI service request timed out", True
    if _has_code(3024, 20101) or "Query timeout" in msg:
        return "TIMEOUT", msg, True
    if _AMBIGUOUS_TABLE_RE.search(msg):
        return "AMBIGUOUS_TABLE", msg, True
    if _TABLE_NOT_FOUND_RE.search(msg):
        return "TABLE_NOT_FOUND", msg, False
    if _COLUMN_NOT_FOUND_RE.search(msg):
        return "COLUMN_NOT_FOUND", msg, False
    if _has_code(1146, 1051) or "doesn't exist" in msg or "not found" in msg.lower():
        return "TABLE_NOT_FOUND", msg, False
    if _SYNTAX_RE.search(msg):
        return "SYNTAX_ERROR", msg, True
    return None


# error_type → 修复建议（与 nl2sql SUGGESTIONS 同口径，消费方可覆盖）
SUGGESTIONS: dict[str, str] = {
    "VALIDATION_FAILED": "按字段明细修正请求参数后重发；原样重试必然复现",
    "QUERY_VALIDATION_FAILED": "按消息修正 dataset/列名或只读约束后重发；原样重试必然复现",
    "PERMISSION_DENIED": "联系 DBA 申请该表的 select 权限",
    "AUTHENTICATION_FAILED": "实例令牌或执行授权无效；确认调用环境，或联系实例维护者",
    "SOURCE_NOT_FOUND": "确认 source_id 属于当前工作空间（dwcli datasource current）",
    "WORKSPACE_NOT_FOUND": "确认工作空间编号（dwcli datasource current，或读空间列表）",
    "WORKSPACE_CONTEXT_ERROR": "工作空间上下文无效；在前端选定空间后重试",
    "NOT_FOUND": "确认资源编号属于当前工作空间且存在",
    "CAPABILITY_UNSUPPORTED": "该数据源不支持此项能力；换用支持的源或调整请求",
    "FILE_ACCESS_DENIED": "文件路径不在允许范围内；确认路径后重试",
    "IDEMPOTENCY_CONFLICT": "同一幂等键已用于不同请求；核对请求内容或换新键重发",
    "IDEMPOTENCY_IN_PROGRESS": "同一幂等键的请求还在处理；稍候用同一把键原样重试",
    "PAYLOAD_TOO_LARGE": "请求体超过上限；缩减内容后重发",
    "BAD_REQUEST": "按消息修正请求参数后重发；原样重试必然复现",
    "INTERNAL_ERROR": "服务端内部错误；按 request_id 查引擎日志，勿盲目重试",
    "CONNECTOR_DEPENDENCY_MISSING": "服务端缺少该数据源的驱动；联系维护者安装后重试",
    "SERVICE_UNAVAILABLE": "依赖暂时不可用；稍候原样重试",
    "RATE_LIMITED": "请求过于频繁；稍候原样重试",
    "TABLE_NOT_FOUND": "确认表名拼写或检查 information_schema.tables",
    "AMBIGUOUS_TABLE": '表名在多个 schema 下同名，改用全限定名（如 "schema"."table"）',
    "COLUMN_NOT_FOUND": "确认列名拼写，用 get_schema.py 重新拉取表结构",
    "SYNTAX_ERROR": "检查 SQL 语法，参考 SQL 方言注意事项",
    "TIMEOUT": "添加 LIMIT 或收紧 WHERE 条件后重试",
    "SERVICE_TIMEOUT": "确认服务可达后重试当前读取，不修改查询口径或过滤条件",
    "UNKNOWN": "查看数据库日志或重试",
}


def with_phase(error_type: str, phase: str = "SQL_EXECUTION") -> dict:
    """错误分类结果 → 带 error_phase 的 dict（统一输出形态）。"""
    return {
        "error_type": error_type,
        "error_phase": phase,
        "suggestion": SUGGESTIONS.get(error_type, ""),
    }
