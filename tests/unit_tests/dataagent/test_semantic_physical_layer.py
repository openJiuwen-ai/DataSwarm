# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""P0 physical semantic data-plane tests."""
from __future__ import annotations

import sys
from types import ModuleType

import pytest

from dataswarm.knowledge.engine.metrics import store as metric_store
from dataswarm.knowledge.engine.metrics.model import BINDING_FAILED, REVISION_PUBLISHED, Binding, ExpressionSpec, MetricRevision
from dataswarm.knowledge.engine.semantic import impact, repository, service
from dataswarm.knowledge.engine.semantic.fingerprint import ChangeEvent, apply_fingerprints, diff_snapshots
from dataswarm.knowledge.engine.semantic.graph import build_projection
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DatabaseMeta, DataSourceMeta, MetadataSnapshot, TableMeta
from dataswarm.knowledge.engine.semantic.semantica import GraphBuilderSemanticaAdapter, InMemorySemanticaAdapter, SemanticaAdapter
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema


def _snapshot(run_id: str, snapshot_id: str, column_type: str = "decimal",
              include_amount: bool = True) -> MetadataSnapshot:
    columns = [
        ColumnMeta("orders", "mysql", "app", "orders", "id", "bigint", "bigint", 1, False, "PRI", True),
        ColumnMeta("orders", "mysql", "app", "orders", "phone", "varchar", "varchar(20)", 2, True,
                   is_sensitive=True, sensitivity_class="phone", top_k=[{"value": "13800000000", "count": 1}]),
    ]
    if include_amount:
        columns.append(ColumnMeta("orders", "mysql", "app", "orders", "amount", column_type, column_type, 3))
    table = TableMeta("orders", "mysql", "app", "orders", row_count=100, columns=columns)
    snapshot = MetadataSnapshot(
        snapshot_id,
        run_id,
        DataSourceMeta("orders", "mysql", "mysql://db:3306/app"),
        [DatabaseMeta("orders", "mysql", "app")],
        [table],
        scope={"schemas": ["app"]},
    )
    return apply_fingerprints(snapshot)


def test_diff_detects_type_change_and_removed_column():
    previous = _snapshot("run-1", "snapshot-1")
    changed = _snapshot("run-2", "snapshot-2", column_type="varchar")
    events = diff_snapshots(previous, changed)
    assert any(event.object_id.endswith(".amount") and event.change_type == "type_changed" for event in events)

    removed = _snapshot("run-3", "snapshot-3", include_amount=False)
    events = diff_snapshots(previous, removed)
    event = next(item for item in events if item.object_id.endswith(".amount"))
    assert event.change_type == "removed"
    assert event.severity == "highest"


def test_sensitive_profile_values_are_not_projected():
    projection = build_projection(_snapshot("run-1", "snapshot-1"))
    phone = next(node for node in projection.nodes if node.id.endswith(".phone"))
    assert phone.properties["isSensitive"] is True
    assert "topK" not in phone.properties
    assert "13800000000" not in str(phone.properties)


def test_semantica_adapter_uses_supported_neo4j_arguments(monkeypatch):
    seen = {}

    class FakeGraphStore:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    graph_store = ModuleType("semantica.graph_store")
    graph_store.GraphStore = FakeGraphStore
    kg = ModuleType("semantica.kg")
    kg.GraphBuilder = object
    monkeypatch.setitem(sys.modules, "semantica.graph_store", graph_store)
    monkeypatch.setitem(sys.modules, "semantica.kg", kg)

    GraphBuilderSemanticaAdapter("bolt://neo4j:7687", "neo4j", "secret", "semantic")

    assert seen == {
        "backend": "neo4j",
        "uri": "bolt://neo4j:7687",
        "user": "neo4j",
        "password": "secret",
        "database": "semantic",
    }


def test_semantica_adapter_publishes_through_graph_store(monkeypatch):
    calls = {}

    class FakeGraphStore:
        def __init__(self, **kwargs):
            calls["store"] = kwargs

    class FakeGraphBuilder:
        def __init__(self, **kwargs):
            calls["builder"] = kwargs

        def build(self, payload):
            calls["payload"] = payload

    graph_store = ModuleType("semantica.graph_store")
    graph_store.GraphStore = FakeGraphStore
    kg = ModuleType("semantica.kg")
    kg.GraphBuilder = FakeGraphBuilder
    monkeypatch.setitem(sys.modules, "semantica.graph_store", graph_store)
    monkeypatch.setitem(sys.modules, "semantica.kg", kg)

    adapter = GraphBuilderSemanticaAdapter("bolt://neo4j:7687", "neo4j", "secret")
    projection = build_projection(_snapshot("run-1", "snapshot-1"))
    stage_id = adapter.stage("mysql_demo", "snapshot-1", projection)
    result = adapter.publish(stage_id)

    assert calls["builder"]["graph_store"] is adapter._store
    assert calls["builder"]["merge_entities"] is True
    assert calls["payload"]["entities"][0]["properties"]["namespace"] == "mysql_demo"
    assert calls["payload"]["relationships"][0]["metadata"] == {}
    assert result.node_count == len(projection.nodes)
    assert result.edge_count == len(projection.edges)


def test_semantica_adapter_creates_cross_edges_by_id_property(monkeypatch):
    """跨 namespace 边直写：按 id 属性 MATCH 两端；目标缺失计 missed 不抛。"""
    queries: list[tuple[str, dict]] = []

    class FakeGraphStore:
        def __init__(self, **kwargs):
            pass

        def execute_query(self, query, parameters):
            queries.append((query, dict(parameters)))
            # 目标存在（返回 1 行）与否由参数决定：miss_target 模拟端点缺失
            if parameters.get("tgt") == "tbl:mysql:gone:db.missing":
                return {"records": []}
            return {"records": [{"ok": 1}]}

    graph_store = ModuleType("semantica.graph_store")
    graph_store.GraphStore = FakeGraphStore
    kg = ModuleType("semantica.kg")
    kg.GraphBuilder = object
    monkeypatch.setitem(sys.modules, "semantica.graph_store", graph_store)
    monkeypatch.setitem(sys.modules, "semantica.kg", kg)

    adapter = GraphBuilderSemanticaAdapter("bolt://neo4j:7687", "neo4j", "secret")
    from dataswarm.knowledge.engine.semantic.graph import GraphEdge

    edges = [
        GraphEdge("metric:ws:m1", "tbl:mysql:src:app.orders", "usesTable"),
        GraphEdge("metric:ws:m1", "col:mysql:src:app.orders.amount", "timeField"),
        GraphEdge("metric:ws:m1", "tbl:mysql:gone:db.missing", "usesTable"),
    ]
    outcome = adapter.create_cross_edges("metrics/ws", edges)

    assert outcome == {"created": 2, "missed": 1}
    assert len(queries) == 3
    # 关系类型拼进 Cypher（无法参数化），端点走参数；源端锚定 namespace
    assert "CREATE (a)-[:usesTable]->(b)" in queries[0][0]
    assert queries[0][1] == {"ns": "metrics/ws", "src": "metric:ws:m1",
                             "tgt": "tbl:mysql:src:app.orders"}

    # 非法关系类型（注入面）必须拒绝
    import pytest as _pytest

    with _pytest.raises(ValueError):
        adapter.create_cross_edges("metrics/ws",
                                   [GraphEdge("a", "b", "usesTable)-[:x]->(b)")])


@pytest.fixture()
def semantic_db(monkeypatch, tmp_path):
    db_path = tmp_path / "semantic.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    ensure_system_schema(f"sqlite://{db_path}")
    return db_path


def test_explicit_binding_fails_on_column_removal(semantic_db):
    """列删除后：命中显式绑定的 revision，绑定降级为 failed 并落告警。"""
    workspace_id = "default"
    definition = metric_store.create_def(
        workspace_id=workspace_id, metric_key="commerce.paid_amount", name="支付金额")
    revision = MetricRevision(
        revision_id=metric_store.new_id("rev"),
        metric_id=definition.metric_id,
        workspace_id=workspace_id,
        revision_no=1,
        expression=ExpressionSpec(unparsed_reason="impact 测试桩"),
        status=REVISION_PUBLISHED,
    )
    metric_store.create_revision(revision)
    metric_store.set_current_revision(definition.metric_id, revision.revision_id)
    binding = metric_store.create_binding(Binding(
        binding_id=metric_store.new_id("bind"),
        revision_id=revision.revision_id,
        workspace_id=workspace_id,
        source_table="orders",
        column_map={"amount": "amount"},
    ))
    event = ChangeEvent("col:mysql:orders:app.orders.amount", "col", "removed", "highest", "old", "")
    alerts = impact.propagate("orders", [event])
    updated = next(b for b in metric_store.list_bindings(revision.revision_id)
                   if b.binding_id == binding.binding_id)
    assert updated.verify_status == BINDING_FAILED
    assert "已删除" in updated.verify_detail
    assert alerts and alerts[0]["metric_id"] == definition.metric_id


class _FailingAdapter(SemanticaAdapter):
    def stage(self, namespace, version, projection):
        return f"{namespace}/{version}"

    def validate(self, stage_id):
        return None

    def publish(self, stage_id):
        raise RuntimeError("publish failed")


def test_publish_failure_keeps_last_published_snapshot(monkeypatch, semantic_db):
    # This test covers publishing rollback, not a real business database.
    import sqlite3

    from dataswarm.knowledge.engine.common import workspace_context

    context = workspace_context.WorkspaceContext("default", "default", "", f"sqlite://{semantic_db}")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    with sqlite3.connect(semantic_db) as conn:
        conn.execute("INSERT INTO dw_datasources "
                     "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                     "VALUES ('orders','default','physical:orders','mysql','{}','mysql://db:3306/app','now','now')")
    monkeypatch.setattr(service, "extract_value_dict", lambda *_args, **_kwargs: [])
    source = {
        "source_id": "orders",
        "source_type": "mysql",
        "db_ref": "mysql://db:3306/app",
        "enabled": True,
        "config_version": 1,
        "workspace_id": "default",
        "binding_generation": 1,
    }
    monkeypatch.setattr(
        service.datasource_store,
        "find_local_source",
        lambda source_id, workspace_id=None: source,
    )
    snapshots = iter([_snapshot("ignored", "ignored"), _snapshot("ignored", "ignored", column_type="varchar")])

    def collect(_self, _source, run_id, snapshot_id, _options):
        snapshot = next(snapshots)
        snapshot.run_id = run_id
        snapshot.snapshot_id = snapshot_id
        return snapshot

    monkeypatch.setattr(service.MySQLMetadataAdapter, "collect", collect)
    first = service.start_run(
        {"source_id": "orders", "schemas": ["app"], "run_id": "run-ok", "include_profile": False},
        adapter=InMemorySemanticaAdapter(),
        synchronous=True,
    )
    assert first["status"] == "published"
    published = repository.latest_published_snapshot("orders")
    assert published and published.run_id == "run-ok"

    failed = service.start_run(
        {"source_id": "orders", "schemas": ["app"], "run_id": "run-failed", "include_profile": False},
        adapter=_FailingAdapter(),
        synchronous=True,
    )
    assert failed["status"] == "failed"
    assert repository.latest_published_snapshot("orders").run_id == "run-ok"

    found = service.search_graph("orders", query="amount", kind="col", schema="app")
    assert len(found) == 1
    assert found[0]["id"].endswith(".amount")


def test_readdress_publish_failure_does_not_restore_old_graph(monkeypatch, semantic_db):
    import sqlite3

    from dataswarm.knowledge.engine.semantic import source_changes
    from dataswarm.knowledge.engine.common import workspace_context

    context = workspace_context.WorkspaceContext("default", "default", "", f"sqlite://{semantic_db}")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: "default")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "is_yaml_workspace", lambda workspace_id: False)
    with sqlite3.connect(semantic_db) as conn:
        conn.execute("INSERT INTO dw_datasources "
                     "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                     "VALUES ('orders','default','physical:orders','mysql','{}','mysql://db:3306/app','now','now')")
    monkeypatch.setattr(service, "extract_value_dict", lambda *_args, **_kwargs: [])
    source = {
        "source_id": "orders", "source_type": "mysql", "db_ref": "mysql://db:3306/app",
        "enabled": True, "config_version": 1, "workspace_id": "default", "binding_generation": 1,
    }
    monkeypatch.setattr(service.datasource_store, "find_local_source", lambda source_id, workspace_id=None: source)

    def collect(_self, _source, run_id, snapshot_id, _options):
        snapshot = _snapshot(run_id, snapshot_id)
        snapshot.run_id = run_id
        snapshot.snapshot_id = snapshot_id
        return snapshot

    monkeypatch.setattr(service.MySQLMetadataAdapter, "collect", collect)
    first = service.start_run({"source_id": "orders", "run_id": "before-move", "include_profile": False},
                              adapter=InMemorySemanticaAdapter(), synchronous=True)
    assert first["status"] == "published"

    moved = source_changes.readdress_source("orders", "default", {}, "mysql://other:3306/app", "", "move-graph")
    source.update(db_ref="mysql://other:3306/app", binding_generation=moved["binding_generation"])
    assert repository.latest_published_snapshot("orders") is None
    failed = service.start_run({"source_id": "orders", "run_id": "after-move", "include_profile": False},
                               adapter=_FailingAdapter(), synchronous=True)
    assert failed["status"] == "failed"
    assert repository.latest_published_snapshot("orders") is None
    assert service.search_graph("orders", query="amount") == []


def test_semantic_ddl_pairs_have_matching_columns():
    from pathlib import Path
    import re

    ddl_dir = Path(__file__).resolve().parents[3] / "deploy" / "schema" / "ddl"

    def columns(path: Path) -> set[str]:
        body = re.search(r"CREATE TABLE[^\(]*\((.*?)\)\s*ENGINE=|CREATE TABLE[^\(]*\((.*?)\);",
                         path.read_text("utf-8"), re.S)
        assert body
        text = body.group(1) or body.group(2)
        return set(re.findall(r'^[ \t]*[`"]([A-Za-z_][A-Za-z0-9_]*)[`"]', text, re.M))

    # sqlite 基线 vs mysql（元库目标态）列集一致（doris 方言已于 2026-10-24 退役）
    for sqlite_path in ddl_dir.glob("dw_semantic_*.ddl.sqlite.sql"):
        mysql_path = ddl_dir / sqlite_path.name.replace(".sqlite.sql", ".mysql.sql")
        assert mysql_path.exists(), f"缺 mysql 方言 DDL: {mysql_path.name}"
        assert columns(sqlite_path) == columns(mysql_path), f"mysql 列集与 sqlite 不一致: {mysql_path.name}"

    terms_sqlite = ddl_dir / "dw_ontology_terms.ddl.sqlite.sql"
    assert terms_sqlite.exists()
    for dialect in ("mysql",):
        other_path = ddl_dir / f"dw_ontology_terms.ddl.{dialect}.sql"
        assert other_path.exists(), f"缺 {dialect} 方言 DDL: {other_path.name}"
        assert columns(terms_sqlite) == columns(other_path), f"{dialect} 列集与 sqlite 不一致: {other_path.name}"


def test_daily_scheduler_is_opt_in(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from dataswarm.knowledge.engine.semantic import scheduler

    monkeypatch.delenv("DATAAGENT_SEMANTIC_P0_ENABLED", raising=False)
    monkeypatch.setattr(scheduler.datasource_store, "list_sources", lambda: (_ for _ in ()).throw(AssertionError()))
    assert scheduler.tick(datetime(2026, 10, 8, 2, 0, tzinfo=ZoneInfo("Asia/Shanghai"))) == 0
