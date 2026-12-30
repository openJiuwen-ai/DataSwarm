# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``/v1`` 的 Release 版本图（`releases/{release_id}/graph`）：口径纪律与断端可视化。

版本图的铁律都在这里验证：

- 业务内容严格来自 Release 分节，不回退活表——发布之后 Working Copy 里新增的
  术语不出现在旧版本的图里；
- 术语按 active 口径展示（发布内容里 deprecated 的行不画）；
- 实体映射引用的表在当前快照缺失时返回 ``missing`` 幽灵条目（断端），且
  映射状态按当前快照判 stale；
- 失效版本的图仍可读（诊断），返回 status=unbound 与失效原因。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.release.store import _ensured_refs
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, unbind_release

ROOT = f"/v1/workspaces/{WORKSPACE}"
PUBLISH = f"{ROOT}/releases:publish"


@pytest.fixture()
def graph_env(monkeypatch, tmp_path: Path):
    """临时元库 + 临时对象存储（沿用 releases/glossary 用例的环境契约）。"""
    from dataswarm.knowledge.engine.common import workspace_context

    db_path = prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token=None: None)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    _ensured_refs.clear()
    yield db_path
    _ensured_refs.clear()


def _seed_term(db_path: Path, term_id: str, name: str, *, status: str = "active") -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,"
            "fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (term_id, name, f"{name}的定义", "[]", status, "", "manual", "", "", "{}", "t0", "t0"),
        )


def _seed_entity(db_path: Path, term_id: str, table_id: str) -> None:
    """在 dw_ontology_workbench 里放一条实体结构记录（映射指向 table_id）。"""
    body = {
        "properties": [],
        "mapping": {"source_id": "db_a", "table_id": table_id, "snapshot_id": "",
                     "binding_generation": 1, "identity_column_id": "", "grain": "", "evidence": ""},
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_workbench (workspace_id,record_kind,record_id,name_key,body_json,"
            "revision,created_at,updated_at) VALUES (?,?,?,?,?,1,'t0','t0')",
            (WORKSPACE, "entity", f"term:{term_id}", f"key-{term_id}", json.dumps(body, ensure_ascii=False)),
        )


def _publish(key: str) -> dict:
    status, payload = call("POST", PUBLISH, body={}, headers={"Idempotency-Key": key})
    assert status == 201, payload
    return data_of(payload)


def _graph(release_id: str) -> dict:
    status, payload = call("GET", f"{ROOT}/releases/{release_id}/graph")
    assert status == 200, payload
    return data_of(payload)


def test_release_graph_unknown_release_404(graph_env) -> None:
    status, payload = call("GET", f"{ROOT}/releases/rel_none/graph")
    assert status == 404
    assert payload["error"]["code"] == "RELEASE_NOT_FOUND"


def test_release_graph_reads_business_content_from_release(graph_env) -> None:
    """发布之后 Working Copy 新增的术语不出现在旧版本的图里；新版本里有。"""
    _seed_term(graph_env, "t1", "GMV")
    first = _publish("key-1")
    view = _graph(first["release_id"])
    labels = {item["label"] for item in view["items"]}
    assert "GMV" in labels
    assert view["status"] == "ready"

    # Working Copy 新增 t2：旧版本图不得出现（禁止活表兜底）
    _seed_term(graph_env, "t2", "评分分布")
    old_view = _graph(first["release_id"])
    assert "评分分布" not in {item["label"] for item in old_view["items"]}

    second = _publish("key-2")
    new_view = _graph(second["release_id"])
    assert "评分分布" in {item["label"] for item in new_view["items"]}
    # 旧版本不因新发布而变化（内容不可变）
    assert "评分分布" not in {item["label"] for item in _graph(first["release_id"])["items"]}


def test_release_graph_filters_deprecated_terms(graph_env) -> None:
    """版本图的术语按 active 口径展示：发布内容里 deprecated 的行不画。"""
    _seed_term(graph_env, "t_live", "活跃术语")
    _seed_term(graph_env, "t_dep", "废弃术语", status="deprecated")
    _seed_entity(graph_env, "t_dep", "removed_table")
    published = _publish("key-1")
    view = _graph(published["release_id"])
    labels = {item["label"] for item in view["items"]}
    assert "活跃术语" in labels
    assert "废弃术语" not in labels
    assert all(item["id"] != "term:t_dep" for item in view["items"])


def _seed_rule(db_path: Path, scope: dict) -> str:
    from dataswarm.knowledge.engine.knowledge import store

    rule = store.create_candidate({
        "asset_type": "rule", "title": "金额口径", "content": "使用含税金额", "scope": scope,
    })
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE dw_business_knowledge SET status='published' WHERE asset_id=?", (rule["asset_id"],))
    return rule["asset_id"]


def test_release_graph_counts_catalog_relations_once(graph_env) -> None:
    """知识范围中同一术语的两种引用只生成一条关系，后续编辑不改变已发布的关系。"""
    from dataswarm.knowledge.engine.semantic import workbench

    _seed_term(graph_env, "t1", "金额")
    rule_id = _seed_rule(graph_env, {"term_ids": ["t1", "term:t1"]})
    catalog = workbench.read()
    assert len(catalog["edges"]) == 1
    release_id = _publish("scope")["release_id"]
    with sqlite3.connect(graph_env) as conn:
        conn.execute("UPDATE dw_business_knowledge SET scope_json='{}' WHERE asset_id=?", (rule_id,))
    assert [edge["id"] for edge in _graph(release_id)["edges"]] == [catalog["edges"][0]["id"]]


def test_release_graph_ghost_table_and_stale_mapping(graph_env) -> None:
    """实体映射引用的表缺失时返回幽灵条目（断端），映射状态按当前快照判 stale。"""
    _seed_term(graph_env, "t_cust", "客户")
    _seed_entity(graph_env, "t_cust", "tab_missing_1")
    published = _publish("key-1")

    view = _graph(published["release_id"])
    entities = [item for item in view["items"] if item["kind"] == "entity"]
    assert entities and entities[0]["label"] == "客户"
    assert entities[0]["details"]["entity"]["mapping_status"] == "stale"

    ghosts = [table for table in view["tables"] if table.get("missing")]
    assert ghosts and ghosts[0]["id"] == "tab_missing_1"
    assert not [t for t in view["tables"] if not t.get("missing")]
    assert any("缺失" in warning for warning in view["warnings"])


def test_release_graph_referenced_live_table_visible(graph_env, tmp_path, monkeypatch) -> None:
    """表级引用命中的正路径：映射指向当前快照真实表时按非幽灵条目返回，不做表级幽灵。

    （覆盖表引用按编号命中 `tables_by_id` 的分支：add 进被引用集合的必须是表编号，
    曾经的实现在这里加入的是表 dict，导致可见表过滤永远漏掉它。）
    """
    from types import SimpleNamespace

    from dataswarm.knowledge.engine.metrics import embedding
    from dataswarm.knowledge.engine.semantic import repository, side_effects
    from dataswarm.knowledge.engine.semantic import service as collect_service
    from dataswarm.knowledge.engine.semantic.fingerprint import apply_fingerprints
    from dataswarm.knowledge.engine.semantic.model import (
        ColumnMeta,
        DatabaseMeta,
        DataSourceMeta,
        MetadataSnapshot,
        TableMeta,
    )
    from tests.unit_tests.dataagent.fixtures.knowledge_fixture import seed_source_dbs

    # 发布的物理校验要真连 db_a：补源库文件与 config.path（fixture 的直接 INSERT 只有 db_ref）
    seed_source_dbs(tmp_path)
    with sqlite3.connect(graph_env) as conn:
        conn.execute(
            "UPDATE dw_datasources SET config=? WHERE source_id='db_a'",
            (json.dumps({"path": str(tmp_path / "db_a.sqlite")}),),
        )

    orders = TableMeta(
        "db_a", "sqlite", "shop", "orders",
        columns=[ColumnMeta("db_a", "sqlite", "shop", "orders", name, data_type=kind)
                 for name, kind in [("order_id", "TEXT"), ("amount", "DECIMAL")]],
    )

    def collect(_source, run_id, snapshot_id, _options):
        return apply_fingerprints(MetadataSnapshot(
            snapshot_id, run_id, DataSourceMeta("db_a", "sqlite", "sqlite://secret.db"),
            databases=[DatabaseMeta("db_a", "sqlite", "shop")], tables=[orders],
            scope={"engine": "schema_only"},
        ))

    collector = SimpleNamespace(engine="schema_only", collect=collect, close=lambda: None)
    monkeypatch.setattr(collect_service, "metadata_adapter_for", lambda _row: collector)
    monkeypatch.setattr(collect_service, "graph_projection_enabled", lambda: False)
    monkeypatch.setattr(side_effects, "schedule", lambda _workspace_id: False)
    monkeypatch.setattr(embedding, "emb_available", lambda: False)

    status, payload = call("POST", f"{ROOT}/semantic/runs", {"source_id": "db_a", "synchronous": True},
                           {"Idempotency-Key": "graph-collect"})
    assert status == 200, payload
    snapshot = repository.latest_published_snapshot("db_a")
    assert snapshot is not None and snapshot.tables

    _seed_term(graph_env, "t_ord", "订单")
    _seed_entity(graph_env, "t_ord", orders.node_id)
    published = _publish("key-live")

    view = _graph(published["release_id"])
    assert not [t for t in view["tables"] if t.get("missing")]
    assert [t["id"] for t in view["tables"]] == [orders.node_id]
    entities = [item for item in view["items"] if item["kind"] == "entity"]
    assert entities and entities[0]["label"] == "订单"


def test_release_graph_invalid_release_still_readable(graph_env) -> None:
    """失效版本的图仍可读（诊断口径）：status=unbound、原因可见、业务内容保留。"""
    _seed_term(graph_env, "t1", "GMV")
    published = _publish("key-1")
    unbind_release(published["release_id"], "数据源 src_x 改址，物理引用缺失")

    view = _graph(published["release_id"])
    assert view["status"] == "unbound"
    assert "物理引用缺失" in view["binding_reason_detail"]
    assert "GMV" in {item["label"] for item in view["items"]}


def test_release_graph_carries_views_and_digest(graph_env) -> None:
    """版本图返回对比布局所需的当前领域视图与发布元数据（digest/status）。"""
    _seed_term(graph_env, "t1", "GMV")
    published = _publish("key-1")
    view = _graph(published["release_id"])
    assert view["release_id"] == published["release_id"]
    assert view["content_digest"] == published["content_digest"]
    assert set(view) >= {"items", "edges", "tables", "views", "sources", "warnings",
                          "workspace_id", "relation_types", "status", "binding_reason_detail"}


def test_release_graph_derives_table_bound_term_as_entity(graph_env, tmp_path, monkeypatch) -> None:
    """整表绑定的术语在版本图里按工作台同款派生为实体（结构读当前快照，mapping current）。

    活图里这类术语显示为实体（``_table_entity`` 派生结构）；版本图不派生时会错显成
    术语，与「1:1 复现工作台」的口径不符。
    """
    from types import SimpleNamespace

    from dataswarm.knowledge.engine.glossary import db as glossary_db
    from dataswarm.knowledge.engine.metrics import embedding
    from dataswarm.knowledge.engine.semantic import repository, side_effects, workbench
    from dataswarm.knowledge.engine.semantic import service as collect_service
    from dataswarm.knowledge.engine.semantic.fingerprint import apply_fingerprints
    from dataswarm.knowledge.engine.semantic.model import (
        ColumnMeta,
        DatabaseMeta,
        DataSourceMeta,
        MetadataSnapshot,
        TableMeta,
    )
    from tests.unit_tests.dataagent.fixtures.knowledge_fixture import seed_source_dbs

    seed_source_dbs(tmp_path)
    with sqlite3.connect(graph_env) as conn:
        conn.execute(
            "UPDATE dw_datasources SET config=? WHERE source_id='db_a'",
            (json.dumps({"path": str(tmp_path / "db_a.sqlite")}),),
        )

    orders = TableMeta(
        "db_a", "sqlite", "shop", "orders",
        columns=[ColumnMeta("db_a", "sqlite", "shop", "orders", name, data_type=kind)
                 for name, kind in [("order_id", "TEXT"), ("amount", "DECIMAL")]],
    )

    def collect(_source, run_id, snapshot_id, _options):
        return apply_fingerprints(MetadataSnapshot(
            snapshot_id, run_id, DataSourceMeta("db_a", "sqlite", "sqlite://secret.db"),
            databases=[DatabaseMeta("db_a", "sqlite", "shop")], tables=[orders],
            scope={"engine": "schema_only"},
        ))

    collector = SimpleNamespace(engine="schema_only", collect=collect, close=lambda: None)
    monkeypatch.setattr(collect_service, "metadata_adapter_for", lambda _row: collector)
    monkeypatch.setattr(collect_service, "graph_projection_enabled", lambda: False)
    monkeypatch.setattr(side_effects, "schedule", lambda _workspace_id: False)
    monkeypatch.setattr(embedding, "emb_available", lambda: False)

    status, payload = call("POST", f"{ROOT}/semantic/runs", {"source_id": "db_a", "synchronous": True},
                           {"Idempotency-Key": "graph-collect-derive"})
    assert status == 200, payload
    assert repository.latest_published_snapshot("db_a") is not None

    _seed_term(graph_env, "t_rev", "评价记录")
    # 整表绑定（不绑具体列）：工作台里它作为实体的派生来源
    glossary_db.update_term_scope(
        "t_rev", {"table_ids": [orders.node_id], "source_ids": ["db_a"]}, union=False)

    _seed_rule(graph_env, {"table_ids": [orders.node_id], "source_ids": ["db_a"]})
    catalog_edges = workbench.read()["edges"]
    assert len(catalog_edges) == 1 and catalog_edges[0]["target"] == "term:t_rev"
    published = _publish("key-derive")
    view = _graph(published["release_id"])
    entity = next((i for i in view["items"] if i["id"] == "term:t_rev"), None)
    assert entity is not None, [i["id"] for i in view["items"]]
    assert entity["kind"] == "entity" and entity["kind_label"] == "实体"
    shape = entity["details"]["entity"]
    assert shape["derived"] is True
    assert shape["mapping_status"] == "current"
    assert shape["mapping"]["table_id"] == orders.node_id
    assert [p["column_id"] for p in shape["properties"]] == [c.node_id for c in orders.columns]
    assert [edge["id"] for edge in view["edges"]] == [catalog_edges[0]["id"]]


def test_view_layout_is_read_from_the_selected_release_not_the_working_copy(graph_env):
    _seed_term(graph_env, 't1', '订单')
    with sqlite3.connect(graph_env) as conn:
        conn.execute('INSERT INTO dw_ontology_workbench (workspace_id,record_kind,record_id,name_key,body_json,'
                     'revision,created_at,updated_at) VALUES (?,?,?,?,?,1,?,?)',
                     (WORKSPACE, 'view', 'v1', 'orders', json.dumps({'name': '订单', 'members': ['term:t1']}), 't0', 't0'))
    rid = _publish('view')['release_id']
    with sqlite3.connect(graph_env) as conn:
        conn.execute("UPDATE dw_ontology_workbench SET body_json='{}' WHERE record_kind='view'")
    assert _graph(rid)['views'][0]['members'] == ['term:t1']
