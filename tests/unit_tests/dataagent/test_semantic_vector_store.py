# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""semantic/vector_store.py 单测：增量台账同步、多向量召回合并、降级矩阵。

faiss 纪律：本机 Windows 上 faiss 链接的 OpenBLAS 多线程预分配会 hard crash，
全部用例注入 FakeStore 使用面替身，不 import faiss
（test_glossary_sync.py 同纪律；生产入口 app_web.py 已设
OPENBLAS_NUM_THREADS=1）。embed 桩照 test_metrics_embedding.py 的
EmbedOutcome 契约（texts 必须回带——多向量归因靠它）。
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
from dataswarm.knowledge.engine.metrics import embedding
from dataswarm.knowledge.engine.semantic import repository, service, vector_docs, vector_store
from dataswarm.knowledge.engine.semantic.model import (
    ColumnMeta,
    DatabaseMeta,
    DataSourceMeta,
    MetadataSnapshot,
    TableMeta,
)
from dataswarm.knowledge.engine.semantic.semantica import InMemorySemanticaAdapter


# ==========================================================================
# 桩
# ==========================================================================
class FakeStore:
    """FAISSStore 使用面替身：add/delete/save/index.metadata + 预置检索返回。

    search_batches 逐次弹出（第 1 次=整句向量、第 2 次=短语向量），耗尽后回
    search_results——这样能构造「整句弱命中、短语强命中」的多向量场景。
    """

    def __init__(self):
        self.index = SimpleNamespace(metadata={})
        self.vectors: dict[str, np.ndarray] = {}
        self.added: list[tuple[list, object]] = []
        self.deleted: list[list] = []
        self.saved = 0
        self.search_results: list[dict] = []
        self.search_batches: list[list[dict]] = []

    def add_vectors(self, vectors, ids=None, metadata=None):
        self.added.append((list(ids), vectors))
        for vector_id, meta, vector in zip(ids, metadata, vectors):
            self.index.metadata[vector_id] = dict(meta)
            # Semantica 0.7 updates metadata but skips existing physical IDs.
            self.vectors.setdefault(vector_id, np.asarray(vector, dtype=np.float32).copy())

    def delete_vectors(self, ids):
        self.deleted.append(list(ids))
        for vector_id in ids:
            self.index.metadata.pop(vector_id, None)
            self.vectors.pop(vector_id, None)

    def get_vector(self, vector_id):
        vector = self.vectors.get(vector_id)
        return None if vector is None else vector.copy()

    def save_index(self, path):
        self.saved += 1

    def search_similar(self, query_vector, k=10):
        if self.search_batches:
            return self.search_batches.pop(0)
        return self.search_results


class FakeEmbed:
    """确定性嵌入桩（固定 4 维），记录调用文本以便断言增量复用。"""

    def __init__(self):
        self.error = ""
        self.texts: list[str] = []

    def __call__(self, texts, *, timeout_s: int = 20):
        batch = list(texts)
        self.texts.extend(batch)
        if self.error:
            return embedding.EmbedOutcome(error=self.error)
        return embedding.EmbedOutcome(
            vectors=tuple((1.0, 0.0, 0.0, 0.0) for _ in batch),
            model="fake-emb", dims=4, texts=tuple(batch))


def _snapshot(*, phone_comment: str = "客户手机号", include_amount: bool = True,
              empty: bool = False) -> MetadataSnapshot:
    if empty:
        tables = []
    else:
        columns = [
            ColumnMeta("orders", "mysql", "shop", "orders", "order_id",
                       data_type="bigint", ordinal=1, column_key="PRI", comment="订单号"),
            ColumnMeta("orders", "mysql", "shop", "orders", "phone",
                       data_type="varchar", ordinal=2, comment=phone_comment),
        ]
        if include_amount:
            columns.append(ColumnMeta("orders", "mysql", "shop", "orders", "amount",
                                      data_type="decimal", ordinal=3))
        tables = [TableMeta("orders", "mysql", "shop", "orders", comment="订单表",
                            columns=columns)]
    return MetadataSnapshot(
        "snapshot:orders:run-1", "run-1",
        DataSourceMeta("orders", "mysql", "mysql://db:3306/shop"),
        [DatabaseMeta("orders", "mysql", "shop")],
        tables,
    )


def _fake_query_vectors(vectors, texts):
    def _q(question, *, timeout_s: int = 20):
        return embedding.EmbedOutcome(
            vectors=tuple(vectors), texts=tuple(texts),
            model="fake-emb", dims=len(vectors[0]))
    return _q


def _prime_ledger(store):
    """给 FakeStore 塞一条占位台账——recall 侧「索引为空」判断用 metadata
    非空表达，召回用例不先 sync，需预置才能走到检索分支。"""
    store.index.metadata["ledger:placeholder"] = {
        "source_id": "orders", "binding_generation": 1, "snapshot_id": _snapshot().snapshot_id}


@pytest.fixture()
def vector_env(monkeypatch, tmp_path):
    """向量层桩环境：目录钉 tmp + FakeStore + FakeEmbed，不碰真实 faiss/embed。"""
    monkeypatch.setenv("DATASWARM_SEMANTIC_VECTOR_DIR", str(tmp_path / "vectors"))
    vector_store._faiss_cache.clear()
    store = FakeStore()
    fake_embed = FakeEmbed()
    monkeypatch.setattr(vector_store, "_faiss_store", lambda ws, dims=None: store)
    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    monkeypatch.setattr(embedding, "embed_texts", fake_embed)
    monkeypatch.setattr(repository, "latest_published_snapshot", lambda source_id: _snapshot())
    yield SimpleNamespace(store=store, embed=fake_embed)
    vector_store._faiss_cache.clear()


@pytest.fixture()
def semantic_db(monkeypatch, tmp_path):
    db_path = tmp_path / "semantic.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    ensure_system_schema(f"sqlite://{db_path}")
    return db_path


# ==========================================================================
# 同步：doc_hash 增量台账
# ==========================================================================
def test_sync_first_time_embeds_all_then_creates_index(monkeypatch, tmp_path):
    """首次无索引文件：必须先 embed 拿真实维度，再带 dims 建索引。"""
    monkeypatch.setenv("DATASWARM_SEMANTIC_VECTOR_DIR", str(tmp_path / "vectors"))
    vector_store._faiss_cache.clear()
    created = FakeStore()
    calls: list[int | None] = []

    def factory(ws, dims=None):
        calls.append(dims)
        return None if dims is None else created

    monkeypatch.setattr(vector_store, "_faiss_store", factory)
    fake_embed = FakeEmbed()
    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    monkeypatch.setattr(embedding, "embed_texts", fake_embed)

    result = vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    assert result["status"] == "ok"
    assert result["reembedded"] == result["vectors"] == 9  # 表2 + 有注释列3×2 + amount 无注释1
    assert calls[0] is None and calls[1] == 4  # 先无 dims 探测，embed 后带维度建索引
    assert len(created.added) == 1 and len(created.added[0][0]) == 9
    assert created.saved == 1
    vector_store._faiss_cache.clear()


def test_sync_second_time_embeds_nothing(vector_env):
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    calls_before = len(vector_env.embed.texts)
    result = vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    assert result == {"status": "ok", "vectors": 9, "reembedded": 0}
    assert len(vector_env.embed.texts) == calls_before  # 台账全命中，不发 embed


def test_sync_comment_change_reembeds_only_affected_slots(vector_env):
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    # 改 phone 注释：comment 槽 + ctx 槽（表注释×列注释拼接）两条文本变化
    result = vector_store.sync_workspace_vectors(
        "ws", "orders", _snapshot(phone_comment="收货人电话"))
    assert result["reembedded"] == 2
    assert vector_env.embed.texts[-2:] == ["收货人电话", "订单表 收货人电话"]


def test_sync_replaces_changed_vectors_without_touching_other_documents(vector_env, monkeypatch):
    """Same-ID additions skip vectors in the real SDK, so replacement must be explicit."""
    other = _snapshot()
    other.source.source_id = "other"
    for table in other.tables:
        table.source_id = "other"
        for column in table.columns:
            column.source_id = "other"
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    vector_store.sync_workspace_vectors("ws", "other", other)
    before = {doc_id: vector.copy() for doc_id, vector in vector_env.store.vectors.items()}
    metadata_before = {doc_id: dict(meta) for doc_id, meta in vector_env.store.index.metadata.items()}

    def changed_embedding(texts, *, timeout_s=20):
        return embedding.EmbedOutcome(
            vectors=tuple((0., 1., 0., 0.) for _ in texts),
            model="fake-emb", dims=4, texts=tuple(texts))

    monkeypatch.setattr(embedding, "embed_texts", changed_embedding)
    changed_snapshot = _snapshot(phone_comment="收货人电话")
    result = vector_store.sync_workspace_vectors("ws", "orders", changed_snapshot)
    changed_ids = {"col:mysql:orders:shop.orders.phone:comment", "col:mysql:orders:shop.orders.phone:ctx"}
    assert result["reembedded"] == 2
    assert set(vector_env.store.vectors) == set(before)
    for doc_id in changed_ids:
        assert np.array_equal(vector_env.store.vectors[doc_id], [0., 1., 0., 0.])
    for doc_id in set(before) - changed_ids:
        assert np.array_equal(vector_env.store.vectors[doc_id], before[doc_id])
        assert vector_env.store.index.metadata[doc_id] == metadata_before[doc_id]
    assert {doc_id for batch in vector_env.store.deleted for doc_id in batch} == changed_ids
    assert vector_store.sync_workspace_vectors("ws", "orders", changed_snapshot)["reembedded"] == 0


@pytest.mark.parametrize("partial_add", [False, True])
def test_sync_failed_replacement_restores_previous_vectors_and_metadata(vector_env, monkeypatch, partial_add):
    """An add failure after replacement deletion must not lose prior vectors."""
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot(include_amount=False))
    store = vector_env.store
    before = {doc_id: vector.copy() for doc_id, vector in store.vectors.items()}
    metadata_before = {doc_id: dict(meta) for doc_id, meta in store.index.metadata.items()}
    original_add = store.add_vectors
    attempts = 0

    def failing_add(vectors, ids=None, metadata=None):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # Real SDK assigns metadata before adding physical vectors.
            store.index.metadata.update({doc_id: dict(meta) for doc_id, meta in zip(ids, metadata)})
            if partial_add:
                original_add(vectors[:1], ids=ids[:1], metadata=metadata[:1])
            raise RuntimeError("injected add failure")
        return original_add(vectors, ids=ids, metadata=metadata)

    monkeypatch.setattr(store, "add_vectors", failing_add)
    result = vector_store.sync_workspace_vectors(
        "ws", "orders", _snapshot(phone_comment="new phone", include_amount=True))
    assert result == {"status": "failed", "reason": "vector_update_failed:RuntimeError"}
    assert store.index.metadata == metadata_before
    assert set(store.vectors) == set(before)
    assert all(np.array_equal(store.vectors[doc_id], vector) for doc_id, vector in before.items())


@pytest.mark.parametrize("missing_backup", [False, True])
def test_sync_backup_failure_leaves_index_unchanged(vector_env, monkeypatch, missing_backup):
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    store = vector_env.store
    metadata_before = {doc_id: dict(meta) for doc_id, meta in store.index.metadata.items()}

    def unavailable_vector(doc_id):
        if missing_backup:
            return
        raise RuntimeError("injected reconstruction failure")

    monkeypatch.setattr(store, "get_vector", unavailable_vector)
    result = vector_store.sync_workspace_vectors("ws", "orders", _snapshot(phone_comment="new phone"))
    reason = "vector_backup_missing" if missing_backup else "vector_backup_failed:RuntimeError"
    assert result == {"status": "failed", "reason": reason}
    assert store.deleted == []
    assert len(store.added) == 1
    assert store.index.metadata == metadata_before


def test_sync_removed_column_cleans_vectors(vector_env):
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    result = vector_store.sync_workspace_vectors(
        "ws", "orders", _snapshot(include_amount=False))
    assert result["status"] == "ok"
    assert vector_env.store.deleted == [["col:mysql:orders:shop.orders.amount:name"]]
    assert all("amount" not in key for key in vector_env.store.index.metadata)


def test_sync_sources_do_not_delete_each_others_vectors(vector_env):
    other = _snapshot()
    other.source.source_id = "other"
    for table in other.tables:
        table.source_id = "other"
        for column in table.columns:
            column.source_id = "other"
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    orders_ids = set(vector_env.store.index.metadata)
    vector_store.sync_workspace_vectors("ws", "other", other)
    other_ids = set(vector_env.store.index.metadata) - orders_ids
    assert len(orders_ids) == len(other_ids) == 9
    assert vector_env.store.deleted == []

    vector_store.sync_workspace_vectors("ws", "orders", _snapshot(include_amount=False))
    assert other_ids <= set(vector_env.store.index.metadata)
    assert vector_env.store.deleted == [["col:mysql:orders:shop.orders.amount:name"]]
    other.tables = []
    vector_store.sync_workspace_vectors("ws", "other", other)
    assert set(vector_env.store.index.metadata) == orders_ids - {
        "col:mysql:orders:shop.orders.amount:name"}


def test_sync_backfills_exact_table_identity_in_legacy_index(vector_env):
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    for meta in vector_env.store.index.metadata.values():
        meta.pop("table_id")
        meta.pop("table_fqn")
    result = vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    assert result["reembedded"] == 9
    assert {meta["table_id"] for meta in vector_env.store.index.metadata.values()} == {
        "tbl:mysql:orders:shop.orders"}
    assert {meta["table_fqn"] for meta in vector_env.store.index.metadata.values()} == {
        "shop.orders"}


def test_concurrent_sync_serializes_writers_but_recall_uses_old_index(vector_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    stores = {"ws": FakeStore(), "other-ws": FakeStore()}
    monkeypatch.setattr(vector_store, "_faiss_store", lambda ws, dims=None: stores[ws])
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    monkeypatch.setattr(stores["ws"], "search_similar", lambda query, k: [
        {"id": doc_id, "distance": .9, "metadata": dict(meta)}
        for doc_id, meta in stores["ws"].index.metadata.items()
    ][:k])
    entered, release, second_started, recall_started = Event(), Event(), Event(), Event()
    embed_lock = Lock()
    embed_calls = 0

    def blocking_embed(texts, *, timeout_s=20):
        nonlocal embed_calls
        with embed_lock:
            embed_calls += 1
            first = embed_calls == 1
        if first:
            entered.set()
            assert release.wait(5), "test did not release the first sync"
        return vector_env.embed(texts, timeout_s=timeout_s)

    monkeypatch.setattr(embedding, "embed_texts", blocking_embed)
    monkeypatch.setattr(embedding, "query_vectors",
                        _fake_query_vectors([(1, 0, 0, 0)], ("问题",)))
    other = _snapshot()
    other.source.source_id = "second"
    for table in other.tables:
        table.source_id = "second"
        for column in table.columns:
            column.source_id = "second"

    def sync_second():
        second_started.set()
        return vector_store.sync_workspace_vectors("ws", "second", other)

    def read_first():
        recall_started.set()
        return vector_store.recall("ws", "orders", "问题")

    with ThreadPoolExecutor(max_workers=4) as executor:
        first = executor.submit(
            vector_store.sync_workspace_vectors, "ws", "orders",
            _snapshot(phone_comment="updated phone", include_amount=False))
        try:
            assert entered.wait(2)
            second = executor.submit(sync_second)
            reader = executor.submit(read_first)
            assert second_started.wait(2) and recall_started.wait(2)
            independent = executor.submit(vector_store.sync_workspace_vectors, "other-ws", "orders", _snapshot())
            assert independent.result(timeout=2)["status"] == "ok"
            assert not second.done()
            recalled = reader.result(timeout=2)
            assert recalled["warnings"] == []
            assert "amount" in {column["column_name"] for column in recalled["tables"][0]["columns"]}
            assert len(stores["ws"].index.metadata) == 9  # embedding has not committed yet
        finally:
            release.set()
        assert first.result(timeout=2)["status"] == second.result(timeout=2)["status"] == "ok"
        assert reader.result(timeout=2)["warnings"] == []
    assert len(stores["ws"].index.metadata) == 17
    assert len(stores["other-ws"].index.metadata) == 9
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot(empty=True))
    assert {meta["source_id"] for meta in stores["ws"].index.metadata.values()} == {"second"}
    assert len(stores["other-ws"].index.metadata) == 9


def test_recall_waits_for_complete_vector_commit(vector_env, monkeypatch):
    """A reader must not see the interval between add and stale-vector deletion."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    store = vector_env.store
    added, release, reader_started = Event(), Event(), Event()
    original_add = store.add_vectors

    def blocking_add(*args, **kwargs):
        original_add(*args, **kwargs)
        added.set()
        assert release.wait(5), "test did not release the vector commit"

    monkeypatch.setattr(store, "add_vectors", blocking_add)
    monkeypatch.setattr(store, "search_similar", lambda query, k: [
        {"id": doc_id, "distance": .9, "metadata": dict(meta)}
        for doc_id, meta in store.index.metadata.items()
    ][:k])
    monkeypatch.setattr(embedding, "query_vectors",
                        _fake_query_vectors([(1, 0, 0, 0)], ("question",)))

    def read():
        reader_started.set()
        return vector_store.recall("ws", "orders", "question")

    with ThreadPoolExecutor(max_workers=2) as executor:
        writer = executor.submit(
            vector_store.sync_workspace_vectors, "ws", "orders",
            _snapshot(phone_comment="updated phone", include_amount=False))
        try:
            assert added.wait(2)
            reader = executor.submit(read)
            assert reader_started.wait(2)
            with pytest.raises(TimeoutError):
                reader.result(timeout=.1)
        finally:
            release.set()
        assert writer.result(timeout=2)["status"] == "ok"
        recalled = reader.result(timeout=2)
    assert recalled["warnings"] == []
    assert "amount" not in {column["column_name"] for column in recalled["tables"][0]["columns"]}
    assert len(store.index.metadata) == 8


def test_query_embedding_does_not_block_vector_sync(vector_env, monkeypatch):
    """Query embedding releases the index so a prepared update can commit."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    entered, release = Event(), Event()
    query_vectors = _fake_query_vectors([(1, 0, 0, 0)], ("question",))

    def blocking_query(question):
        entered.set()
        assert release.wait(5), "test did not release query embedding"
        return query_vectors(question)

    monkeypatch.setattr(embedding, "query_vectors", blocking_query)
    with ThreadPoolExecutor(max_workers=2) as executor:
        reader = executor.submit(vector_store.recall, "ws", "orders", "question")
        try:
            assert entered.wait(2)
            writer = executor.submit(
                vector_store.sync_workspace_vectors, "ws", "orders", _snapshot(include_amount=False))
            assert writer.result(timeout=2)["status"] == "ok"
            assert len(vector_env.store.index.metadata) == 8
        finally:
            release.set()
        assert reader.result(timeout=2)["warnings"] == []


def test_workspace_lock_is_reentrant():
    @vector_store._with_workspace_lock
    def inner(workspace_id):
        return workspace_id

    @vector_store._with_workspace_lock
    def outer(workspace_id):
        return inner(workspace_id)

    assert outer("reentrant-test") == "reentrant-test"


def test_sync_doc_version_bump_forces_full_reembed(vector_env, monkeypatch):
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    future_version = f"{vector_store.DOC_VERSION}-future"
    monkeypatch.setattr(vector_store, "DOC_VERSION", future_version)
    monkeypatch.setattr(vector_docs, "DOC_VERSION", future_version)
    result = vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    assert result["reembedded"] == 9  # 口径升级 → 全量重嵌
    assert {meta["doc_version"] for meta in vector_env.store.index.metadata.values()} == {future_version}
    assert vector_store.sync_workspace_vectors("ws", "orders", _snapshot())["reembedded"] == 0


def test_sync_migrates_v1_stale_vectors_once_for_current_source(vector_env, monkeypatch):
    """v1 could store the new hash alongside an old vector; v2 repairs that source once."""
    other = _snapshot()
    other.source.source_id = "other"
    for table in other.tables:
        table.source_id = "other"
        for column in table.columns:
            column.source_id = "other"
    changed = _snapshot(phone_comment="new phone")
    with monkeypatch.context() as legacy:
        legacy.setattr(vector_docs, "DOC_VERSION", "1")
        legacy.setattr(vector_store, "DOC_VERSION", "1")
        vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
        vector_store.sync_workspace_vectors("ws", "other", other)
        # Reproduce the old SDK add contract: update the hash, keep old vectors.
        for doc in vector_docs.build_docs("ws", "orders", changed):
            vector_env.store.index.metadata[doc.id].update(doc.metadata)
    store = vector_env.store
    other_metadata = {doc_id: dict(meta) for doc_id, meta in store.index.metadata.items()
                      if meta["source_id"] == "other"}
    other_vectors = {doc_id: store.vectors[doc_id].copy() for doc_id in other_metadata}
    orders_ids = set(store.vectors) - set(other_vectors)
    assert all(np.array_equal(store.vectors[doc_id], [1., 0., 0., 0.]) for doc_id in orders_ids)

    monkeypatch.setattr(embedding, "embed_texts", lambda texts: embedding.EmbedOutcome(
        vectors=tuple((0., 1., 0., 0.) for _ in texts), model="fake-emb", dims=4, texts=tuple(texts)))
    result = vector_store.sync_workspace_vectors("ws", "orders", changed)
    assert result["reembedded"] == len(orders_ids) == 9
    for doc_id in orders_ids:
        assert store.index.metadata[doc_id]["doc_version"] == vector_docs.DOC_VERSION == "2"
        assert np.array_equal(store.vectors[doc_id], [0., 1., 0., 0.])
    for doc_id, metadata in other_metadata.items():
        assert store.index.metadata[doc_id] == metadata
        assert store.index.metadata[doc_id]["doc_version"] == "1"
        assert np.array_equal(store.vectors[doc_id], other_vectors[doc_id])
    assert vector_store.sync_workspace_vectors("ws", "orders", changed)["reembedded"] == 0


def test_sync_skipped_when_embedding_not_configured(vector_env, monkeypatch):
    monkeypatch.setattr(embedding, "emb_available", lambda: False)
    result = vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    assert result == {"status": "skipped", "reason": "embedding_not_configured"}
    assert vector_env.store.added == []  # 未配置时不动向量层


def test_sync_embed_failure_keeps_old_index_intact(vector_env):
    """embed 失败：missing 不写、stale 不删——旧索引保持完整可用，下次自愈。"""
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    vectors_before = {doc_id: vector.copy() for doc_id, vector in vector_env.store.vectors.items()}
    vector_env.embed.error = "emb_failed:RuntimeError"
    # 改注释产生 missing（走 embed）、删列产生 stale（走删除）：失败时两者都不动
    result = vector_store.sync_workspace_vectors(
        "ws", "orders", _snapshot(include_amount=False, phone_comment="收货人电话"))
    assert result["status"] == "failed"
    assert vector_env.store.deleted == []  # 失败路径不清理
    assert len(vector_env.store.index.metadata) == 9  # 台账原样未动（amount 仍在）
    assert set(vector_env.store.vectors) == set(vectors_before)
    assert all(np.array_equal(vector_env.store.vectors[doc_id], vector)
               for doc_id, vector in vectors_before.items())


def test_sync_empty_snapshot_clears_all(vector_env):
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    result = vector_store.sync_workspace_vectors("ws", "orders", _snapshot(empty=True))
    assert result == {"status": "ok", "vectors": 0, "reembedded": 0}
    assert vector_env.store.index.metadata == {}
    assert len(vector_env.store.deleted[0]) == 9


def test_sync_adds_normalized_vectors(vector_env):
    """写入前显式 L2 归一化：inner_product 的 distance 才等于余弦。"""
    vector_store.sync_workspace_vectors("ws", "orders", _snapshot())
    _ids, vectors = vector_env.store.added[0]
    norms = np.linalg.norm(np.asarray(vectors, dtype=np.float32), axis=1)
    assert np.allclose(norms, 1.0, atol=1e-6)


# ==========================================================================
# 召回：多向量合并、floor、源过滤
# ==========================================================================
_AMOUNT_COMMENT = "col:mysql:orders:shop.orders.amount:comment"


def _hit(doc_id, distance, *, source_id="orders", table="orders",
         column="", score=-1.0):
    """构造 search_similar 返回项。score 故意给离谱值——SDK 该字段按 L2 设计，
    inner_product 下不可用，代码若误用会被此断言抓住。"""
    return {"id": doc_id, "distance": distance, "score": score,
            "metadata": {"source_id": source_id, "table_name": table,
                         "column_name": column, "binding_generation": 1,
                         "snapshot_id": _snapshot().snapshot_id}}


def test_recall_merges_multi_vector_with_attribution(vector_env, monkeypatch):
    _prime_ledger(vector_env.store)
    """整句弱命中、短语强命中 → 逐文档取 max，emb_via 归因到胜出短语。"""
    monkeypatch.setattr(
        embedding, "query_vectors",
        _fake_query_vectors([(1, 0, 0, 0), (0, 1, 0, 0)],
                            ("各地区订单金额", "金额")))
    vector_env.store.search_batches = [
        [_hit(_AMOUNT_COMMENT, 0.55, column="amount", score=0.99)],   # 整句：校准≈0.14
        [_hit(_AMOUNT_COMMENT, 0.75, column="amount", score=0.99)],   # 短语：校准=0.60
    ]
    result = vector_store.recall("ws", "orders", "各地区订单金额")
    assert result["warnings"] == []
    assert len(result["tables"]) == 1
    entry = result["tables"][0]
    assert entry["table_name"] == "orders"
    assert entry["matched_on"] == ["emb"]
    assert entry["score"] == pytest.approx(0.6, abs=1e-3)  # max(0.14, 0.60)
    assert entry["columns"][0]["column_name"] == "amount"
    assert entry["columns"][0]["emb_via"] == "金额"  # 短语向量胜出
    # 分数来自 distance 校准（0.60），不是 SDK 的 score 字段（0.99）
    assert entry["columns"][0]["score"] == pytest.approx(0.6, abs=1e-3)


def test_recall_phrase_floor_filters_weak_hits(vector_env, monkeypatch):
    _prime_ledger(vector_env.store)
    """短语 floor 更严（0.60）：distance 0.55 对整句可得分、对短语归零。"""
    monkeypatch.setattr(
        embedding, "query_vectors",
        _fake_query_vectors([(1, 0, 0, 0), (0, 1, 0, 0)], ("整句", "短语")))
    vector_env.store.search_batches = [
        [],                                                   # 整句无命中
        [_hit(_AMOUNT_COMMENT, 0.55, column="amount")],      # 短语 0.55 ≤ 0.60 → 归零
    ]
    result = vector_store.recall("ws", "orders", "整句")
    assert result["tables"] == []


def test_recall_filters_other_sources(vector_env, monkeypatch):
    _prime_ledger(vector_env.store)
    """同 workspace 多数据源：只召回本 source_id 的对象。"""
    monkeypatch.setattr(
        embedding, "query_vectors",
        _fake_query_vectors([(1, 0, 0, 0)], ("问题",)))
    vector_env.store.search_results = [
        _hit(_AMOUNT_COMMENT, 0.75, source_id="orders", column="amount"),
        _hit("col:mysql:other:db.users.id:name", 0.95, source_id="other-src",
             table="users", column="id"),
    ]
    result = vector_store.recall("ws", "orders", "问题")
    assert [t["table_name"] for t in result["tables"]] == ["orders"]


def _ranked_search(monkeypatch, store, rankings):
    """A ranked index that honors k, including repeated searches per query."""
    store.index.metadata = {item["id"]: item["metadata"]
                            for ranking in rankings for item in ranking}
    calls = []

    def search(query_vector, k):
        query_index = int(np.argmax(query_vector))
        calls.append((query_index, k))
        return rankings[query_index][:k]

    monkeypatch.setattr(store, "search_similar", search)
    return calls


def test_recall_expands_past_twenty_other_source_hits(vector_env, monkeypatch):
    other = [_hit(f"a-{i}", 0.99, source_id="A") for i in range(20)]
    target = _hit("b", 0.98, source_id="B", table="target")
    calls = _ranked_search(monkeypatch, vector_env.store, [other + [target]])
    monkeypatch.setattr(embedding, "query_vectors", _fake_query_vectors([(1, 0)], ("target",)))

    result = vector_store.recall("ws", "B", "target")

    assert calls == [(0, 20), (0, 21)]
    assert [table["table_name"] for table in result["tables"]] == ["target"]
    assert result["warnings"] == []


def test_recall_keeps_twenty_per_source_per_query_and_merges_scores(vector_env, monkeypatch):
    other = [_hit(f"a-{i}", 0.99, source_id="A") for i in range(30)]
    whole = [_hit(f"b-{i}", 0.70 - i * .001, source_id="B", table="target", column=f"c{i}")
             for i in range(25)]
    phrase = [_hit(f"b-{i}", 0.85 - rank * .001, source_id="B", table="target", column=f"c{i}")
              for rank, i in enumerate(reversed(range(25)))]
    calls = _ranked_search(monkeypatch, vector_env.store, [other + whole, other + phrase])
    monkeypatch.setattr(embedding, "query_vectors",
                        _fake_query_vectors([(1, 0), (0, 1)], ("whole", "phrase")))

    result = vector_store.recall("ws", "B", "whole")

    assert calls == [(0, 20), (0, 40), (0, 55), (1, 20), (1, 40), (1, 55)]
    assert len(result["tables"]) == 1
    columns = {column["column_name"]: column for column in result["tables"][0]["columns"]}
    assert set(columns) == {f"c{i}" for i in range(25)}
    assert columns["c0"]["emb_via"] == "whole"
    assert columns["c19"]["emb_via"] == "phrase"
    assert columns["c19"]["score"] == pytest.approx(
        embedding.calibrate(.845, floor=embedding.floors()[1]), abs=1e-4)
    assert result["warnings"] == []


def test_recall_single_source_only_searches_twenty(vector_env, monkeypatch):
    ranking = [_hit(f"b-{i}", .9 - i * .001, source_id="B", column=f"c{i}")
               for i in range(25)]
    calls = _ranked_search(monkeypatch, vector_env.store, [ranking])
    monkeypatch.setattr(embedding, "query_vectors", _fake_query_vectors([(1, 0)], ("target",)))

    result = vector_store.recall("ws", "B", "target")

    assert calls == [(0, 20)]
    assert len(result["tables"][0]["columns"]) == 20


@pytest.mark.parametrize("index_state", ["missing", "empty", "other_source_only"])
def test_recall_empty_source_skips_embedding_and_search(vector_env, monkeypatch, index_state):
    if index_state == "missing":
        monkeypatch.setattr(vector_store, "_faiss_store", lambda ws: None)
    elif index_state == "other_source_only":
        vector_env.store.index.metadata["a"] = {"source_id": "A"}

    def unexpected(*args, **kwargs):
        pytest.fail("an empty source must not embed or search")

    monkeypatch.setattr(embedding, "query_vectors", unexpected)
    monkeypatch.setattr(vector_env.store, "search_similar", unexpected)
    result = vector_store.recall("ws", "B", "target")
    assert result == {"tables": [], "query_vectors": [], "warnings": [vector_store.WARN_INDEX_EMPTY]}


def test_recall_exhausts_index_when_target_has_no_returned_hit(vector_env, monkeypatch):
    ranking = [_hit(f"a-{i}", .9, source_id="A") for i in range(30)]
    calls = _ranked_search(monkeypatch, vector_env.store, [ranking])
    # A stale sidecar must not cause unbounded expansion when FAISS cannot
    # return its target vector. Exhaust the actual index and return no matches.
    vector_env.store.index.metadata["missing-b"] = {
        "source_id": "B", "binding_generation": 1, "snapshot_id": _snapshot().snapshot_id}
    monkeypatch.setattr(embedding, "query_vectors", _fake_query_vectors([(1, 0)], ("target",)))

    result = vector_store.recall("ws", "B", "target")

    assert calls == [(0, 20), (0, 31)]
    assert result["tables"] == []


def test_recall_table_hit_without_column_raises_table_score(vector_env, monkeypatch):
    _prime_ledger(vector_env.store)
    """表级文档命中（无 column_name）只抬表分，不产生列条目。"""
    monkeypatch.setattr(
        embedding, "query_vectors",
        _fake_query_vectors([(1, 0, 0, 0)], ("问题",)))
    vector_env.store.search_results = [
        _hit("tbl:mysql:orders:shop.orders:comment", 0.72),  # 表注释槽
    ]
    result = vector_store.recall("ws", "orders", "问题")
    assert result["tables"][0]["columns"] == []
    assert result["tables"][0]["score"] == pytest.approx(0.6286, abs=1e-3)


def test_recall_keeps_same_named_tables_in_different_schemas(vector_env, monkeypatch):
    _prime_ledger(vector_env.store)
    monkeypatch.setattr(embedding, "query_vectors",
                        _fake_query_vectors([(1, 0, 0, 0)], ("问题",)))
    vector_env.store.search_results = [
        _hit("col:postgresql:orders:sales.orders.amount:name", 0.75, column="amount"),
        _hit("col:postgresql:orders:archive.orders.amount:name", 0.72, column="amount"),
        _hit("tbl:postgresql:orders:sales.orders:comment", 0.78),
    ]
    tables = vector_store.recall("ws", "orders", "问题")["tables"]
    assert [table["table_id"] for table in tables] == [
        "tbl:postgresql:orders:sales.orders", "tbl:postgresql:orders:archive.orders"]
    assert [table["table_fqn"] for table in tables] == ["sales.orders", "archive.orders"]
    assert [len(table["columns"]) for table in tables] == [1, 1]


def test_sync_and_recall_preserve_view_identity_and_dotted_identifiers(vector_env, monkeypatch):
    column = ColumnMeta("orders", "postgresql", "sales.region", "order.items", "line.amount")
    table = TableMeta("orders", "postgresql", "sales.region", "order.items",
                      table_type="VIEW", columns=[column])
    snapshot = _snapshot()
    snapshot.tables = [table]
    vector_store.sync_workspace_vectors("ws", "orders", snapshot)
    assert {meta["table_id"] for meta in vector_env.store.index.metadata.values()} == {table.node_id}
    vector_env.store.search_results = [
        {"id": doc_id, "distance": 0.75, "metadata": meta}
        for doc_id, meta in vector_env.store.index.metadata.items()
    ]
    monkeypatch.setattr(embedding, "query_vectors",
                        _fake_query_vectors([(1, 0, 0, 0)], ("问题",)))
    tables = vector_store.recall("ws", "orders", "问题")["tables"]
    assert len(tables) == 1
    assert tables[0]["table_id"] == "view:postgresql:orders:sales.region.order.items"
    assert tables[0]["columns"][0]["column_name"] == "line.amount"


def test_recall_degradation_matrix(vector_env, monkeypatch):
    # embed 未配置 → emb_unavailable，不报错
    monkeypatch.setattr(embedding, "emb_available", lambda: False)
    result = vector_store.recall("ws", "orders", "问题")
    assert result["tables"] == [] and result["warnings"] == ["emb_unavailable"]

    # 索引为空 → emb_index_empty
    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    empty_env_store = FakeStore()
    monkeypatch.setattr(vector_store, "_faiss_store", lambda ws, dims=None: empty_env_store)
    result = vector_store.recall("ws", "orders", "问题")
    assert result["warnings"] == [vector_store.WARN_INDEX_EMPTY]

    # 查询向量生成失败 → 错误码透出，词法兜底由调用方决定
    empty_env_store.index.metadata["ledger:placeholder"] = {
        "source_id": "orders", "binding_generation": 1, "snapshot_id": _snapshot().snapshot_id}
    monkeypatch.setattr(
        embedding, "query_vectors",
        lambda q, *, timeout_s=20: embedding.EmbedOutcome(error="emb_failed:RuntimeError"))
    result = vector_store.recall("ws", "orders", "问题")
    assert result["warnings"] == ["emb_failed:RuntimeError"]


def test_pinned_recall_shares_only_current_physical_schema_index(vector_env, monkeypatch):
    from dataswarm.knowledge.engine.release import context as release_context

    _prime_ledger(vector_env.store)
    monkeypatch.setattr(embedding, "query_vectors", _fake_query_vectors([(1, 0, 0, 0)], ("金额",)))
    vector_env.store.search_batches = [[_hit(_AMOUNT_COMMENT, 0.9, column="amount")]] * 2
    live = vector_store.recall("ws", "orders", "金额")
    assert live["tables"] and not live["warnings"]
    monkeypatch.setattr(release_context, "current", lambda: ("ws", "rel-1"))
    assert vector_store.recall("ws", "orders", "金额") == live

    monkeypatch.setattr(release_context, "current", lambda: ("other-ws", "rel-1"))
    result = vector_store.recall("ws", "orders", "问题")
    assert result["warnings"] == [vector_store.WARN_RELEASE_SCOPE_MISMATCH]


# ==========================================================================
# 归一化（inner_product → cosine 的前提）
# ==========================================================================
def test_normalize_math():
    rows = vector_store._normalize_rows([[3.0, 4.0], [0.0, 0.0]])
    assert np.allclose(rows[0], [0.6, 0.8], atol=1e-6)
    assert np.allclose(rows[1], [0.0, 0.0])  # 零向量原样保留（校准归零兜底）
    one = vector_store._normalize_one([3.0, 4.0])
    assert np.allclose(one, [0.6, 0.8], atol=1e-6)


# ==========================================================================
# service 挂钩与入口
# ==========================================================================
class _LoggerSpy:
    """jiuwenswarm 根 logger propagate=False，caplog 抓不到
    （test_bootstrap_skill_sync 同款教训），直接替换模块 logger 断言日志内容。"""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def warning(self, msg: str, *args) -> None:
        self.messages.append(msg % args if args else msg)

    def info(self, msg: str, *args) -> None:
        pass


def test_service_hook_swallows_exceptions(monkeypatch):
    """挂钩双保险：FAISS 层意外异常也不阻断发布，只打 warning。"""
    def _boom(*args, **kwargs):
        raise RuntimeError("faiss down")

    spy = _LoggerSpy()
    monkeypatch.setattr(service, "logger", spy)
    monkeypatch.setattr(vector_store, "sync_workspace_vectors", _boom)
    result = service._sync_vectors("ws", {"source_id": "orders"}, _snapshot())
    assert result == {"status": "failed", "reason": "vector_sync_failed", "error": "RuntimeError"}
    assert any("vector_sync_failed" in m for m in spy.messages)
    assert not any("faiss down" in m for m in spy.messages)


def test_service_hook_reports_non_ok_without_raising(monkeypatch):
    spy = _LoggerSpy()
    monkeypatch.setattr(service, "logger", spy)
    monkeypatch.setattr(
        vector_store, "sync_workspace_vectors",
        lambda *a, **k: {"status": "skipped", "reason": "embedding_not_configured"})
    service._sync_vectors("ws", {"source_id": "orders"}, _snapshot())
    assert any("embedding_not_configured" in m for m in spy.messages)


def test_vector_recall_validates_arguments(vector_env, monkeypatch):
    monkeypatch.setattr(service.workspace_context, "current_workspace", lambda: SimpleNamespace(workspace_id="ws"))
    monkeypatch.setattr(service, "_authorized_source", lambda sid, ws: {"enabled": True} if sid == "orders" else None)
    with pytest.raises(PermissionError):
        service.vector_recall("unknown", "问题")
    with pytest.raises(ValueError):
        service.vector_recall("", "问题")
    with pytest.raises(ValueError):
        service.vector_recall("orders", "")


def test_publish_run_triggers_vector_sync(vector_env, semantic_db, monkeypatch):
    """端到端：采集发布成功后向量已写入（sync 不影响 run 状态）。"""
    import sqlite3

    from dataswarm.knowledge.engine.common import workspace_context

    workspace_id = "default"
    context = workspace_context.WorkspaceContext(workspace_id, workspace_id, "", f"sqlite://{semantic_db}")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    with sqlite3.connect(semantic_db) as conn:
        conn.execute("INSERT INTO dw_datasources "
                     "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                     "VALUES ('orders','default','physical:test','mysql','{}','mysql://db:3306/shop','now','now')")
    source = {
        "source_id": "orders", "source_type": "mysql",
        "db_ref": "mysql://db:3306/shop", "enabled": True, "config_version": 1,
        "workspace_id": workspace_id, "binding_generation": 1,
    }
    monkeypatch.setattr(
        service.datasource_store, "find_local_source",
        lambda source_id, workspace_id=None: source)
    monkeypatch.setattr(service, "_authorized_source", lambda source_id, workspace_id: source)
    snapshot = _snapshot()
    monkeypatch.setattr(
        service.MySQLMetadataAdapter, "collect",
        lambda self, src, run_id, snapshot_id, options: snapshot)
    monkeypatch.setattr(service, "extract_value_dict", lambda *args, **kwargs: [])
    result = service.start_run(
        {"source_id": "orders", "schemas": ["shop"], "run_id": "run-ok",
         "include_profile": False},
        adapter=InMemorySemanticaAdapter(), synchronous=True)
    assert result["status"] == "published"
    assert vector_env.store.added, "publish 后应有向量写入"
    assert len(vector_env.store.added[0][0]) == 9
