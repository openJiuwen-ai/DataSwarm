# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""inspection 端点单测（方案 §4：findings 检索端点）。

service 层契约（persist_run/persist_fixes/query_findings）由 test_inspection_service.py 覆盖。
本文件只测 GET /v1/workspaces/{ws}/inspection-findings 列表检索端点（经 /v1 路由），
POST persist/fix-persist 的路由见 tests/unit_tests/knowledge_engine/v1/test_edke_v1_inspection.py。
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.governance import inspection_api
from dataswarm.knowledge.engine.governance import inspection_service as svc
from dataswarm.knowledge.service.v1.domains import inspection  # noqa: F401 —— 显式导入，登记巡检接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

_FINDINGS = "/v1/workspaces/ws-a/inspection-findings"


@pytest.fixture
def workspace(monkeypatch):
    """测试进程的数据目录里没有登记工作空间：替身出一个 ``ws-a``。"""
    context = workspace_context.WorkspaceContext("ws-a", "测试工作空间", "", "sqlite:///unused.db")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)


@pytest.fixture
def patch_inspection_service(monkeypatch, workspace):
    """替换 inspection_service.query_findings 和引擎的元库解析。"""
    calls = []

    def fake_query_findings(meta_db_ref, run_id, selector=None, keyword=None, limit=20):
        calls.append(("query_findings", meta_db_ref, run_id, selector, keyword, limit))
        return [{"finding_uid": "u1", "dimension": "schema", "summary": "x",
                 "object": {"table": "t1"}}]

    monkeypatch.setattr(svc, "query_findings", fake_query_findings)
    monkeypatch.setattr(inspection_api, "meta_ref", lambda workspace_id=None: ("sqlite:///meta.db", None))
    return calls


# --------------------------------------------------------------------------
# GET /v1/workspaces/{ws}/inspection-findings（列表检索）
# --------------------------------------------------------------------------
def test_get_findings_list(patch_inspection_service):
    """…/inspection-findings?run_id=&q=&limit= → query_findings 列表。"""
    status, payload = call("GET", f"{_FINDINGS}?run_id=run-x&q=nullable&limit=5")
    assert status == 200
    assert len(data_of(payload)["items"]) == 1
    _, meta_ref, run_id, _selector, keyword, limit = patch_inspection_service[0]
    assert meta_ref == "sqlite:///meta.db"
    assert run_id == "run-x"
    assert keyword == "nullable"
    assert limit == 5


def test_get_findings_list_missing_run_id(patch_inspection_service):
    status, payload = call("GET", f"{_FINDINGS}?q=x")
    assert status == 422  # 旧实现 400 run_id_required
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    assert patch_inspection_service == []


def test_get_findings_list_no_keyword(patch_inspection_service):
    """无 q 参数 → keyword=None（全量检索该 run 的 findings）。"""
    status, _payload = call("GET", f"{_FINDINGS}?run_id=run-x")
    assert status == 200
    _, _, _, _, keyword, _ = patch_inspection_service[0]
    assert keyword is None


def test_get_findings_list_default_limit(patch_inspection_service):
    call("GET", f"{_FINDINGS}?run_id=run-x")
    _, _, _, _, _, limit = patch_inspection_service[0]
    assert limit == 20  # 默认


def test_get_findings_list_invalid_limit(patch_inspection_service):
    status, payload = call("GET", f"{_FINDINGS}?run_id=run-x&limit=abc")
    assert status == 422  # 旧实现 400 invalid_limit
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["details"]["fields"][0]["name"] == "limit"


def test_get_findings_list_with_selector(patch_inspection_service):
    """selector query 参数（uid/编号精确定位，fix.py 薄壳依赖）。"""
    status, _payload = call("GET", f"{_FINDINGS}?run_id=run-x&selector=NUL-001")
    assert status == 200
    _, _, _, selector, _, _ = patch_inspection_service[0]
    assert selector == "NUL-001"
