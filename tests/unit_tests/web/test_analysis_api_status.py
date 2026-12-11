# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis HTTP 面错误映射：PermissionError 必须落 403（第二轮重构台账 A-3）。

`explore.probe/check_join` 对敏感列 raise PermissionError（docstring 承诺
403），但 api 层只映射 (TypeError, ValueError)→400 / Exception→500——
权限拒绝被当成服务器内部错误，dwcli 透传 http_code 后 LLM 会把它当
可重试错误浪费预算。
"""
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import api, runtime_api


class _Handler:
    def __init__(self):
        self.headers = {"Content-Length": "0"}
        self.responses = []

    def _write_json(self, code, payload):
        self.responses.append((code, payload))


def _post(endpoint: str) -> tuple[_Handler, SimpleNamespace]:
    handler = _Handler()
    return handler, SimpleNamespace(path=f"/api/dataagent/analysis/{endpoint}")


@pytest.fixture(autouse=True)
def runtime_body(monkeypatch):
    monkeypatch.setattr(api, "_read_body", lambda _: {"action": "fetch-step", "payload": {}})


@pytest.mark.parametrize("endpoint", ["runtime"])
def test_permission_error_maps_403(monkeypatch, endpoint):
    def _raise(body):
        raise PermissionError("列 t.c 为敏感列，禁止取值探查")

    monkeypatch.setattr(runtime_api, "handle", lambda *args: _raise(args))
    handler, parsed = _post(endpoint)
    api.handle_post(handler, parsed)
    code, payload = handler.responses[0]
    assert code == 403
    assert payload["error"] == "forbidden"
    assert "敏感列" in payload["detail"]


def test_value_error_still_maps_400(monkeypatch):
    def _raise(body):
        raise ValueError("bad request payload")

    monkeypatch.setattr(runtime_api, "handle", lambda *args: _raise(args))
    handler, parsed = _post("runtime")
    api.handle_post(handler, parsed)
    code, _payload = handler.responses[0]
    assert code == 400


def test_unexpected_error_still_maps_500(monkeypatch):
    def _raise(body):
        raise RuntimeError("boom")

    monkeypatch.setattr(runtime_api, "handle", lambda *args: _raise(args))
    handler, parsed = _post("runtime")
    api.handle_post(handler, parsed)
    code, _payload = handler.responses[0]
    assert code == 500


@pytest.mark.parametrize("endpoint", ["execute", "compile", "plan", "context", "probe", "check-join"])
def test_retired_execution_endpoints_are_unavailable(monkeypatch, endpoint):
    monkeypatch.setattr(runtime_api, "handle", lambda *_: pytest.fail("retired route must not dispatch"))
    handler, parsed = _post(endpoint)
    api.handle_post(handler, parsed)
    assert handler.responses[0][0] == 404
