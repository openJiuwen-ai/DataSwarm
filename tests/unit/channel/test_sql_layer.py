# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""sql 模块的 controller 层单测：请求里的参数怎样传给 service。

成功和失败时返回的状态码见 test_sql_controller_http.py；service 层的返回格式见 test_sql_envelope.py。"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.sql import controller as ctrl
from tests.unit.channel._dataagent_test_helpers import make_handler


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
    monkeypatch.setattr(ctrl, "svc", spy)
    return spy


def test_ctrl_post_run(patch_svc):
    h, resp = make_handler("/api/dataagent/sql/run", {"db_ref": "sqlite:///orders.db", "sql": "SELECT 1", "limit": 5})
    ctrl.handle_post(h, h.parsed)
    assert patch_svc.calls == [("run_sql", "sqlite:///orders.db", "SELECT 1", 5, None, "business", None)]
    assert resp.status == 200


def test_ctrl_post_run_default_limit(patch_svc):
    h, resp = make_handler("/api/dataagent/sql/run", {"sql": "SELECT 1"})
    ctrl.handle_post(h, h.parsed)
    assert patch_svc.calls[0][3] == 100


def test_ctrl_post_run_passes_source_and_workspace(patch_svc):
    h, resp = make_handler(
        "/api/dataagent/sql/run", {"source_id": "orders", "workspace_id": "ws-1", "sql": "SELECT 1", "limit": 5}
    )
    ctrl.handle_post(h, h.parsed)
    assert patch_svc.calls == [("run_sql", "", "SELECT 1", 5, "ws-1", "business", "orders")]
    assert resp.status == 200


def test_ctrl_post_explain(patch_svc):
    h, resp = make_handler("/api/dataagent/sql/explain", {"source_id": "orders", "sql": "SELECT 1"})
    ctrl.handle_post(h, h.parsed)
    assert patch_svc.calls == [("explain_sql", "", "SELECT 1", None, "business", "orders")]
    assert resp.status == 200


def test_ctrl_post_unknown_returns_404(patch_svc):
    h, resp = make_handler("/api/dataagent/sql/unknown", {})
    ctrl.handle_post(h, h.parsed)
    assert resp.status == 404


def test_ctrl_get_returns_404(patch_svc):
    h, resp = make_handler("/api/dataagent/sql/run")
    ctrl.handle_get(h, h.parsed)
    assert resp.status == 404
