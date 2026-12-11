# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cost admission and expansion must fail before queueing or model work."""
from __future__ import annotations

import base64
import io
import zipfile
import zlib

import pytest

from dataswarm.knowledge.engine.knowledge import document_limits as limits, documents, extraction_admission as admission, extraction_jobs as jobs, store
from dataswarm.knowledge.engine.knowledge.document_cleaning import DocumentQualityError


def document(count, version="dv-test"):
    return {"version_id": version, "source": {}, "evidence": [
        {"evidence_id": f"ev-{i}", "text": "a" * 3500, "start": i * 3500, "end": (i + 1) * 3500}
        for i in range(count)
    ]}


@pytest.fixture(autouse=True)
def workspace(monkeypatch):
    monkeypatch.setattr(store, "_workspace", lambda: "ws-a")
    monkeypatch.setenv("KNOWLEDGE_EXTRACT_BATCH_CHARS", "3500")


@pytest.mark.parametrize("count,decision", [(200, "allow"), (201, "confirmation_required"),
                                                  (2000, "confirmation_required"),
                                                  (2001, "extraction_scope_too_large")])
def test_admission_thresholds_and_confirmation(count, decision):
    doc = document(count)
    result = admission.estimate([doc])
    assert result["estimated_batches"] == count
    assert result["decision"] == decision
    if count == 200:
        admission.admit([doc])
    else:
        with pytest.raises(admission.AdmissionRequired):
            admission.admit([doc])
        if count <= 2000:
            admission.admit([doc], result["estimate_fingerprint"])
        else:
            with pytest.raises(admission.AdmissionRequired):
                admission.admit([doc], result["estimate_fingerprint"])


def test_aggregate_confirmation_dedup_and_completed_checkpoint():
    first, second = document(150, "first"), document(150, "second")
    assert admission.estimate([first, first])["estimated_batches"] == 150
    with pytest.raises(admission.AdmissionRequired) as exc:
        admission.admit([first, second])
    assert exc.value.result["estimated_batches"] == 300
    first["extraction"] = {"batches": {documents._batch_key(b): {"status": "complete"}
                                     for b in admission.build_batches(first)}}
    assert admission.estimate([first, second])["estimated_batches"] == 150


@pytest.mark.parametrize("change", ["workspace", "config", "document", "checkpoint"])
def test_confirmation_cannot_approve_changed_estimate(monkeypatch, change):
    doc = document(201)
    fingerprint = admission.estimate([doc])["estimate_fingerprint"]
    if change == "workspace":
        monkeypatch.setattr(store, "_workspace", lambda: "ws-b")
    elif change == "config":
        monkeypatch.setenv("KNOWLEDGE_EXTRACT_BATCH_CHARS", "800")
    elif change == "document":
        doc["version_id"] = "another"
    else:
        key = documents._batch_key(admission.build_batches(doc)[0])
        doc["extraction"] = {"batches": {key: {"status": "complete"}}}
    with pytest.raises(admission.AdmissionRequired):
        admission.admit([doc], fingerprint)


@pytest.mark.parametrize("counts", [(150, 150), (1000, 1001)])
def test_submission_gate_does_not_partially_enqueue(monkeypatch, counts):
    docs = {"a": document(counts[0], "a"), "b": document(counts[1], "b")}
    monkeypatch.setattr(documents, "get_document", docs.get)
    monkeypatch.setattr(jobs, "_PENDING", set())
    monkeypatch.setattr(jobs, "_set_status", lambda *_a, **_k: pytest.fail("changed status before admission"))
    with pytest.raises(admission.AdmissionRequired):
        jobs.submit_extraction(["a", "b"], workspace_id="ws-a")
    assert not jobs._PENDING


def test_direct_extraction_gate_precedes_provider(monkeypatch):
    monkeypatch.setattr(documents, "get_document", lambda _id: document(2001))
    with pytest.raises(admission.AdmissionRequired):
        documents.extract_candidates("dv-test", provider=object())


def test_batch_estimate_includes_overlap():
    doc = document(1)
    doc["evidence"][0]["text"] = "a" * 7000
    doc["evidence"][0]["end"] = 7000
    assert admission.estimate([doc])["estimated_batches"] == 3


def test_docx_checks_compressed_and_expanded_size(monkeypatch, tmp_path):
    path = tmp_path / "small.docx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", "x" * 10000)
    monkeypatch.setattr(limits, "MAX_EXPANDED_BYTES", 9999)
    with pytest.raises(DocumentQualityError, match="document_size_limit"):
        limits.check_container(path)
    monkeypatch.setattr(limits, "MAX_FILE_BYTES", 1)
    with pytest.raises(DocumentQualityError) as exc:
        limits.check_container(path)
    assert exc.value.quality["kind"] == "原文件"


def test_actual_zip_read_cannot_bypass_declared_size(monkeypatch, tmp_path):
    path = tmp_path / "small.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a", "x")
    monkeypatch.setattr(limits, "MAX_EXPANDED_BYTES", 100)
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda *_a, **_k: io.BytesIO(b"a" * 101))
    with pytest.raises(DocumentQualityError):
        limits.check_container(path)


def test_zip_member_limit(monkeypatch, tmp_path):
    path = tmp_path / "many.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a", "")
        archive.writestr("b", "")
    monkeypatch.setattr(limits, "MAX_ZIP_MEMBERS", 1)
    with pytest.raises(DocumentQualityError):
        limits.check_container(path)


def test_text_utf8_limit_checked_before_cleaning(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.knowledge.document_cleaning import clean_parsed_document
    monkeypatch.setattr(limits, "MAX_TEXT_BYTES", 8)
    with pytest.raises(DocumentQualityError):
        clean_parsed_document({}, file_path=tmp_path / "a.txt", raw_bytes="汉字汉".encode())


def test_raw_file_limit_precedes_upload_write(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="30 MiB"):
        documents.upload_and_parse("huge.txt", base64.b64encode(b"x" * (30 * 1024 * 1024 + 1)).decode())
    assert not (tmp_path / "uploads").exists()


def test_pdf_flate_is_bounded_before_decoded_allocation(monkeypatch):
    from dataswarm.knowledge.engine.knowledge import pdf_bounded_parser as bounded
    from pdfminer.pdftypes import PDFStream, LIT
    import pdfplumber
    stream = PDFStream({"Filter": LIT("FlateDecode")}, zlib.compress(b"x" * 10001))

    class Xref:
        def get_objids(self):
            return [1]

    class Pdf:
        doc = None
        xrefs = [Xref()]
        def __init__(self):
            self.doc = self
        def getobj(self, _id):
            return stream
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(bounded, "MAX_EXPANDED_BYTES", 10000)
    monkeypatch.setattr(pdfplumber, "open", lambda _path: Pdf())
    with pytest.raises(DocumentQualityError):
        bounded.parse_pdf("unused.pdf")
    assert stream.data is None


def test_docx_body_limit_precedes_normal_parser(monkeypatch, tmp_path):
    path = tmp_path / "body.docx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="urn:w"><w:t>汉字汉</w:t></w:document>')
    monkeypatch.setattr(limits, "MAX_TEXT_BYTES", 8)
    with pytest.raises(DocumentQualityError):
        limits.check_container(path)


def test_raw_text_size_boundary(monkeypatch):
    monkeypatch.setattr(limits, "MAX_TEXT_BYTES", 8)
    limits.check_texts(["12345678"])
    with pytest.raises(DocumentQualityError):
        limits.check_texts(["123456789"])


def test_document_api_requires_explicit_workspace():
    from types import SimpleNamespace
    from urllib.parse import urlparse
    from dataswarm.knowledge.service.dispatch import _with_workspace
    replies = []
    handler = SimpleNamespace(headers={}, _write_json=lambda status, body: replies.append((status, body)))
    _with_workspace(handler, urlparse("/api/dataagent/knowledge/documents/extract"),
                    lambda *_args: pytest.fail("missing workspace dispatched"))
    assert replies[0][0] == 400


def test_http_cost_gate_returns_confirmation_without_work(monkeypatch):
    import json
    from types import SimpleNamespace
    from urllib.parse import urlparse
    from dataswarm.knowledge.engine.knowledge import api
    data = json.dumps({"version_ids": ["dv-test"]}).encode()
    replies = []
    handler = SimpleNamespace(headers={"Content-Length": str(len(data))}, rfile=io.BytesIO(data),
                              _write_json=lambda status, body: replies.append((status, body)))
    monkeypatch.setattr(documents, "get_document", lambda _id: document(201))
    # Resolve only the workspace, keeping DB/model boundaries forbidden.
    monkeypatch.setattr(jobs.workspace_context, "current_workspace", lambda: SimpleNamespace(workspace_id="ws-a"))
    monkeypatch.setattr(jobs, "_PENDING", set())
    monkeypatch.setattr(jobs, "_set_status", lambda *_a, **_k: pytest.fail("queued before confirmation"))
    api.handle_post(handler, urlparse("/api/dataagent/knowledge/documents/extract"))
    assert replies[0][0] == 409
    assert replies[0][1]["estimated_batches"] == 201
    assert replies[0][1]["estimate_fingerprint"]


def test_confirmed_combined_submission_passes_exact_grants_to_worker(monkeypatch):
    from queue import Queue
    docs = {"a": document(150, "a"), "b": document(150, "b")}
    queue = Queue()
    monkeypatch.setattr(documents, "get_document", docs.get)
    monkeypatch.setattr(jobs, "_QUEUE", queue)
    monkeypatch.setattr(jobs, "_PENDING", set())
    monkeypatch.setattr(jobs, "_ensure_worker", lambda: None)
    monkeypatch.setattr(jobs, "_set_status", lambda *_args: None)
    fingerprint = admission.estimate(list(docs.values()))["estimate_fingerprint"]
    result = jobs.submit_extraction(["a", "b"], workspace_id="ws-a", estimate_fingerprint=fingerprint)
    assert result["queued"] == ["a", "b"]
    for _ in range(2):
        workspace, version, grant = queue.get_nowait()
        assert workspace == "ws-a"
        admission.admit([docs[version]], grant)
        # Even a smaller changed estimate cannot reuse a queued grant.
        docs[version]["evidence"].pop()
        with pytest.raises(admission.AdmissionRequired):
            admission.admit([docs[version]], grant)


def test_document_from_other_workspace_is_unavailable(monkeypatch, tmp_path):
    from tests.unit_tests.dataagent.fixtures.knowledge_fixture import prepare_metadata_db, seed_document
    prepare_metadata_db(monkeypatch, tmp_path)
    original = seed_document(text="source evidence")
    monkeypatch.setattr(store, "_workspace", lambda: "ws-b")
    version = original["document_version_id"]
    assert documents.get_document(version) is None
    with pytest.raises(ValueError, match="not found"):
        documents.extract_candidates(version, provider=object())
    result = jobs.submit_extraction([version], workspace_id="ws-b")
    assert not result["queued"]
    assert result["skipped"] == [{"version_id": version, "reason": "not_found"}]


def test_http_body_rejects_oversize_before_reading():
    from types import SimpleNamespace
    from urllib.parse import urlparse
    from dataswarm.knowledge.engine.knowledge import api
    class Unreadable:
        def read(self, _size):
            pytest.fail("oversize request was read")
    replies = []
    handler = SimpleNamespace(headers={"Content-Length": str(42 * 1024 * 1024 + 1)}, rfile=Unreadable(),
                              _write_json=lambda status, body: replies.append((status, body)))
    assert api._body(handler) is None
    api.handle_post(handler, urlparse("/api/dataagent/knowledge/documents/upload"))
    assert replies[0][0] == 413
    assert "44040193" in replies[0][1]["detail"]
