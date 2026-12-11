"""Observation refreshes preserve evidence; structural or revoked versions do not."""

from copy import deepcopy

import pytest

from dataswarm.knowledge.engine.analysis import evidence
from dataswarm.knowledge.engine.semantic import repository
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, JoinPathMeta, MetadataSnapshot, TableMeta


@pytest.fixture()
def versions(monkeypatch):
    source = DataSourceMeta("src", "sqlite", "sqlite://business.db")
    column = ColumnMeta("src", "sqlite", "db", "orders", "amount", data_type="REAL")
    table = TableMeta("src", "sqlite", "db", "orders", columns=[column])
    join = JoinPathMeta(
        "src", "sqlite", "a", "b", "t1", "t2", confidence=0.7, evidence={"level": "inferred", "overlap_ratio": 0.8}
    )
    old = MetadataSnapshot("old", "run-old", source, tables=[table], joins=[join])
    new = deepcopy(old)
    new.snapshot_id = "new"
    new.run_id = "run-new"
    monkeypatch.setattr(repository, "latest_published_snapshot", lambda _: new)
    monkeypatch.setattr(repository, "published_snapshot", lambda _: old)
    # 多源：version_issues 判定源存活需 find_local_source 返回已注册 enabled 源
    from dataswarm.knowledge.engine.datasource import store as source_store
    monkeypatch.setattr(source_store, "find_local_source", lambda sid, workspace_id=None: {
        "source_id": sid, "source_type": "sqlite", "enabled": True, "binding_generation": 1,
        "db_ref": "sqlite://business.db", "config": {}})
    return old, new


def issues():
    return evidence.version_issues(
        {"evidence_id": "ev", "semantic_versions": {"snapshots": [{"source_id": "src", "snapshot_id": "old"}]}},
        "workspace",
    )


def test_observation_refresh_preserves_original_evidence_version(versions):
    old, new = versions
    new.tables[0].row_count = 100
    new.tables[0].update_time = "later"
    new.tables[0].columns[0].numeric_profile = {"mean": 12}
    new.tables[0].columns[0].distinct_count = 6
    old.tables[0].columns[0].top_k = [{"value": "a", "count": 1}]
    new.tables[0].columns[0].top_k = [{"value": "b", "count": 1}]
    new.joins[0].confidence = 0.9
    new.joins[0].evidence["overlap_ratio"] = 0.6
    assert not issues()
    assert old.snapshot_id == "old"


@pytest.mark.parametrize(
    "change", ["type", "comment", "column_status", "sensitive", "source", "join", "rule", "namespace"]
)
def test_semantic_changes_still_invalidate(versions, change):
    _, new = versions
    if change == "type":
        new.tables[0].columns[0].data_type = "TEXT"
    elif change == "comment":
        new.tables[0].comment = "net after refunds"
    elif change == "column_status":
        new.tables[0].columns[0].status = "deleted"
    elif change == "sensitive":
        new.tables[0].columns[0].is_sensitive = True
    elif change == "source":
        new.source.conn_ref = "sqlite://another.db"
    elif change == "join":
        new.joins[0].status = "rejected"
    elif change == "namespace":
        new.scope["datasets"] = {new.tables[0].node_id: {"dataset": "another_table", "sql_schema": "db"}}
    else:
        new.rule_version = "new-rule"
    assert issues()


def test_revoked_recorded_snapshot_is_not_compatible(versions, monkeypatch):
    monkeypatch.setattr(repository, "published_snapshot", lambda _: None)
    assert issues()


def test_changed_observed_threshold_is_not_assumed_compatible(versions):
    old, new = versions
    old.tables[0].columns[0].numeric_profile = {"mean": 10}
    new.tables[0].columns[0].numeric_profile = {"mean": 12}
    assert issues()


def test_removed_publication_is_not_compatible(versions, monkeypatch):
    monkeypatch.setattr(repository, "latest_published_snapshot", lambda _: None)
    assert issues()
