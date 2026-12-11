# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression coverage for actual service findings from the expanded review."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace


from dataswarm.knowledge.engine.analysis import api
from dataswarm.knowledge.engine.common import workspace_context

REPO = Path(__file__).resolve().parents[3]
SKILLS = REPO / "dataswarm/skills"


def test_analysis_history_requires_verified_workspace_owner(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.analysis import fetch_service, task_store

    ctx = SimpleNamespace(workspace_id="mine", metadata_db_ref=f"sqlite://{tmp_path / 'meta.db'}")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: ctx)
    aid = fetch_service.start({"question_raw": "test"})["analysis_id"]
    state = task_store.get(aid)
    state["analysis_id"] = "mine"
    task_store.create(state, "session")
    with task_store.mutate(aid) as current:
        current["status"] = "failed"
    monkeypatch.setattr(task_store, "list_states", lambda: [task_store.get("mine")])
    assert [x["analysis_id"] for x in api.list_sessions()["sessions"]] == ["mine"]
    assert api.get_session("mine") is not None
    assert api.get_session("other") is None
    assert api.get_session("legacy") is None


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
