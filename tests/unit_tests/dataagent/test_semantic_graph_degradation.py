# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""图投影开关（SEMANTICA_GRAPH_ENABLED，默认关）：关闭时语义采集降级发布。

开关是图投影总门（``graph_projection_enabled``）：

- 关（默认）→ 语义采集跳过整段图投影、快照照常发布参与召回（元数据库是
  真相源，召回读 ``dw_semantic_snapshots`` 不读图；打开开关后下一次采集
  自动整 namespace 重建图投影）；``from_environment`` 对所有图消费方
  （术语/指标/知识投影、L2 图扩展）统一 gate，各按既有降级纪律消化。
- 开 → ``from_environment`` 照常构造，图侧失败让 run 失败——配置了就该
  工作，失败要暴露而非静默降级。
"""
from __future__ import annotations

import csv
import json
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.access.connectors import duckdb_connector
from dataswarm.knowledge.engine.datasource.registry import get_source_type
from dataswarm.knowledge.engine.metrics import embedding, semantic_link
from dataswarm.knowledge.engine.semantic import repository, semantica, service
from dataswarm.knowledge.engine.semantic.semantica import InMemorySemanticaAdapter, graph_projection_enabled
from dataswarm.knowledge.engine.common import workspace_context


ROWS = [
    {"id": 1, "region": "east"},
    {"id": 2, "region": "west"},
]


@pytest.fixture()
def degrade(monkeypatch, tmp_path, semantic_db):
    """对齐 test_semantic_multisource_pipeline 的隔离手法。

    SEMANTICA_* 与开关默认清空（宿主机可能配过，防泄漏进降级判据）；
    ``service.from_environment`` patch 为 fail——降级路根本不该构造生产
    adapter，真走到说明判据失效。「开」用例在测试体内再覆盖 env 与 patch。
    """
    context = workspace_context.WorkspaceContext(
        "graph-degrade-workspace", "GraphDegrade", "", f"sqlite://{semantic_db}")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    token = workspace_context.set_current(context.workspace_id)
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    monkeypatch.setattr(duckdb_connector, "_warehouse_base_dir", lambda: warehouse)
    sources = {}

    def find_local_source(source_id, workspace_id=None):
        assert workspace_id == context.workspace_id
        return sources.get(source_id)

    monkeypatch.setattr(service.datasource_store, "find_local_source", find_local_source)
    monkeypatch.setattr(service.datasource_store, "find_source", lambda *args, **kwargs: None)
    monkeypatch.setattr(service.datasource_store, "list_sources", lambda *args, **kwargs: list(sources.values()))
    monkeypatch.setattr(service, "from_environment", lambda:
                        pytest.fail("graph_projection_enabled() must gate from_environment in service"))
    # 语义过时治理：fixture 直启采集不经源注册表，放行 generation current 检查
    monkeypatch.setattr(service.repository, "snapshot_is_current", lambda snapshot: True)
    # Default tests must never reach an embedding client, even when a developer
    # machine has provider credentials in its platform configuration.
    monkeypatch.setattr(embedding, "emb_available", lambda: False)
    monkeypatch.setattr(embedding, "embed_texts", lambda *args, **kwargs:
                        pytest.fail("unexpected real embedding channel"))
    for name in ("SEMANTICA_URI", "SEMANTICA_USERNAME", "SEMANTICA_PASSWORD",
                 "SEMANTICA_GRAPH_ENABLED"):
        monkeypatch.delenv(name, raising=False)

    def register_csv():
        path = tmp_path / "orders.csv"
        with path.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(ROWS[0]))
            writer.writeheader()
            writer.writerows(ROWS)
        config = {"path": str(path), "table_name": "orders"}
        source = {"source_id": "csv-source", "workspace_id": context.workspace_id,
                  "source_type": "csv", "enabled": True,
                  "config": config, "config_version": 1,
                  "db_ref": get_source_type("csv").build_ref(config)}
        sources[source["source_id"]] = source
        # 语义过时治理：save_snapshot(published) 的 enforce_generation 查源注册表
        import json as _json
        import sqlite3 as _sqlite3
        with _sqlite3.connect(semantic_db) as conn:
            conn.execute(
                "INSERT INTO dw_datasources (source_id,workspace_id,physical_key,source_type,config,"
                "db_ref,engine,enabled,config_version,created_at,updated_at)"
                " VALUES ('csv-source',?,'csv-source','csv',?,'" + (source["db_ref"] and source["db_ref"]) + "',"
                "'sqlalchemy',1,1,'now','now')",
                (context.workspace_id, _json.dumps(config)))
        return source

    yield SimpleNamespace(register_csv=register_csv, workspace_id=context.workspace_id)
    duckdb_connector.close_warehouses()
    workspace_context.reset(token)


def _run(source, run_id="run-one"):
    """不带 adapter 采集——走生产判据（图投影开关决定是否降级）。"""
    return service.start_run(
        {"source_id": source["source_id"], "run_id": run_id, "include_profile": True},
        adapter=None, synchronous=True)


def test_switch_off_degrades_and_publishes_snapshot(degrade):
    pytest.importorskip("duckdb")
    source = degrade.register_csv()
    assert not graph_projection_enabled()

    run = _run(source)

    assert run["status"] == "published", run
    assert run["diagnostics"]["graph"] == {"status": "unavailable", "reason": "graph_projection_disabled"}
    assert not run["semantica_version"]
    # 召回可达：最新 published 快照在场（真相源不依赖图）
    snapshot = repository.latest_published_snapshot(source["source_id"])
    assert snapshot is not None and snapshot.run_id == run["run_id"]
    _refs, snapshots = semantic_link.current_snapshots()
    assert source["source_id"] in snapshots


def test_switch_on_graph_failure_fails_run(degrade, monkeypatch):
    """开关开：图侧失败照旧让 run 失败（开关只认「关」，不吞开启后的故障）。"""
    pytest.importorskip("duckdb")
    source = degrade.register_csv()
    monkeypatch.setenv("SEMANTICA_GRAPH_ENABLED", "true")
    assert graph_projection_enabled()

    class BrokenAdapter(InMemorySemanticaAdapter):
        def stage(self, namespace, version, projection):
            raise RuntimeError("neo4j unreachable")

    monkeypatch.setattr(service, "from_environment", BrokenAdapter)

    run = _run(source)

    assert run["status"] == "failed", run
    failure = json.loads(run["error_json"])
    assert failure["phase"] == "stage" and failure["reason"] == "semantic_collection_failed"
    assert repository.latest_published_snapshot(source["source_id"]) is None


def test_injected_adapter_keeps_graph_publish(degrade):
    """注入 adapter（既有单测形态）：行为不变，graph 标记恒写入（ok 也写）。"""
    pytest.importorskip("duckdb")
    source = degrade.register_csv()
    graph = InMemorySemanticaAdapter()

    run = service.start_run(
        {"source_id": source["source_id"], "run_id": "run-graph", "include_profile": True},
        adapter=graph, synchronous=True)

    assert run["status"] == "published", run
    assert run["diagnostics"]["graph"] == {"status": "ok"}
    assert run["semantica_version"]
    namespace = f"physical/{degrade.workspace_id}/{source['source_id']}/generation-1"
    projection = graph.published_graphs[namespace]
    assert projection.nodes
    assert projection.workspace_id == degrade.workspace_id and projection.release_id == ""
    assert all(node.properties["workspace_id"] == degrade.workspace_id for node in projection.nodes)
    assert all(node.properties["release_id"] == "" for node in projection.nodes)


def test_from_environment_gated_by_switch(monkeypatch):
    """开关 gate 对所有图消费方生效：连接配置齐全但开关关 → 拒绝构造。

    开关关的拒绝发生在 semantica 导入链之前——CI 缺系统依赖（如 _bz2，
    networkx→bz2 链断）也稳定可测；开关开后的构造断言依赖 ``semantica.kg``
    导入链可用（Neo4jStore 懒连接，无需真实服务），链不可用的环境跳过。
    """
    monkeypatch.setenv("SEMANTICA_URI", "bolt://localhost:7687")
    monkeypatch.setenv("SEMANTICA_USERNAME", "neo4j")
    monkeypatch.setenv("SEMANTICA_PASSWORD", "password")
    monkeypatch.delenv("SEMANTICA_GRAPH_ENABLED", raising=False)

    with pytest.raises(ValueError, match="disabled"):
        semantica.from_environment()

    monkeypatch.setenv("SEMANTICA_GRAPH_ENABLED", "true")
    pytest.importorskip("semantica.kg")
    assert semantica.from_environment() is not None


def test_graph_projection_enabled_predicate(monkeypatch):
    """与前端 parseConfigBoolean 同约定：true/1/yes/on/enabled（忽略大小写与空白）。"""
    for raw in ("", "   ", "false", "False", "0", "no", "off", "disabled"):
        monkeypatch.setenv("SEMANTICA_GRAPH_ENABLED", raw)
        assert not graph_projection_enabled(), raw
    monkeypatch.delenv("SEMANTICA_GRAPH_ENABLED", raising=False)
    assert not graph_projection_enabled()
    for raw in ("1", "true", "True", "TRUE", "yes", "on", "enabled", " true "):
        monkeypatch.setenv("SEMANTICA_GRAPH_ENABLED", raw)
        assert graph_projection_enabled(), raw
