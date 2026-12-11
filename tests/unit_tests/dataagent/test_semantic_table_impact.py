# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Table and view removal can affect bindings without a column identity."""
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.metrics.model import BINDING_FAILED
from dataswarm.knowledge.engine.semantic import impact
from dataswarm.knowledge.engine.semantic.fingerprint import ChangeEvent


@pytest.mark.parametrize("kind,label", [("tbl", "表"), ("view", "视图")])
def test_removed_table_or_view_downgrades_matching_bindings_without_column_lookup(monkeypatch, tmp_path, kind, label):
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    meta_ref = f"sqlite://{tmp_path / 'metadata.db'}"
    ensure_system_schema(meta_ref)
    source_ref = "postgresql://fixture/app"
    bindings = [
        SimpleNamespace(binding_id="matched", datasource_ref=source_ref, source_table="app.orders", columns=["amount"]),
        SimpleNamespace(binding_id="other-table", datasource_ref=source_ref, source_table="app.customers", columns=["amount"]),
        SimpleNamespace(binding_id="other-source", datasource_ref="postgresql://other/app", source_table="app.orders", columns=["amount"]),
    ]
    updated, saved = [], []
    monkeypatch.setattr(impact.workspace_context, "current_workspace",
                        lambda: SimpleNamespace(workspace_id="fixture", metadata_db_ref=meta_ref))
    monkeypatch.setattr(impact.metric_store, "list_defs",
                        lambda workspace, **kwargs: [SimpleNamespace(metric_id="metric")])
    monkeypatch.setattr(impact.metric_store, "list_revisions",
                        lambda metric_id, **kwargs: [SimpleNamespace(revision_id="revision")])
    monkeypatch.setattr(impact.metric_store, "list_bindings", lambda revision, **kwargs: bindings)
    monkeypatch.setattr(impact.metric_store, "update_binding_status", lambda *args, **kwargs: updated.append((args, kwargs)))

    def save(source_id, event, metric_id, reason, **kwargs):
        saved.append(reason)
        return {"metric_id": metric_id, "reason": reason}

    monkeypatch.setattr(impact, "_save_alert", save)
    event = ChangeEvent(f"{kind}:postgresql:source:app.orders", kind, "removed", "high")
    alerts = impact.propagate("source", [event], source_ref)
    assert len(updated) == 1 and updated[0][0] == ("matched", BINDING_FAILED)
    assert label in updated[0][1]["verify_detail"] and "app.orders" in updated[0][1]["verify_detail"]
    assert saved == [updated[0][1]["verify_detail"]]
    assert len(alerts) == 1
