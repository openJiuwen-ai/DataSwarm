# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""glossary/sync.py 单元测试：图投影先删后写/tombstone、向量拆条全删全插、对账幂等。

图：InMemorySemanticaAdapter 注入（对齐 test_semantic_physical_layer.py），
delete_calls 记录"写前清旧"的调用序——Neo4j 层是纯 CREATE，不清旧会累积冗余。
向量：monkeypatch _faiss_store/_embed_texts/_embedding_configured——本机
Windows 上 faiss 链接的 OpenBLAS 多线程预分配会 hard crash，单测不碰真实
faiss（生产入口 app_web.py 已设 OPENBLAS_NUM_THREADS=1）。
"""

from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.glossary import sync
from dataswarm.knowledge.engine.semantic.semantica import InMemorySemanticaAdapter
from dataswarm.knowledge.service.v1.domains import glossary as glossary_v1  # noqa: F401 —— 登记 /v1 的术语接口


class FakeStore:
    """FAISSStore 使用面替身：add_vectors/delete_vectors/save_index/index.metadata。"""

    def __init__(self):
        self.index = SimpleNamespace(metadata={})
        self.saved = 0

    def add_vectors(self, vectors, ids=None, metadata=None):
        for vector_id, meta in zip(ids, metadata):
            self.index.metadata[vector_id] = dict(meta)

    def delete_vectors(self, ids):
        for vector_id in ids:
            self.index.metadata.pop(vector_id, None)

    def save_index(self, path):
        self.saved += 1

    def scan_vectors(self, offset, limit):
        return [
            {"id": key, "metadata": meta, "vector": [0.1] * 8}
            for key, meta in list(self.index.metadata.items())[offset : offset + limit]
        ]


@pytest.fixture()
def term_db(monkeypatch, tmp_path):
    db_path = tmp_path / "glossary.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    ensure_system_schema(f"sqlite://{db_path}")
    glossary_db._ensured_refs.clear()
    sync._reset_for_tests()
    sync._set_graph_adapter_for_tests(InMemorySemanticaAdapter())
    return db_path


@pytest.fixture()
def vector_env(monkeypatch, tmp_path, term_db):
    """向量层 stub：假 embedding（固定 8 维）+ FakeStore，不 import faiss。"""
    fake = FakeStore()
    monkeypatch.setattr(sync, "_embedding_configured", lambda: True)
    monkeypatch.setattr(sync, "_embed_texts", lambda texts: [[0.1] * 8 for _ in texts])
    monkeypatch.setattr(sync, "_faiss_store", lambda ws, dims=None: fake)
    monkeypatch.setattr(sync, "_VECTOR_DIR", tmp_path / "vectors")
    return fake


def _latest_node(adapter: InMemorySemanticaAdapter):
    _, _, projection = list(adapter.stages.values())[-1]
    return projection.nodes[0]


def _make_term(name="商品交易总额", synonyms=("GMV", "平台成交总额")):
    return glossary_db.create_term(
        {
            "name": name,
            "definition": "特定周期内平台所有生成订单的总金额",
            "synonyms": list(synonyms),
        }
    )


# ==========================================================================
# 图投影
# ==========================================================================


def test_publish_term_graph_replaces_by_stable_id(term_db):
    adapter = sync._graph_adapter
    term = _make_term()
    first = sync.publish_term(term)
    second = sync.publish_term(term)
    assert first["graph"]["status"] == "ok"
    assert second["graph"]["status"] == "ok"  # 重复 publish 不报错
    node_id = f"term:default:{term['term_id']}"
    node = _latest_node(adapter)
    assert node.id == node_id
    assert node.type == "Term"
    assert node.properties["synonyms"] == ["GMV", "平台成交总额"]
    assert adapter.published["glossary/default"]  # namespace 带 workspace 维度
    # 每次写前都按稳定 id 清旧节点（Neo4j 是 CREATE 语义，不清则累积冗余）
    expected_delete = ("glossary/default", [node_id])
    assert adapter.delete_calls == [expected_delete, expected_delete]


def test_publish_term_deleted_writes_tombstone(term_db):
    adapter = sync._graph_adapter
    term = _make_term()
    sync.publish_term(term, deleted=True)
    node = _latest_node(adapter)
    assert node.properties == {
        "name": "商品交易总额",
        "status": "deprecated",
        "fingerprint": term["fingerprint"],
    }


def test_switch_source_reconciles_tombstone_and_restores_vectors(vector_env, term_db, monkeypatch):
    import sqlite3

    from dataswarm.knowledge.engine.glossary import recall
    from dataswarm.knowledge.engine.knowledge import store

    monkeypatch.setattr(store, "_workspace", lambda: "default")
    monkeypatch.setattr(sync, "_reproject_metric_graph", lambda _: {"status": "skipped"})
    monkeypatch.setattr(
        recall.embedding,
        "query_vectors",
        lambda _: SimpleNamespace(ok=True, vectors=[[0.1] * 8], dims=8, texts=["source term"]),
    )
    source_ref = "sqlite:///review-source-A.db"
    from dataswarm.knowledge.engine.knowledge.lifecycle import source_key

    term_id = "term_knowledge_review_asset"
    with sqlite3.connect(term_db) as conn:
        conn.execute(
            "INSERT INTO dw_business_knowledge(asset_id,workspace_id,asset_type,title,content,"
            "created_at,updated_at,source_ref) VALUES (?,?,?,?,?,?,?,?)",
            (
                "review_asset",
                "default",
                "term",
                "source term",
                "definition",
                "2026-11-09",
                "2026-11-09",
                source_key(source_ref),
            ),
        )
    term = glossary_db.create_term({"term_id": term_id, "name": "source term", "definition": "definition"})
    sync.publish_term(term)
    sync.reconcile_tick()
    assert sync.vector_count(term_id) == 1
    assert "default" in sync._reconciled_workspaces

    store.sync_activation("sqlite:///review-source-B.db")
    assert "default" not in sync._reconciled_workspaces
    assert glossary_db.list_terms() == []
    assert glossary_db.list_terms(status="active") == []
    assert glossary_db.list_terms(status="inactive")[0]["status"] == "inactive"
    assert glossary_db.list_terms(include_inactive=True)[0]["status"] == "inactive"
    from dataswarm.knowledge.engine.common import workspace_context
    from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

    # 路由按路径里的工作空间编号进入工作空间；这个用例的元库由 JIUWENSWARM_ORCH_DB 指定，
    # 所以让进入工作空间成为空操作，业务层仍然按环境变量解析
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    status, payload = call("GET", "/v1/workspaces/default/glossary/terms?status=inactive")
    assert status == 200 and data_of(payload)["items"][0]["status"] == "inactive"
    assert not recall.resolve("source term")["matches"]
    sync.reconcile_tick()
    assert sync.vector_count(term_id) == 0
    assert _latest_node(sync._graph_adapter).properties["status"] == "inactive"

    store.sync_activation(source_ref)
    sync.reconcile_tick()
    assert glossary_db.get_term(term_id)["status"] == "active"
    assert sync.vector_count(term_id) == 1
    assert _latest_node(sync._graph_adapter).properties["status"] == "active"
    # Manual retirement must not be undone by activation or tombstone rebuilds.
    glossary_db.delete_term(term_id)
    store.sync_activation("sqlite:///review-source-B.db")
    store.sync_activation(source_ref)
    sync.reconcile_tick()
    assert glossary_db.get_term(term_id)["status"] == "deprecated"
    assert sync.vector_count(term_id) == 0


def test_activation_during_reconcile_does_not_acknowledge_stale_pass(term_db, monkeypatch):
    def reconcile_then_switch():
        sync.invalidate_activation("default")
        return {"graph": {"status": "ok"}, "vector": {"status": "ok"}}

    monkeypatch.setattr(sync, "reconcile", reconcile_then_switch)
    sync.reconcile_tick()
    assert "default" not in sync._reconciled_workspaces


def test_partial_vector_failure_remains_pending_for_retry(term_db, monkeypatch):
    monkeypatch.setattr(
        sync,
        "reconcile",
        lambda: {
            "graph": {"status": "ok"},
            "vector": {"status": "ok"},
            "vector_errors": [{"term_id": "t", "status": "failed"}],
        },
    )
    sync.reconcile_tick()
    assert "default" not in sync._reconciled_workspaces
    assert "default" in sync._reconcile_failed_at


def test_graph_failure_reported_not_raised(term_db):
    class _Broken:
        def delete_graph_nodes(self, *a):
            raise RuntimeError("neo4j down")

        def stage(self, *a):
            raise RuntimeError("neo4j down")

        def validate(self, *a):
            return None

        def publish(self, *a):
            return None

    sync._set_graph_adapter_for_tests(_Broken())
    term = _make_term()
    result = sync.publish_term(term)  # 不抛异常，状态透出
    assert result["graph"]["status"] == "failed"
    assert "neo4j down" in result["graph"]["reason"]


# ==========================================================================
# 向量投影
# ==========================================================================


def test_sync_vector_term_splits_n_plus_one(vector_env):
    term = _make_term()
    result = sync.publish_term(term)
    assert result["vector"] == {"status": "ok", "vectors": 3}  # 1 规范名 + 2 别名
    meta = vector_env.index.metadata
    assert set(meta) == {
        f"{term['term_id']}:canonical",
        f"{term['term_id']}:syn:0",
        f"{term['term_id']}:syn:1",
    }
    assert meta[f"{term['term_id']}:canonical"]["kind"] == "canonical"
    assert meta[f"{term['term_id']}:syn:0"]["text"] == "GMV"
    assert all(m["fingerprint"] == term["fingerprint"] for m in meta.values())
    assert sync.vector_count(term["term_id"]) == 3


def test_sync_vector_term_full_replace_on_update(vector_env):
    term = _make_term(synonyms=("GMV", "平台成交总额"))
    sync.publish_term(term)
    # 别名 2 → 1：旧 syn:1 必须被清掉（全删全插，不留陈旧向量）
    updated = glossary_db.update_term(term["term_id"], {"synonyms": ["GMV"]})
    result = sync.publish_term(updated)
    assert result["vector"] == {"status": "ok", "vectors": 2}
    assert f"{term['term_id']}:syn:1" not in vector_env.index.metadata
    assert sync.vector_count(term["term_id"]) == 2


def test_sync_vector_term_deleted_removes_all(vector_env):
    term = _make_term()
    sync.publish_term(term)
    deleted = glossary_db.delete_term(term["term_id"])
    result = sync.publish_term(deleted, deleted=True)
    assert result["vector"] == {"status": "ok", "vectors": 0}
    assert vector_env.index.metadata == {}
    assert sync.vector_count(term["term_id"]) == 0


def test_sync_vector_skipped_when_embedding_not_configured(vector_env, monkeypatch):
    monkeypatch.setattr(sync, "_embedding_configured", lambda: False)  # 覆盖 vector_env 的 True
    term = _make_term()
    result = sync.publish_term(term)
    assert result["vector"] == {
        "status": "skipped",
        "reason": "embedding_not_configured",
    }
    assert vector_env.index.metadata == {}  # 未配置时不动向量层


def test_sync_vector_failure_reported_not_raised(term_db, monkeypatch):
    monkeypatch.setattr(sync, "_embedding_configured", lambda: True)

    def _boom(texts):
        raise RuntimeError("embed api down")

    monkeypatch.setattr(sync, "_embed_texts", _boom)
    term = _make_term()
    result = sync.publish_term(term)
    assert result["vector"]["status"] == "failed"
    assert "embed api down" in result["vector"]["reason"]


# ==========================================================================
# 对账
# ==========================================================================


def test_reconcile_repairs_drift_and_is_idempotent(vector_env):
    term = _make_term()
    first = sync.reconcile()
    assert first["graph"]["status"] == "ok"
    assert first["vector"] == {"status": "ok", "rebuilt": 1, "removed": 0}

    # 模拟漂移：改 fingerprint + 塞一个孤儿条目（表里没有 term_ghost）
    vector_env.index.metadata[f"{term['term_id']}:canonical"]["fingerprint"] = "stale"
    vector_env.index.metadata["term_ghost:syn:0"] = {
        "term_id": "term_ghost",
        "fingerprint": "x",
    }
    repaired = sync.reconcile()
    assert repaired["vector"]["removed"] == 1  # 孤儿删除
    assert repaired["vector"]["rebuilt"] == 1  # 指纹漂移重建
    assert vector_env.index.metadata[f"{term['term_id']}:canonical"]["fingerprint"] == term["fingerprint"]
    assert "term_ghost:syn:0" not in vector_env.index.metadata

    # 再跑一次：无漂移无孤儿（幂等）
    again = sync.reconcile()
    assert again["vector"] == {"status": "ok", "rebuilt": 0, "removed": 0}


def test_reconcile_deprecates_tombstones_in_graph(term_db):
    adapter = sync._graph_adapter
    term = _make_term()
    glossary_db.delete_term(term["term_id"])
    result = sync.reconcile()
    assert result["graph"]["status"] == "ok"
    node = _latest_node(adapter)
    assert node.properties["status"] == "deprecated"


def test_reconcile_replaces_whole_namespace(term_db):
    """全量对账走 namespace 级清理（图与表强一致，非按需 merge）。"""
    adapter = sync._graph_adapter
    _make_term()
    _make_term(name="日活跃用户", synonyms=("DAU",))
    result = sync.reconcile()
    assert result["graph"]["status"] == "ok"
    assert result["graph"]["nodes"] == 2
    assert adapter.delete_calls == [("glossary/default", None)]


def test_reconcile_empty_terms_clears_namespace(term_db):
    """表已无术语时对账仍清空图投影（清残留，而非跳过图同步）。"""
    adapter = sync._graph_adapter
    result = sync.reconcile()
    assert result["graph"]["status"] == "ok"
    assert result["graph"]["nodes"] == 0
    assert adapter.delete_calls == [("glossary/default", None)]


def test_reconcile_tick_once_per_workspace(term_db, monkeypatch):
    calls = []

    def _fake_reconcile():
        calls.append(1)
        return {"graph": {"status": "ok"}, "vector": {"status": "skipped"}}

    monkeypatch.setattr(sync, "reconcile", _fake_reconcile)
    sync.reconcile_tick()
    sync.reconcile_tick()
    sync.reconcile_tick()
    assert len(calls) == 1  # 成功一次后不再执行

    # 失败场景：60s 退避窗口内不重试（不卡死也不过频）。重置成功标记，
    # 模拟"对账从未成功"的新进程。
    sync._reconciled_workspaces.clear()
    calls.clear()

    def _failing():
        calls.append(1)
        return {"graph": {"status": "failed"}, "vector": {"status": "ok"}}

    monkeypatch.setattr(sync, "reconcile", _failing)
    sync.reconcile_tick()  # 第一次失败
    sync.reconcile_tick()  # 退避窗口内 → 不重试
    assert len(calls) == 1


def test_reindex_clears_vectors_then_rebuilds(vector_env, monkeypatch):
    term = _make_term()
    sync.reconcile()
    assert len(vector_env.index.metadata) == 3
    # patch 清空动作为「清 FakeStore 条目」（真实现操作 _faiss_cache + 索引文件，
    # FakeStore 不落盘，此处只验证 reindex = 清空 → reconcile 重建 的语义）
    cleared = []

    def _clear(ws):
        cleared.append(ws)
        vector_env.index.metadata.clear()

    monkeypatch.setattr(sync, "_clear_vector_workspace", _clear)
    result = sync.reindex()
    assert cleared == ["default"]
    assert result["vector"] == {"status": "ok", "rebuilt": 1, "removed": 0}
    assert sync.vector_count(term["term_id"]) == 3


def test_reconcile_triggers_metric_reproject(term_db, monkeypatch):
    """全量对账会 DETACH DELETE 整个 glossary namespace——Term 节点被删重建时，
    指向它们的 Metric→Term 跨层边连带消失，而元数据库里的绑定还在。

    对账后必须补跑指标重投影恢复这些边（方案 W-4 变更同步第一条），否则
    现象是「界面上术语绑着、分析却不认」。
    """
    from dataswarm.knowledge.engine.metrics import graph_projection

    calls: list[str] = []
    monkeypatch.setattr(
        graph_projection,
        "reproject_workspace",
        lambda ws, **kw: calls.append(ws) or {"cross_created": 3, "cross_missed": 0, "warnings": []},
    )
    _make_term()
    result = sync.reconcile()
    assert result["graph"]["status"] == "ok"
    assert calls == ["default"]
    assert result["metric_reproject"]["status"] == "published"
    assert result["metric_reproject"]["cross_created"] == 3


def test_reconcile_survives_reproject_failure(term_db, monkeypatch):
    """重投影失败只记原因不阻断对账（元数据库是真相源，图是可重建衍生品）。"""
    from dataswarm.knowledge.engine.metrics import graph_projection

    def _boom(ws, **kw):
        raise RuntimeError("neo4j unreachable")

    monkeypatch.setattr(graph_projection, "reproject_workspace", _boom)
    _make_term()
    result = sync.reconcile()
    assert result["graph"]["status"] == "ok"  # 对账本身成功
    assert result["metric_reproject"]["status"] == "failed"
    assert "neo4j unreachable" in result["metric_reproject"]["reason"]


def test_reconcile_skips_reproject_without_published_metrics(term_db, monkeypatch):
    """没有已发布指标 → skipped（不是错误，不该记 failed）。"""
    from dataswarm.knowledge.engine.metrics import graph_projection

    def _unavailable(ws, **kw):
        raise graph_projection.ProjectionUnavailableError("workspace default 没有已发布指标")

    monkeypatch.setattr(graph_projection, "reproject_workspace", _unavailable)
    _make_term()
    result = sync.reconcile()
    assert result["metric_reproject"]["status"] == "skipped"
