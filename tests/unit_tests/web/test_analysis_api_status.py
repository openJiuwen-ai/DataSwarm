# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 分析接口的错误映射：PermissionError 必须落 403（第二轮重构台账 A-3）。

账本对敏感列 raise PermissionError（explore docstring 承诺 403）。它如果被当成服务器内部错误
落 500，dwcli 透传 http_code 后 LLM 会把它当可重试错误浪费预算。请求经 ``/v1`` 路由分发
（见 ``edke_helpers``），状态码沿用旧接口的选择。
"""
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import runtime_api
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.service.v1.domains import analysis as analysis_routes  # noqa: F401  登记接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call

_ACTION = "/v1/workspaces/ws/analyses/a1:step"
_BODY = {"attempt_id": "x", "task_id": "t1", "lease": "L"}


@pytest.fixture(autouse=True)
def workspace(monkeypatch):
    """这些用例只关心账本抛出异常时接口怎么回答：工作空间只要能解析。"""
    context = SimpleNamespace(workspace_id="ws", metadata_db_ref="sqlite://", business_db_ref="duckdb://test")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)


def _post() -> tuple[int, dict]:
    status, payload = call("POST", _ACTION, _BODY)
    return status, payload


def test_permission_error_maps_403(monkeypatch):
    def _raise(*_args):
        raise PermissionError("列 t.c 为敏感列，禁止取值探查")

    monkeypatch.setattr(runtime_api, "handle", _raise)
    status, payload = _post()
    error = payload["error"]
    assert status == 403
    assert error["code"] == "ACCESS_DENIED" and error["retryable"] is False
    assert "敏感列" in error["message"]


def test_value_error_still_maps_400(monkeypatch):
    def _raise(*_args):
        raise ValueError("bad request payload")

    monkeypatch.setattr(runtime_api, "handle", _raise)
    status, payload = _post()
    assert status == 400
    assert payload["error"]["code"] == "BAD_REQUEST" and payload["error"]["message"] == "bad request payload"


def test_unexpected_error_still_maps_500(monkeypatch):
    def _raise(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(runtime_api, "handle", _raise)
    status, payload = _post()
    assert status == 500
    assert payload["error"]["code"] == "INTERNAL_ERROR" and "boom" not in str(payload)


@pytest.mark.parametrize("endpoint", ["execute", "compile", "plan", "context", "probe", "check-join"])
def test_retired_execution_endpoints_are_unavailable(monkeypatch, endpoint):
    monkeypatch.setattr(runtime_api, "handle", lambda *_: pytest.fail("retired route must not dispatch"))
    status, payload = call("POST", f"/v1/workspaces/ws/analyses/{endpoint}", {"sql": "select 1"})
    # /analyses/{编号} 这个形状现在只用于读取，所以这些旧地址是「方法不支持」；取数动作各自有显式接口
    assert status == 405
    assert payload["error"]["code"] == "METHOD_NOT_ALLOWED"
