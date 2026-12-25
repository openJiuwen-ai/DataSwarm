# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""sql 接口经 ``/v1`` 路由的单测：请求里的参数怎样传给 service。

业务库的 SQL 挂在数据源下（``/data-sources/{source_id}/sql:*``），工作空间元数据库的在
``/metadata-sql:*``。成功和失败时返回的状态码见 test_sql_controller_http.py；service 层的返回格式见
test_sql_envelope.py。"""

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
        self.calls = []
        self.run_result = {"ok": True, "rows": [], "columns": [], "truncated": False, "row_count": 0, "elapsed_ms": 0}
        self.explain_result = {"ok": True, "explain": []}

    def run_sql(self, db_ref, sql, limit, workspace_id=None, role="business", source_id=None):
        self.calls.append(("run_sql", db_ref, sql, limit, workspace_id, role, source_id))
        return self.run_result

    def explain_sql(self, db_ref, sql, workspace_id=None, role="business", source_id=None):
        self.calls.append(("explain_sql", db_ref, sql, workspace_id, role, source_id))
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


def test_ctrl_post_run(patch_svc, workspace):
    """不带数据源的 SQL 只能是查工作空间自己的元数据库。"""
    status, payload = call("POST", f"{WS}/metadata-sql:execute", {"sql": "SELECT 1", "limit": 5})
    assert patch_svc.calls == [("run_sql", "", "SELECT 1", 5, "ws-1", "metadata", None)]
    assert status == 200 and data_of(payload)["rows"] == []


def test_ctrl_post_run_default_limit(patch_svc, workspace):
    call("POST", f"{SQL}:execute", {"sql": "SELECT 1"})
    assert patch_svc.calls[0][3] == 100


def test_ctrl_post_run_passes_source_and_workspace(patch_svc, workspace, query_log):
    status, _payload = call("POST", f"{SQL}:execute", {"sql": "SELECT 1", "limit": 5})
    assert patch_svc.calls == [("run_sql", "", "SELECT 1", 5, "ws-1", "business", "orders")]
    assert status == 200
    # 旁路记账保留：旧 /sql/run、/datasource/query、/datasource/read(query) 现在都走这一个接口
    assert len(query_log) == 1 and query_log[0]["path"] == "sql_run" and query_log[0]["generated_sql"] == "SELECT 1"


def test_ctrl_post_explain(patch_svc, workspace):
    status, _payload = call("POST", f"{SQL}:preview", {"sql": "SELECT 1"})
    assert patch_svc.calls == [("explain_sql", "", "SELECT 1", "ws-1", "business", "orders")]
    assert status == 200


def test_ctrl_post_unknown_returns_404(patch_svc, workspace):
    assert call("POST", f"{SQL}:unknown", {})[0] == 404


def test_ctrl_get_returns_405(patch_svc, workspace):
    """登记过的地址用错了方法：405（旧接口对 GET 一律 404）。"""
    status, payload = call("GET", f"{SQL}:execute")
    assert status == 405 and payload["error"]["code"] == "METHOD_NOT_ALLOWED"
