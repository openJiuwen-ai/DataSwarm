# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Failed extraction checkpoints must recover consistently on retry."""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.knowledge import documents, landing, store
from dataswarm.knowledge.engine.knowledge.extraction_llm import ExtractionLLMError
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import prepare_metadata_db, seed_document


@pytest.mark.parametrize("failed_leaf", [None, 0, 1])
def test_successful_retry_clears_failed_checkpoint_and_is_idempotent(monkeypatch, tmp_path, failed_leaf):
    prepare_metadata_db(monkeypatch, tmp_path)
    monkeypatch.setattr(landing, "judge_landed", lambda _ids: None)
    text = "source evidence " * (60 if failed_leaf is not None else 1)
    document = seed_document(text=text, evidence=[{"text": text}])
    version_id = document["document_version_id"]

    class Provider:
        calls = 0
        retrying = False

        def generate_typed(self, _prompt, schema, **_kwargs):
            call = self.calls
            self.calls += 1
            if not self.retrying and (call == 0 or call == failed_leaf + 1):
                raise ExtractionLLMError("output truncated", truncated=True)
            return schema.model_validate({"assets": [{
                "asset_type": "example", "title": "Grounded example", "content": "source evidence",
                "evidence_index": 0, "evidence_quote": "source evidence", "confidence": 0.9,
            }]})

    provider = Provider()
    first = documents.extract_candidates(version_id, provider=provider)
    assert first["status"] == ("failed" if failed_leaf is None else "partial")
    assert len(first["failed_batches"]) == 1
    failed_entry = next(iter(documents.get_document(version_id)["extraction"]["batches"].values()))
    assert failed_entry["status"] == "failed"
    original_ids = set(failed_entry["asset_ids"])

    provider.retrying = True
    second = documents.extract_candidates(version_id, provider=provider)
    assert second["status"] == "complete" and not second["failed_batches"]
    entry = next(iter(documents.get_document(version_id)["extraction"]["batches"].values()))
    assert entry["status"] == "complete"
    assert not ({"reason", "error", "error_type"} & entry.keys())
    assert original_ids <= set(entry["asset_ids"])
    assert len(entry["asset_ids"]) == len(set(entry["asset_ids"]))
    assert not documents.list_documents()[0]["extraction_failed_batches"]

    calls = provider.calls
    third = documents.extract_candidates(version_id, provider=provider)
    assert provider.calls == calls
    assert {item["asset_id"] for item in third["candidates"]} == set(entry["asset_ids"])
    assert len(third["candidates"]) == len(store.list_assets())
