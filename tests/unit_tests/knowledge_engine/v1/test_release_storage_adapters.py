# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""G7 存储适配：内容寻址对象存储端口与 Release 作用域术语向量索引。

锁定的契约：
- 对象存储以 ``put/get/exists`` 端口对接个人版文件与企业共享适配，故障映射 503
  ``OBJECT_STORAGE_UNAVAILABLE``，发布失败不留元数据半成品；
- 术语向量索引按 ``(workspace_id, release_id)`` 物理隔离，只加载当前版本索引，
  缺失/维度漂移/构建失败降级为词法通道，绝不回退 Working Copy 索引或跨版本命中。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.glossary import recall, release_vectors, sync
from dataswarm.knowledge.engine.metrics import embedding
from dataswarm.knowledge.engine.release import objects, reader
from dataswarm.knowledge.engine.release.store import _ensured_refs
from dataswarm.knowledge.engine.storage import object_store
from dataswarm.knowledge.service.v1 import mapping
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, import_release_package

ROOT = f"/v1/workspaces/{WORKSPACE}"
PUBLISH = f"{ROOT}/releases:publish"
IMPORT = f"{ROOT}/releases:import"
RESOLVE = f"{ROOT}/glossary:resolve"


@pytest.fixture()
def release_env(monkeypatch, tmp_path: Path):
    """临时元库 + 临时对象存储 + 临时向量目录 + 工作空间桩。"""
    db_path = prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    monkeypatch.setattr(sync, "_VECTOR_DIR", tmp_path / "vectors")
    _ensured_refs.clear()
    reader.forget_workspace(WORKSPACE)
    with release_vectors._release_lock:
        release_vectors._release_cache.clear()
    yield db_path
    _ensured_refs.clear()
    reader.forget_workspace(WORKSPACE)
    with release_vectors._release_lock:
        release_vectors._release_cache.clear()


def _seed_term(db_path: Path, term_id: str, name: str, definition: str = "") -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,"
            "fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (term_id, name, definition or f"{name}的定义", "[]", "active", "", "manual", "", "", "{}", "t0", "t0"),
        )


def _rows(db_path: Path, sql: str) -> list[tuple]:
    with sqlite3.connect(db_path) as conn:
        return list(conn.execute(sql).fetchall())


class _MemoryObjectStore(object_store.ObjectStore):
    """测试用内存对象存储适配器：记录调用并支持显式注入故障。"""

    def __init__(self, fail_put: bool = False) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_put = fail_put
        self.calls: list[tuple[str, str]] = []

    def put(self, digest: str, data: bytes) -> None:
        self.calls.append(("put", digest))
        if self.fail_put:
            raise object_store.ObjectStoreError("object store down")
        self.objects[digest] = data

    def get(self, digest: str) -> bytes:
        self.calls.append(("get", digest))
        if digest not in self.objects:
            raise object_store.ObjectStoreError("missing object")
        return self.objects[digest]

    def exists(self, digest: str) -> bool:
        self.calls.append(("exists", digest))
        return digest in self.objects

    def delete(self, digest: str) -> None:
        self.calls.append(("delete", digest))
        self.objects.pop(digest, None)

    def list_keys(self) -> list[str]:
        self.calls.append(("list", ""))
        return sorted(self.objects)


# ---------------------------------------------------------------------------
# 对象存储端口
# ---------------------------------------------------------------------------


def test_local_object_store_contract(tmp_path: Path) -> None:
    store = object_store.LocalObjectStore(tmp_path)
    digest = "ab" + "0" * 62
    data = b'{"hello": "world"}'

    store.put(digest, data)
    assert store.exists(digest) is True
    assert store.get(digest) == data
    assert store.path(digest) == tmp_path / "ab" / f"{digest}.json"

    # 重复写入幂等：内容不变，无临时文件残留
    store.put(digest, data)
    assert store.get(digest) == data
    assert not list((tmp_path / "ab").glob(".tmp-*"))

    missing = "cd" + "1" * 62
    assert store.exists(missing) is False
    with pytest.raises(object_store.ObjectStoreError):
        store.get(missing)


def test_objects_module_delegates_to_injected_store() -> None:
    digest = "ef" + "2" * 62
    memory = _MemoryObjectStore()
    with objects.use_object_store(memory):
        assert objects.has_object(digest) is False
        objects.write_object(digest, b"payload")
        assert objects.has_object(digest) is True
        assert objects.read_object(digest) == b"payload"
        assert memory.calls == [("exists", digest), ("put", digest), ("exists", digest), ("get", digest)]
    assert objects.get_object_store() is not memory


def test_object_store_failure_maps_to_503_and_leaves_no_release(release_env: Path) -> None:
    _seed_term(release_env, "term_1", "GMV")
    failing = _MemoryObjectStore(fail_put=True)
    with objects.use_object_store(failing):
        status, payload = call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "store-down"})
    assert status == 503
    assert payload["error"]["code"] == "OBJECT_STORAGE_UNAVAILABLE"
    assert payload["error"]["retryable"] is True
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(0,)]


def test_missing_object_translates_to_storage_error() -> None:
    translated = mapping.translate(object_store.ObjectStoreError("gone"))
    assert translated is not None
    assert translated.code == "OBJECT_STORAGE_UNAVAILABLE" and translated.status == 503


def test_missing_release_object_degrades_to_503_on_read(release_env: Path) -> None:
    _seed_term(release_env, "term_1", "订单状态", "订单当前所处的阶段")
    status, payload = call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "publish"})
    assert status == 201, payload
    release_id = data_of(payload)["release_id"]
    digest = data_of(payload)["content_digest"]

    # 对象缺失但元数据仍在：消费读清楚报存储不可用，不伪装成空内容
    reader.forget_workspace(WORKSPACE)
    Path(objects.object_path(digest)).unlink()
    status, payload = call("GET", f"{RESOLVE}?release_id={release_id}&q={quote('订单状态')}")
    assert status == 503
    assert payload["error"]["code"] == "OBJECT_STORAGE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# Release 作用域术语向量索引
# ---------------------------------------------------------------------------


_SAVED_INDEXES: dict[str, _FakeVectorStore] = {}


class _FakeVectorStore:
    """只实现构建与读取所需面的 FAISSStore 替身。"""

    def __init__(self, dims: int) -> None:
        self.dims = dims
        self.index = SimpleNamespace(metadata={})
        self.vectors: dict[str, list[float]] = {}
        self.saved: Path | None = None

    def add_vectors(self, vectors, ids, metadata) -> None:
        for vector_id, vector, meta in zip(ids, vectors, metadata):
            self.index.metadata[vector_id] = meta
            self.vectors[vector_id] = list(vector)

    def save_index(self, path: Path) -> None:
        self.saved = Path(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"fake-index")
        _SAVED_INDEXES[str(path)] = self

    def scan_vectors(self, offset: int, limit: int) -> list[dict]:
        ids = list(self.vectors)[offset:offset + limit]
        return [{"id": vector_id, "metadata": self.index.metadata[vector_id],
                 "vector": self.vectors[vector_id]} for vector_id in ids]


def _outcome(vectors: list[list[float]], texts: list[str]) -> embedding.EmbedOutcome:
    return embedding.EmbedOutcome(
        vectors=tuple(tuple(v) for v in vectors), texts=tuple(texts),
        model="fake", dims=len(vectors[0]) if vectors else 0,
    )


@pytest.fixture()
def fake_vectors(monkeypatch):
    """启用假 embedding 与假 FAISS 存储；返回保存现场以便断言。"""
    _SAVED_INDEXES.clear()
    state = SimpleNamespace(built={}, saved_by_path=_SAVED_INDEXES, dims=4, fail_embed=False)

    def embed(texts: list[str]) -> list[list[float]]:
        if state.fail_embed:
            raise RuntimeError("embedding down")
        return [[1.0, 0.0, 0.0, 0.0][:state.dims] for _ in texts]

    def new_store(dims: int | None = None) -> _FakeVectorStore:
        store = _FakeVectorStore(dims or state.dims)
        state.built[str(dims)] = store
        return store

    def load_store(path: Path) -> _FakeVectorStore:
        if str(path) not in state.saved_by_path:
            raise ValueError("corrupt index")
        return state.saved_by_path[str(path)]

    monkeypatch.setattr(sync, "_embedding_configured", lambda: True)
    monkeypatch.setattr(sync, "_embed_texts", embed)
    monkeypatch.setattr(release_vectors, "_new_store", new_store)
    monkeypatch.setattr(release_vectors, "_load_store", load_store)
    monkeypatch.setattr(embedding, "query_vectors",
                        lambda query, **kw: _outcome([[1.0 if i == 0 else 0.0 for i in range(state.dims)]], [query]))
    yield state
    _SAVED_INDEXES.clear()


def _publish(key: str = "publish") -> dict:
    status, payload = call("POST", PUBLISH, body={}, headers={"Idempotency-Key": key})
    assert status == 201, payload
    return data_of(payload)


def test_publish_warms_release_scoped_index_and_isolates_working_copy(
    release_env: Path, fake_vectors,
) -> None:
    _seed_term(release_env, "term_a", "交易规模", "按有效交易计算的 GMV")
    release = _publish()
    release_id = release["release_id"]
    path = release_vectors.release_vector_path(WORKSPACE, release_id)

    assert path.exists()
    assert WORKSPACE in path.parts and "releases" in path.parts and path.name == f"{release_id}.faiss"
    # 只写版本内索引，不触碰 Working Copy 的 workspace 级索引
    assert not sync._vector_path(WORKSPACE).exists()
    assert path != sync._vector_path(WORKSPACE)

    # resolve 命中版本内向量通道，且不读取 Working Copy 索引
    monkeypatch_store = sync._faiss_store
    sync._faiss_store = lambda workspace_id, dims=None: (_ for _ in ()).throw(AssertionError("working copy read"))
    try:
        from dataswarm.knowledge.engine.glossary import release_view

        result = release_view.resolve(WORKSPACE, release_id, "业务量态势")
    finally:
        sync._faiss_store = monkeypatch_store
    assert result["degraded"] is False
    assert result["query_vectors"] == ["业务量态势"]
    assert [m["term"]["term_id"] for m in result["matches"]] == ["term_a"]
    hit = result["matches"][0]
    assert hit["match_type"] == "vector" and hit["score"] == 0.9
    assert hit["emb_via"] == "业务量态势"
    assert hit["matched_text"] == "交易规模：按有效交易计算的 GMV"


def test_releases_do_not_share_vector_indexes(release_env: Path, fake_vectors) -> None:
    _seed_term(release_env, "term_a", "交易规模", "按有效交易计算的 GMV")
    first = _publish("publish-1")
    _seed_term(release_env, "term_b", "净收入", "扣除退款后的收入")
    second = _publish("publish-2")
    first_id, second_id = first["release_id"], second["release_id"]
    assert first_id != second_id
    first_path = release_vectors.release_vector_path(WORKSPACE, first_id)
    second_path = release_vectors.release_vector_path(WORKSPACE, second_id)
    assert first_path.exists() and second_path.exists() and first_path != second_path

    # 清掉进程缓存，迫使从磁盘按路径加载，验证物理文件隔离
    with release_vectors._release_lock:
        release_vectors._release_cache.clear()

    from dataswarm.knowledge.engine.glossary import release_view

    old = release_view.resolve(WORKSPACE, first_id, "业务量态势")
    assert [m["term"]["term_id"] for m in old["matches"]] == ["term_a"]
    new = release_view.resolve(WORKSPACE, second_id, "业务量态势")
    assert {m["term"]["term_id"] for m in new["matches"]} == {"term_a", "term_b"}


def test_missing_release_index_degrades_without_fallback(release_env: Path, fake_vectors, monkeypatch) -> None:
    _seed_term(release_env, "term_a", "订单状态", "订单当前所处的阶段")
    release = _publish()
    release_id = release["release_id"]
    path = release_vectors.release_vector_path(WORKSPACE, release_id)
    path.unlink()
    with release_vectors._release_lock:
        release_vectors._release_cache.clear()
    monkeypatch.setattr(sync, "_faiss_store", lambda workspace_id, dims=None: (_ for _ in ()).throw(
        AssertionError("must not fall back to working copy index")))

    from dataswarm.knowledge.engine.glossary import release_view

    result = release_view.resolve(WORKSPACE, release_id, "订单状态")
    assert result["degraded"] is True
    assert result["warnings"] == [release_vectors.WARN_RELEASE_INDEX_MISSING]
    assert result["query_vectors"] == []
    assert [m["term"]["term_id"] for m in result["matches"]] == ["term_a"]
    assert result["matches"][0]["match_type"] in {"alias", "like"}


def test_corrupt_release_index_degrades(release_env: Path, fake_vectors) -> None:
    _seed_term(release_env, "term_a", "订单状态", "订单当前所处的阶段")
    release = _publish()
    release_id = release["release_id"]
    fake_vectors.saved_by_path.pop(str(release_vectors.release_vector_path(WORKSPACE, release_id)))
    with release_vectors._release_lock:
        release_vectors._release_cache.clear()

    from dataswarm.knowledge.engine.glossary import release_view

    result = release_view.resolve(WORKSPACE, release_id, "订单状态")
    assert result["degraded"] is True
    assert result["warnings"] == [release_vectors.WARN_RELEASE_INDEX_MISSING]


def test_release_vector_dimension_drift_warns(release_env: Path, fake_vectors) -> None:
    _seed_term(release_env, "term_a", "交易规模", "按有效交易计算的 GMV")
    release = _publish()
    release_id = release["release_id"]
    fake_vectors.dims = 8

    from dataswarm.knowledge.engine.glossary import release_view

    result = release_view.resolve(WORKSPACE, release_id, "业务量态势")
    assert result["degraded"] is True
    assert result["warnings"] == [recall.WARN_DIMS_MISMATCH]
    assert result["query_vectors"] == ["业务量态势"]


def test_embedding_failure_does_not_block_publish_or_import(release_env: Path, fake_vectors) -> None:
    _seed_term(release_env, "term_a", "交易规模", "按有效交易计算的 GMV")
    fake_vectors.fail_embed = True
    release = _publish("publish-fail")
    release_id = release["release_id"]
    assert release["status"] == "ready" and release["is_active"]
    assert not release_vectors.release_vector_path(WORKSPACE, release_id).exists()

    from dataswarm.knowledge.engine.release import protocol
    package = protocol.new_document(terms=[{"term_id": "term_imported", "name": "外部口径", "definition": "外部定义"}])
    task, _created = import_release_package(package, key="import-fail")
    assert task["status"] == "succeeded", task
    assert not release_vectors.release_vector_path(WORKSPACE, str(task["result_ref"])).exists()
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(1,)]


def test_import_warms_release_scoped_index_without_switching_active(release_env: Path, fake_vectors) -> None:
    _seed_term(release_env, "term_a", "交易规模", "按有效交易计算的 GMV")
    from dataswarm.knowledge.engine.release import protocol
    package = protocol.new_document(terms=[{"term_id": "term_imported", "name": "外部口径", "definition": "外部定义"}])
    task, _created = import_release_package(package, key="import-warm")
    assert task["status"] == "succeeded", task
    release_id = str(task["result_ref"])
    imported = data_of(call("GET", f"{ROOT}/releases/{release_id}")[1])
    assert imported["is_active"] is False
    assert release_vectors.release_vector_path(WORKSPACE, release_id).exists()
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(0,)]

    from dataswarm.knowledge.engine.glossary import release_view

    result = release_view.resolve(WORKSPACE, release_id, "业务量态势")
    assert [m["term"]["term_id"] for m in result["matches"]] == ["term_imported"]
    assert result["matches"][0]["match_type"] == "vector"


def test_build_returns_failed_status_without_raising(release_env: Path, monkeypatch) -> None:
    monkeypatch.setattr(sync, "_embedding_configured", lambda: True)
    monkeypatch.setattr(sync, "_embed_texts", lambda texts: (_ for _ in ()).throw(RuntimeError("down")))
    _seed_term(release_env, "term_a", "交易规模", "按有效交易计算的 GMV")
    release = _publish("direct-build")
    result = release_vectors.build_release_vectors(WORKSPACE, release["release_id"])
    assert result["status"] == "failed"
    assert "RuntimeError" in result["reason"]


def test_build_skips_when_embedding_unconfigured(release_env: Path, monkeypatch) -> None:
    monkeypatch.setattr(sync, "_embedding_configured", lambda: False)
    _seed_term(release_env, "term_a", "交易规模", "按有效交易计算的 GMV")
    release = _publish("skip-build")
    result = release_vectors.build_release_vectors(WORKSPACE, release["release_id"])
    assert result == {"status": "skipped", "reason": "embedding_not_configured"}
    assert not release_vectors.release_vector_path(WORKSPACE, release["release_id"]).exists()
