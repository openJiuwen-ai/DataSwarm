# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""sql 接口的 HTTP 状态码单测（经 ``/v1`` 路由）。

业务失败不再写成 ``ok: false`` 加 200/500，而是错误 envelope：SQL 被数据库拒绝是 422 ``QUERY_FAILED``，
数据库的报错原文留在 ``message`` 里，连接引用不回显。
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.metrics import store as metrics_store
from dataswarm.knowledge.service.v1.domains import data_sources
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

WS = "/v1/workspaces/ws-1"
SQL = f"{WS}/data-sources/orders/sql"


class _SvcSpy:
    def __init__(self):
        self.run_result = {"ok": True, "rows": [], "columns": [],
                           "truncated": False, "row_count": 0, "elapsed_ms": 0}
        self.explain_result = {"ok": True, "explain": []}

    def run_sql(self, db_ref, sql, limit, workspace_id=None, role="business", source_id=None):
        return self.run_result

    def explain_sql(self, db_ref, sql, workspace_id=None, role="business", source_id=None):
        return self.explain_result


@pytest.fixture
def patch_svc(monkeypatch):
    spy = _SvcSpy()
    monkeypatch.setattr(data_sources, "sql_svc", spy)
    return spy


@pytest.fixture
def workspace(monkeypatch):
    """/v1 路由分发前会解析路径里的工作空间：让它认可 ``ws-1``。"""
    context = workspace_context.WorkspaceContext("ws-1", "ws-1", "", "sqlite:///unused.db")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)


@pytest.fixture(autouse=True)
def query_log(monkeypatch):
    """旁路取数记账收进列表：测试不写元库。"""
    logged = []
    monkeypatch.setattr(metrics_store, "log_query", logged.append)
    return logged


# --------------------------------------------------------------------------
# 成功 → 200
# --------------------------------------------------------------------------
def test_run_success_200(patch_svc, workspace):
    status, payload = call("POST", f"{SQL}:execute", {"sql": "SELECT 1", "limit": 5})
    assert status == 200 and data_of(payload)["rows"] == []


def test_metadata_run_success_200(patch_svc, workspace):
    status, _payload = call("POST", f"{WS}/metadata-sql:execute", {"sql": "SELECT 1"})
    assert status == 200


def test_explain_success_200(patch_svc, workspace):
    status, payload = call("POST", f"{SQL}:preview", {"sql": "SELECT 1"})
    assert status == 200 and data_of(payload)["explain"] == []


# --------------------------------------------------------------------------
# 失败 → 错误 envelope（service 的 ok:false 不再写成 200 或 500）
# --------------------------------------------------------------------------
def test_run_failure_returns_an_error_envelope(patch_svc, workspace):
    patch_svc.run_result = {"ok": False, "error": "boom", "db_ref": "doris://d"}
    status, payload = call("POST", f"{SQL}:execute", {"sql": "SELECT 1"})
    assert status == 422 and payload["error"]["code"] == "QUERY_FAILED"
    assert "boom" in payload["error"]["message"] and "data" not in payload
    assert "db_ref" not in payload["error"].get("details", {})


def test_explain_failure_returns_an_error_envelope(patch_svc, workspace):
    patch_svc.explain_result = {"ok": False, "error": "boom", "db_ref": "d"}
    status, payload = call("POST", f"{SQL}:preview", {"sql": "SELECT 1"})
    assert status == 422 and payload["error"]["code"] == "QUERY_FAILED"


def test_unknown_route_returns_404(patch_svc, workspace):
    assert call("POST", f"{SQL}/unknown", {})[0] == 404


def test_invalid_limit_returns_422(patch_svc, workspace):
    """limit 非数字 → 请求体校验失败（旧接口是 400 bad_request）。"""
    status, payload = call("POST", f"{SQL}:execute", {"sql": "SELECT 1", "limit": "abc"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["details"]["fields"][0]["name"] == "body.limit"
