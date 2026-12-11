# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local extraction estimates and workspace-bound cost confirmation."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from typing import Any

_CONFIRMATION_KEY = secrets.token_bytes(32)


class AdmissionRequired(ValueError):
    """No work may start until this admission result is resolved."""

    def __init__(self, result: dict[str, Any]):
        super().__init__(result["decision"])
        self.result = result


def batch_cap() -> int:
    """Return the same bounded character cap for estimation and execution."""
    return max(800, min(8000, int(os.environ.get("KNOWLEDGE_EXTRACT_BATCH_CHARS", "3500"))))


def build_batches(document: dict) -> list[list[dict]]:
    """Build initial batches, including the execution path's overlap."""
    from .documents import _bounded_evidence

    cap = batch_cap()
    batches, batch, size = [], [], 0
    for evidence in _bounded_evidence(document["evidence"], cap):
        if batch and size + len(evidence["text"]) > cap:
            batches.append(batch)
            batch, size = [], 0
        batch.append(evidence)
        size += len(evidence["text"])
    if batch:
        batches.append(batch)
    return batches


def estimate(documents: list[dict]) -> dict[str, Any]:
    """Estimate pending batches without model calls or state changes."""
    from . import store
    from .documents import _batch_key

    details = []
    for document in sorted({d["version_id"]: d for d in documents}.values(), key=lambda d: d["version_id"]):
        checkpoint = (document.get("extraction") or {}).get("batches") or {}
        pending = [_batch_key(b) for b in build_batches(document)
                   if checkpoint.get(_batch_key(b), {}).get("status") != "complete"]
        details.append({"version_id": document["version_id"], "estimated_batches": len(pending),
                        "pending_keys": pending})
    identity = {"workspace_id": store._workspace(), "cap": batch_cap(), "documents": details}
    fingerprint = hmac.new(_CONFIRMATION_KEY, json.dumps(identity, sort_keys=True).encode(), hashlib.sha256).hexdigest()
    total = sum(d["estimated_batches"] for d in details)
    decision = "extraction_scope_too_large" if total > 2000 else "confirmation_required" if total > 200 else "allow"
    return {"workspace_id": identity["workspace_id"], "estimated_batches": total, "decision": decision,
            "estimate_fingerprint": fingerprint,
            "documents": [{k: v for k, v in d.items() if k != "pending_keys"} for d in details]}


def admit(documents: list[dict], confirmation: str = "") -> dict[str, Any]:
    """Require a fresh server-issued confirmation for 201..2000 batches."""
    result = estimate(documents)
    if result["decision"] == "extraction_scope_too_large":
        raise AdmissionRequired(result)
    if confirmation and not hmac.compare_digest(result["estimate_fingerprint"], str(confirmation)):
        result["decision"] = "confirmation_required"
        raise AdmissionRequired(result)
    if result["decision"] == "confirmation_required" and not hmac.compare_digest(
        result["estimate_fingerprint"], str(confirmation)
    ):
        raise AdmissionRequired(result)
    return result
