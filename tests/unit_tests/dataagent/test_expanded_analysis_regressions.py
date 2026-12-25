# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression coverage for actual service findings from the expanded review."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.service.v1.domains import analysis  # noqa: F401  登记 /v1 分析接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

REPO = Path(__file__).resolve().parents[3]
SKILLS = REPO / "dataswarm/skills"


def test_analysis_history_requires_verified_workspace_owner(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.analysis import fetch_service, task_store

    ctx = SimpleNamespace(workspace_id="mine", metadata_db_ref=f"sqlite://{tmp_path / 'meta.db'}")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: ctx)
    # 地址里的工作空间一律解析成 mine；请求处理期间不改动进程里的上下文
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: ctx)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    aid = fetch_service.start({"question_raw": "test"})["analysis_id"]
    state = task_store.get(aid)
    state["analysis_id"] = "mine"
    task_store.create(state, "session")
    with task_store.mutate(aid) as current:
        current["status"] = "failed"
    monkeypatch.setattr(task_store, "list_states", lambda **options: [task_store.get("mine")])
    listed = data_of(call("GET", "/v1/workspaces/mine/analyses")[1])["items"]
    assert [x["analysis_id"] for x in listed] == ["mine"]
    assert data_of(call("GET", "/v1/workspaces/mine/analyses/mine")[1])["analysis_id"] == "mine"
    assert call("GET", "/v1/workspaces/mine/analyses/other")[0] == 404
    assert call("GET", "/v1/workspaces/mine/analyses/legacy")[0] == 404


def test_nl2sql_exports_are_unique_and_preserve_truncation(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SKILLS / "nl2sql/scripts"))
    spec = importlib.util.spec_from_file_location("review_nl2sql_export", SKILLS / "nl2sql/scripts/execute_sql.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(module, "query", lambda sql, **kw: {"columns": ["v"], "rows": [[sql]], "truncated": True})
    first, second = module.execute_sql("first"), module.execute_sql("second")
    assert first["truncated"] and second["truncated"]
    assert first["export"]["file"] != second["export"]["file"]
    assert "first" in Path(first["export"]["file"]).read_text(encoding="utf-8")
    assert "second" not in Path(first["export"]["file"]).read_text(encoding="utf-8")
