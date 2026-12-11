# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""FAISS 索引操作必须持锁（第二轮重构台账 A-1）。

faiss 在 C++ 层释放 GIL：采集后台线程的 add/delete/save 与请求线程的
search 并发交错是未定义行为（轻则脏读、重则段错误带崩 Web 进程）。
用「操作时记录锁状态」的伪 store 断言三件事：

- add / delete / save / search 执行期间 store 级锁被持有；
- embed（慢网络调用）在锁外执行，不阻塞召回；
- semantic 与 glossary 两条链路同款纪律。
"""
from types import SimpleNamespace

from dataswarm.knowledge.engine.glossary import sync as glossary_sync
from dataswarm.knowledge.engine.semantic import vector_store


class _RecordingStore:
    """伪 FAISSStore：每个索引操作记录「store 锁当时是否被持有」。"""

    def __init__(self, lock_of):
        self._lock_of = lock_of
        self.index = SimpleNamespace(metadata={})
        self.ops: list[tuple[str, bool]] = []

    def _record(self, name):
        lock = self._lock_of()
        self.ops.append((name, bool(lock and lock.locked())))

    def add_vectors(self, vectors, ids=None, metadata=None):
        self._record("add")

    def delete_vectors(self, ids):
        self._record("delete")

    def save_index(self, path):
        self._record("save")

    def search_similar(self, vector, k=20):
        self._record("search")
        return []


class _FakeEmbedding:
    """embedding 通道替身：记录 embed 调用时锁是否被持有。"""

    def __init__(self, lock_of):
        self._lock_of = lock_of
        self.embed_saw_lock = None

    WARN_UNAVAILABLE = "emb_unavailable"

    def emb_available(self):
        return True

    def embed_texts(self, texts):
        lock = self._lock_of()
        self.embed_saw_lock = bool(lock and lock.locked())
        return SimpleNamespace(ok=True, dims=2, vectors=[[1.0, 0.0]] * len(texts), error="")

    def query_vectors(self, question):
        return SimpleNamespace(ok=True, vectors=[[1.0, 0.0]], texts=[question], error="")

    def floors(self):
        return (0.5, 0.5)

    def calibrate(self, raw, floor=0.0):
        return raw


def test_semantic_sync_holds_store_lock_and_embeds_outside(monkeypatch):
    fake = _RecordingStore(lambda: vector_store._store_lock("ws"))
    embedding = _FakeEmbedding(lambda: vector_store._store_lock("ws"))
    monkeypatch.setattr(vector_store, "embedding", embedding)
    monkeypatch.setattr(vector_store, "_faiss_store", lambda ws, dims=None: fake)
    doc = SimpleNamespace(id="d1", doc_hash="h1", metadata={"table_name": "t"}, text="x")
    monkeypatch.setattr(vector_store, "build_docs", lambda ws, src, snap: [doc])

    result = vector_store.sync_workspace_vectors(
        "ws", "src", SimpleNamespace(tables=[], scope={"binding_generation": 1}, snapshot_id="snap-1"))

    assert result["status"] == "ok", result
    locked_by_op = {name: locked for name, locked in fake.ops}
    assert locked_by_op.get("add") is True, fake.ops
    assert locked_by_op.get("save") is True, fake.ops
    # embed 是慢网络调用，持锁会把召回串行化——必须锁外
    assert embedding.embed_saw_lock is False


def test_semantic_recall_holds_store_lock(monkeypatch):
    from dataswarm.knowledge.engine.semantic import repository

    fake = _RecordingStore(lambda: vector_store._store_lock("ws"))
    monkeypatch.setattr(vector_store, "embedding", _FakeEmbedding(lambda: vector_store._store_lock("ws")))
    monkeypatch.setattr(vector_store, "_faiss_store", lambda ws, dims=None: fake)
    monkeypatch.setattr(repository, "latest_published_snapshot",
                        lambda _sid: SimpleNamespace(snapshot_id="snap-1",
                                                     scope={"binding_generation": 1}))
    # 台账非空才会走到 search（空索引走 WARN_INDEX_EMPTY 短路）
    fake.index.metadata = {"d1": {"source_id": "src", "table_name": "t", "column_name": "c",
                                  "binding_generation": 1, "snapshot_id": "snap-1"}}

    result = vector_store.recall("ws", "src", "问题")

    assert result["warnings"] == []
    locked_by_op = {name: locked for name, locked in fake.ops}
    assert locked_by_op.get("search") is True, fake.ops


def test_glossary_sync_holds_store_lock(monkeypatch):
    fake = _RecordingStore(lambda: glossary_sync._store_lock("ws"))
    monkeypatch.setattr(glossary_sync, "_embedding_configured", lambda: True)
    monkeypatch.setattr(glossary_sync, "_embed_texts", lambda texts: [[1.0, 0.0]] * len(texts))
    monkeypatch.setattr(glossary_sync, "_faiss_store", lambda ws, dims=None: fake)
    monkeypatch.setattr(glossary_sync, "_workspace_id", lambda: "ws")
    term = {"term_id": "t1", "name": "术语", "definition": "d",
            "synonyms_list": ["别名"], "fingerprint": "f"}

    result = glossary_sync._sync_vector_term(term, deleted=False)

    assert result["status"] == "ok", result
    locked_by_op = {name: locked for name, locked in fake.ops}
    assert locked_by_op.get("add") is True, fake.ops
    assert locked_by_op.get("save") is True, fake.ops


def test_glossary_delete_path_holds_store_lock(monkeypatch):
    fake = _RecordingStore(lambda: glossary_sync._store_lock("ws"))
    monkeypatch.setattr(glossary_sync, "_embedding_configured", lambda: True)
    monkeypatch.setattr(glossary_sync, "_embed_texts", lambda texts: [[1.0, 0.0]] * len(texts))
    monkeypatch.setattr(glossary_sync, "_faiss_store", lambda ws, dims=None: fake)
    monkeypatch.setattr(glossary_sync, "_workspace_id", lambda: "ws")
    fake.index.metadata = {"t1:canonical": {"term_id": "t1", "fingerprint": "f"}}
    term = {"term_id": "t1", "name": "术语", "definition": "d",
            "synonyms_list": ["别名"], "fingerprint": "f2"}

    result = glossary_sync._sync_vector_term(term, deleted=True)

    assert result["status"] == "ok", result
    locked_by_op = {name: locked for name, locked in fake.ops}
    assert locked_by_op.get("delete") is True, fake.ops
