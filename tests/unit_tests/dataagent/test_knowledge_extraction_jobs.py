# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

import threading
import time
from pathlib import Path

from dataswarm.knowledge.engine.knowledge import documents, extraction_jobs, store


def _prepare(monkeypatch, tmp_path: Path) -> None:
    db_path = tmp_path / "knowledge.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR",
                       str(Path(__file__).resolve().parents[3] / "deploy" / "schema"))
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
    ensure_system_schema(f"sqlite://{db_path}")
    monkeypatch.setattr(store, "_workspace", lambda: "ws-test")
    # 后台线程没有请求上下文：测试里不解析真实 datasource.yaml
    monkeypatch.setattr(extraction_jobs.workspace_context, "set_current", lambda _wid: None)
    documents._persist_document(
        {"document_id": "doc-test", "version_id": "dv-test", "text": "source evidence",
         "evidence": [{"evidence_id": "ev-test", "start": 0, "end": 15, "text": "source evidence"}],
         "source": {"source_id": "source-test", "name": "fixture.md", "sha256": "hash"},
         "metadata": {}, "quality": {}})


def _wait(predicate, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_submit_queues_and_worker_marks_complete(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    calls: list[str] = []

    def fake_extract(version_id: str, **_kwargs):
        calls.append(version_id)
        document = documents.get_document(version_id)
        document.setdefault("extraction", {})["status"] = "complete"
        documents._save_extraction(document)
        return {"version_id": version_id, "candidates": []}

    monkeypatch.setattr(documents, "extract_candidates", fake_extract)
    result = extraction_jobs.submit_extraction(["dv-test"])
    assert result["queued"] == ["dv-test"] and result["skipped"] == []
    assert _wait(lambda: calls == ["dv-test"])
    assert _wait(lambda: not extraction_jobs.is_pending("default", "dv-test"))
    assert documents.get_document("dv-test")["extraction"]["status"] == "complete"


def test_submit_skips_unknown_document_and_duplicate_submission(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    release = threading.Event()
    started = threading.Event()

    def blocking_extract(version_id: str, **_kwargs):
        started.set()
        release.wait(3)
        document = documents.get_document(version_id)
        document.setdefault("extraction", {})["status"] = "complete"
        documents._save_extraction(document)

    monkeypatch.setattr(documents, "extract_candidates", blocking_extract)
    first = extraction_jobs.submit_extraction(["dv-test", "dv-missing"])
    assert first["queued"] == ["dv-test"]
    assert first["skipped"] == [{"version_id": "dv-missing", "reason": "not_found"}]
    assert _wait(started.is_set)
    second = extraction_jobs.submit_extraction(["dv-test"])
    assert second["queued"] == []
    assert second["skipped"] == [{"version_id": "dv-test", "reason": "already_running"}]
    release.set()
    assert _wait(lambda: not extraction_jobs.is_pending("default", "dv-test"))


def test_stale_running_status_is_reported_as_failed(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    document = documents.get_document("dv-test")
    document["extraction"] = {"status": "running"}
    documents._save_extraction(document)
    row = next(r for r in documents.list_documents() if r["version_id"] == "dv-test")
    assert row["extraction_status"] == "failed"
    assert "服务重启" in row["extraction_error"]
