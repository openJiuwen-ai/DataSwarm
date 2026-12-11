# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Semantic recall requires a current workspace source identity."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.semantic import service


@pytest.fixture()
def recall_env(monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context

    monkeypatch.setattr(workspace_context, "current_workspace", lambda: SimpleNamespace(workspace_id="ws-1"))
    sources = {
        "src-orders": {"source_id": "src-orders", "workspace_id": "ws-1", "source_type": "mysql",
                       "db_ref": "mysql://db:3306/shop", "enabled": True},
        "src-disabled": {"source_id": "src-disabled", "workspace_id": "ws-1", "source_type": "mysql",
                         "db_ref": "mysql://legacy:3306/old", "enabled": False},
    }
    monkeypatch.setattr(service.datasource_store, "find_local_source",
                        lambda source_id, workspace_id=None: sources.get(source_id))
    captured = {}

    def capture(workspace_id, source_id, question, *, limit=20):
        captured.update(workspace_id=workspace_id, source_id=source_id, question=question, limit=limit)
        return {"tables": [], "query_vectors": [], "warnings": []}

    monkeypatch.setattr(service.vector_store, "recall", capture)
    return captured


def test_explicit_source_reaches_vector_store(recall_env):
    service.vector_recall("src-orders", "各品类成交额", 10)
    assert recall_env == {"workspace_id": "ws-1", "source_id": "src-orders",
                          "question": "各品类成交额", "limit": 10}


def test_db_ref_cannot_select_source(recall_env):
    with pytest.raises(ValueError, match="source_id is required"):
        service.vector_recall("", "问题", db_ref="mysql://db:3306/shop")
    assert recall_env == {}


@pytest.mark.parametrize("source_id", ["src-disabled", "src-foreign", "src-deleted"])
def test_unavailable_source_is_rejected_before_vector_read(recall_env, source_id):
    with pytest.raises(PermissionError, match="source_not_available"):
        service.vector_recall(source_id, "问题")
    assert recall_env == {}


def test_mismatched_ref_is_rejected_before_vector_read(recall_env):
    with pytest.raises(PermissionError, match="source_ref_mismatch"):
        service.vector_recall("src-orders", "问题", db_ref="mysql://other:3306/shop")
    assert recall_env == {}
