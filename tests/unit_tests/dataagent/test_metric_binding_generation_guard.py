"""Published metric compilation rejects failed dependency bindings before source access."""

from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.metrics import service
from dataswarm.knowledge.engine.metrics.errors import BindingUnbound
from dataswarm.knowledge.engine.metrics.model import Binding, MetricRevision, QuerySpec, Release


@pytest.mark.parametrize("entry", [service.compile_only, service.query])
def test_dependency_binding_failure_precedes_source_access(monkeypatch, entry):
    selected = MetricRevision("selected-revision", "selected", "ws", 1,
                              definition_ref="revenue_ratio", dependencies=("revenue",))
    dependency = MetricRevision("dependency-revision", "dependency", "ws", 1,
                                definition_ref="revenue")
    release = Release("release", "ws", revision_ids=(selected.revision_id, dependency.revision_id))
    failed = Binding("failed-binding", dependency.revision_id, "ws", datasource_ref="sqlite://old.db",
                     source_table="orders", verify_status="failed", verify_detail="orders.amount 已删除")
    monkeypatch.setattr(service.store, "get_active_release", lambda workspace_id: release)
    monkeypatch.setattr(service.store, "list_revisions_by_ids", lambda ids: [selected, dependency])
    monkeypatch.setattr(service.store, "list_bindings",
                        lambda revision_id: [failed] if revision_id == dependency.revision_id else [])
    monkeypatch.setattr(service.guard, "check_authorization", lambda *_args: pytest.fail("source accessed"))

    with pytest.raises(BindingUnbound, match="revenue / failed-binding: orders.amount 已删除"):
        entry(QuerySpec(metrics=("revenue_ratio",)), "ws", source_id="source-1")
