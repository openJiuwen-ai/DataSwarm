# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read bounded pages from verified complete evidence files for either agent."""
from __future__ import annotations

from . import evidence, task_store
from .contracts import ResultRead, ResultReadBatch
from .result_tools import load_inputs


def read(state: dict, requests: list[ResultRead], *, source_id: str | None = None) -> dict:
    """Return whole rows and exact continuation offsets, paginated only by row count.

    All files pass the same source, version, hash and lineage checks as compute.
    Reading never creates an artifact, queries business data or changes history.
    """
    available = evidence.available(state)
    loaded = {}
    pages = []
    # Validate the whole batch before returning any file contents.
    for request in requests:
        owner = available.get(request.evidence_id)
        if owner is None or source_id is not None and owner["spec"]["source_id"] != source_id:
            raise ValueError("read input must be valid evidence in this analysis and source: " + request.evidence_id)
        if request.evidence_id not in loaded:
            loaded[request.evidence_id] = load_inputs(
                state, owner["spec"]["source_id"], [request.evidence_id])[0]
        item = loaded[request.evidence_id]
        record, rows = item["record"], item["rows"]
        columns = request.columns or record["columns"]
        if len(set(columns)) != len(columns) or not set(columns) <= set(record["columns"]):
            raise ValueError("read columns must be unique existing columns: " + request.evidence_id)
        if request.offset > len(rows):
            raise ValueError("read offset exceeds total rows: " + request.evidence_id)
        pages.append({"evidence_id": request.evidence_id, "artifact": record["artifact"],
                      "columns": columns, "row_count": len(rows), "quality": record["quality"],
                      "data_scope": record.get("data_scope", {}), "limitations": record.get("limitations", []),
                      "input_evidence_refs": record.get("input_evidence_refs", []),
                      "offset": request.offset})
        page = pages[-1]
        page["rows"] = [{column: row[column] for column in columns}
                        for row in rows[request.offset:request.offset + request.limit]]
        end = request.offset + len(page["rows"])
        page.update(returned_rows=len(page["rows"]), has_more=end < len(rows), preview_only=end < len(rows),
                    next_offset=end if end < len(rows) else None)
        if page["has_more"]:
            page["read_truncation"] = {"reasons": ["row_limit"], "returned_rows": len(page["rows"]),
                "total_rows": len(rows), "offset": request.offset, "row_limit": request.limit}
    return {"ok": True, "status": "result_inspected", "inputs": pages}


def execute(body: dict) -> dict:
    """Parent read-results entry; workspace/session binding stays at existing boundaries."""
    batch = ResultReadBatch.model_validate({"read_requests": body["read_requests"]})
    return read(task_store.get(body["analysis_id"]), batch.read_requests)
