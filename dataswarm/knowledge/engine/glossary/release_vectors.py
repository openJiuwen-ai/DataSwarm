# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""术语向量的 Release 作用域索引：按 ``(workspace_id, release_id)`` 隔离构建与读取。

索引放在 ``data/glossary/vectors/<workspace>/releases/<release_id>.faiss``，与
Working Copy 索引（``<workspace>.faiss``）物理分离；读取只加载当前 Release 的
索引，缺失/损坏/未配置 embedding 时降级为词法通道，绝不跨版本回退。
构建是派生动作：失败只返回状态，不改变 Release 状态（设计 04 §1/§3）。
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

from ..metrics import embedding
from ..release import reader
from . import recall, sync

logger = logging.getLogger(__name__)

_release_lock = threading.Lock()
_release_cache: dict[tuple[str, str, str], Any] = {}
_release_store_locks: dict[tuple[str, str, str], threading.Lock] = {}

WARN_RELEASE_INDEX_MISSING = "release 固定版本暂无版本内向量索引，向量通道已降级"


def release_vector_path(workspace_id: str, release_id: str) -> Path:
    """Return the isolated FAISS path for one Release."""
    return Path(sync._VECTOR_DIR) / workspace_id / "releases" / f"{release_id}.faiss"


def _lock_key(workspace_id: str, release_id: str) -> tuple[str, str, str]:
    return (workspace_id, release_id, str(release_vector_path(workspace_id, release_id)))


def _store_lock(workspace_id: str, release_id: str) -> threading.Lock:
    key = _lock_key(workspace_id, release_id)
    with _release_lock:
        lock = _release_store_locks.get(key)
        if lock is None:
            lock = _release_store_locks[key] = threading.Lock()
        return lock


def _new_store(dims: int | None = None) -> Any:
    from semantica.vector_store.faiss_store import FAISSStore  # type: ignore[import-untyped]

    store = FAISSStore(dimension=dims or 768)
    store.create_index("flat", "L2")
    return store


def _load_store(path: Path) -> Any:
    from semantica.vector_store.faiss_store import FAISSStore  # type: ignore[import-untyped]

    store = FAISSStore(dimension=768)
    store.load_index(path)
    return store


def load_release_store(workspace_id: str, release_id: str) -> Any | None:
    """Load the Release-scoped FAISS index if present; missing/corrupt returns ``None``."""
    key = _lock_key(workspace_id, release_id)
    path = Path(key[2])
    with _store_lock(workspace_id, release_id):
        with _release_lock:
            cached = _release_cache.get(key)
        if cached is not None:
            return cached
        if not path.exists():
            return None
        try:
            store = _load_store(path)
        except Exception as exc:  # noqa: BLE001 - 索引损坏按缺失降级，不抛给消费请求
            logger.warning("[glossary.release_vectors] 版本内索引不可用 workspace=%s release=%s: %s",
                           workspace_id, release_id, type(exc).__name__)
            return None
        with _release_lock:
            _release_cache[key] = store
        return store


def build_release_vectors(workspace_id: str, release_id: str) -> dict[str, Any]:
    """Build/rebuild the Release-scoped term vector index (best effort, never raises)."""
    if not sync._embedding_configured():
        return {"status": "skipped", "reason": "embedding_not_configured"}
    try:
        terms = [row for row in reader.rows(workspace_id, release_id, "glossary_terms")
                 if str(row.get("status") or "") == "active"]
        ids: list[str] = []
        documents: list[str] = []
        metadata: list[dict[str, Any]] = []
        for term in terms:
            term_ids, docs, metas = sync._term_vector_records(term)
            ids.extend(term_ids)
            documents.extend(docs)
            metadata.extend(metas)
        if not ids:
            return {"status": "ok", "vectors": 0}
        vectors = sync._embed_texts(documents)
        dims = len(vectors[0]) if vectors else 0
        path = release_vector_path(workspace_id, release_id)
        key = _lock_key(workspace_id, release_id)
        with _store_lock(workspace_id, release_id):
            path.parent.mkdir(parents=True, exist_ok=True)
            store = _new_store(dims or 768)
            store.add_vectors(vectors, ids=ids, metadata=metadata)
            store.save_index(path)
            with _release_lock:
                _release_cache[key] = store
        return {"status": "ok", "vectors": len(ids), "terms": len(terms)}
    except Exception as exc:  # noqa: BLE001 - 派生索引失败不影响发布与读取
        logger.warning("[glossary.release_vectors] 构建版本内索引失败 workspace=%s release=%s: %s",
                       workspace_id, release_id, type(exc).__name__)
        return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}


def drop_release_vectors(workspace_id: str, release_id: str) -> None:
    """Delete the Release-scoped index artifacts and cache entry."""
    key = _lock_key(workspace_id, release_id)
    with _release_lock:
        _release_cache.pop(key, None)
    path = Path(key[2])
    for artifact in (path, Path(str(path) + ".meta.json")):
        if artifact.exists():
            artifact.unlink()


def vector_hits(workspace_id: str, release_id: str, terms_by_id: dict[str, dict], query: str,
                warnings: list[str]) -> tuple[dict[str, dict], list[str]]:
    """Score query against the Release-scoped vectors only; degrade without crossing versions."""
    store = load_release_store(workspace_id, release_id)
    entries = recall._scan_entries(store) if store is not None else []
    if not entries:
        warnings.append(WARN_RELEASE_INDEX_MISSING if store is None else recall.WARN_INDEX_EMPTY)
        return {}, []
    outcome = embedding.query_vectors(query)
    if not outcome.ok:
        warnings.append(outcome.error or embedding.WARN_UNAVAILABLE)
        return {}, []
    if len(entries[0]["vector"]) != outcome.dims:
        warnings.append(recall.WARN_DIMS_MISMATCH)
        return {}, list(outcome.texts)

    hits: dict[str, dict] = {}
    for entry in entries:
        meta = entry.get("metadata") or {}
        term = terms_by_id.get(str(meta.get("term_id") or ""))
        if term is None:
            continue
        score, win_idx, _raw = embedding.score_against(outcome.vectors, entry["vector"])
        if score <= 0.0:
            continue
        fused = round(score * recall._VECTOR_FUSION_FACTOR, 4)
        kind = str(meta.get("kind") or "canonical")
        if kind == "synonym":
            text = f"{meta.get('text', '')}（{term['name']}）"
        else:
            text = f"{term['name']}：{term['definition']}"
        prev = hits.get(term["term_id"])
        if prev is None or fused > prev["score"]:
            via = outcome.texts[win_idx] if win_idx < len(outcome.texts) else ""
            hits[term["term_id"]] = {"score": fused, "matched_text": text, "emb_via": via}
    return hits, list(outcome.texts)
