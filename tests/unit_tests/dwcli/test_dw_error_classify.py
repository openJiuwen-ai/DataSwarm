# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dw_error_classify 分类纯函数单测：服务端稳定码识别与重试语义。

重点：`/v1` 的 422 校验失败必须归 VALIDATION_FAILED 且不可重试——
同样的请求重发必然同样失败，原样重试只会白烧轮次。
"""
from __future__ import annotations

import sys
from pathlib import Path

_SKILLS = Path("dataswarm/skills")
sys.path.insert(0, str(_SKILLS / "_dw_common" / "scripts"))
import dw_error_classify as ec


def test_validation_failed_is_not_retryable_and_points_at_fields():
    exc = RuntimeError("VALIDATION_FAILED: 请求体校验失败 | body.limit: range: 必须在 -∞ 到 10000 之间")
    kind, msg, retry = ec.classify_error(exc)
    assert (kind, retry) == ("VALIDATION_FAILED", False)
    assert "body.limit" in msg
    assert "字段明细" in ec.SUGGESTIONS[kind]


def test_query_validation_failed_still_classifies_by_sql_text():
    """同族码 QUERY_VALIDATION_FAILED（数据库拒绝 SQL）不按请求校验分类，走 SQL 文本分支。"""
    exc = RuntimeError("QUERY_VALIDATION_FAILED: Catalog Error: Column with name nope does not exist")
    kind, _msg, retry = ec.classify_error(exc)
    assert (kind, retry) == ("COLUMN_NOT_FOUND", False)


def test_query_validation_failed_param_message_is_not_retryable():
    """QUERY_VALIDATION_FAILED 的参数类消息（dataset 歧义等）不落 UNKNOWN 的默认可重试。"""
    exc = RuntimeError("QUERY_VALIDATION_FAILED: dataset is absent or ambiguous; use a catalog sql_identifier")
    kind, msg, retry = ec.classify_error(exc)
    assert (kind, retry) == ("QUERY_VALIDATION_FAILED", False)
    assert "dataset" in msg


def test_connector_error_text_still_classifies_by_sql():
    """CONNECTOR_ERROR 不在稳定码表里：数据库原文继续走文本启发式。"""
    kind, _msg, retry = ec.classify_error(RuntimeError("CONNECTOR_ERROR: Catalog Error: Column with name nope does not exist"))
    assert (kind, retry) == ("COLUMN_NOT_FOUND", False)


def test_denied_and_missing_codes_follow_server_semantics():
    """403/404 家族：固定不可重试，且不再把资源缺失误归 TABLE_NOT_FOUND。"""
    denied = ec.classify_error(RuntimeError("ACCESS_DENIED: 没有权限执行这个操作"))
    assert (denied[0], denied[2]) == ("PERMISSION_DENIED", False)
    disabled = ec.classify_error(RuntimeError("SOURCE_DISABLED: 数据源已经停用"))
    assert (disabled[0], disabled[2]) == ("PERMISSION_DENIED", False)
    missing = ec.classify_error(RuntimeError("SOURCE_NOT_FOUND: 数据源不存在或不属于这个工作空间"))
    assert (missing[0], missing[2]) == ("SOURCE_NOT_FOUND", False)
    analysis = ec.classify_error(RuntimeError("ANALYSIS_NOT_FOUND: analysis not found in current workspace"))
    assert (analysis[0], analysis[2]) == ("NOT_FOUND", False)


def test_unavailable_stays_retryable_and_conflicts_do_not():
    """依赖不可用可重试；幂等冲突/限流分别按契约。"""
    assert ec.classify_error(RuntimeError("SOURCE_UNAVAILABLE: 数据源暂时不可达"))[2] is True
    assert ec.classify_error(RuntimeError("IDEMPOTENCY_IN_PROGRESS: 同一个幂等键的请求还在处理中"))[2] is True
    assert ec.classify_error(RuntimeError("RATE_LIMITED: 请求过于频繁"))[2] is True
    assert ec.classify_error(RuntimeError("IDEMPOTENCY_CONFLICT: 同一个幂等键已经用于另一个不同的请求"))[2] is False
    assert ec.classify_error(RuntimeError("INTERNAL_ERROR: 处理请求时出错"))[2] is False


def test_stable_codes_match_server_registry():
    """协议同步锁：表里每个码都在服务端登记，且 retry 与登记的 retryable 一致。"""
    from dataswarm.knowledge.service.v1 import errors, registry

    registry.load()  # 域级错误码在各域模块 import 时登记，先装载全量登记表
    codes = errors.all_codes()
    for code, (_kind, retry) in ec._STABLE_CODES.items():
        entry = codes.get(code)
        assert entry is not None, f"未登记的稳定码: {code}"
        assert entry.retryable == retry, f"{code} 的 retry 与服务端登记不一致"
