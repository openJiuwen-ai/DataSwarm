# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AnalysisClient 的失败异常保留 ``/v1`` 错误协议：码、retryable、字段明细。

宿主分支按稳定码判断失败种类，不解析说明文字（设计 02 §1.2、S17）；
消息以码开头，模型在工具结果里看到的第一段就是可定位的码。
"""
from __future__ import annotations

from dataswarm.knowledge.client.analysis_client import (
    KnowledgeServiceFailed,
    KnowledgeServiceRejected,
    _failure,
)


def test_4xx_is_rejected_error_carrying_code_retryable_and_details():
    failure = _failure(422, {"request_id": "req_1", "trace_id": "tr_1", "error": {
        "code": "VALIDATION_FAILED", "message": "请求体校验失败", "retryable": False,
        "details": {"fields": [{"name": "body.tasks", "reason": "missing", "message": "缺少必填字段"}]},
    }})
    assert isinstance(failure, KnowledgeServiceRejected)
    assert isinstance(failure, ValueError)  # 既有捕获语义不变
    assert (failure.status, failure.code, failure.retryable) == (422, "VALIDATION_FAILED", False)
    assert failure.details["fields"][0]["name"] == "body.tasks"
    text = str(failure)
    assert text.startswith("VALIDATION_FAILED: ")
    assert "body.tasks" in text


def test_5xx_is_failed_error_and_retryable_follows_the_envelope():
    unavailable = _failure(503, {"error": {"code": "SOURCE_UNAVAILABLE", "message": "x", "retryable": True}})
    assert isinstance(unavailable, KnowledgeServiceFailed)
    assert isinstance(unavailable, RuntimeError)  # 既有捕获语义不变
    assert (unavailable.status, unavailable.code, unavailable.retryable) == (503, "SOURCE_UNAVAILABLE", True)
    internal = _failure(500, {"error": {"code": "INTERNAL_ERROR", "message": "处理请求时出错", "retryable": False}})
    assert isinstance(internal, KnowledgeServiceFailed)
    assert (internal.status, internal.code, internal.retryable) == (500, "INTERNAL_ERROR", False)


def test_message_defaults_stay_compatible():
    bare = _failure(404, {"error": {"code": "ANALYSIS_NOT_FOUND", "retryable": False}})
    assert bare.code == "ANALYSIS_NOT_FOUND"
    assert str(bare) == "ANALYSIS_NOT_FOUND"
    shapeless = _failure(500, {"status": "error"})
    assert isinstance(shapeless, KnowledgeServiceFailed)
    assert str(shapeless) == "knowledge service request failed"
    assert shapeless.code == "" and shapeless.details == {}
