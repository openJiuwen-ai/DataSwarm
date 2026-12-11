# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reuse owned evidence and run reproducible Python calculations over its full CSVs."""
from __future__ import annotations

import csv
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time

from . import evidence, task_store
from .contracts import FetchAction, TaskSpec

# Small results remain visible for interpretation; larger tables stay bounded.
_PREVIEW_ROWS = 10
_SMALL_RESULT_ROWS = 20
_SMALL_RESULT_JSON_CHARS = 4000


def _preview(rows: list, row_count: int) -> dict:
    """Bound serialized preview rows and explain omissions without altering cells."""
    reasons = []
    if row_count > _SMALL_RESULT_ROWS:
        reasons.append("row_limit")
    elif len(rows) < row_count:
        reasons.append("incomplete_stored_preview")
    elif len(json.dumps(rows, ensure_ascii=False, default=str)) > _SMALL_RESULT_JSON_CHARS:
        reasons.append("json_char_limit")
    limit = _PREVIEW_ROWS if reasons else _SMALL_RESULT_ROWS
    selected: list = []
    chars = 2  # JSON array brackets; default separators add two chars between rows.
    for row in rows[:limit]:
        size = len(json.dumps(row, ensure_ascii=False, default=str)) + (2 if selected else 0)
        if chars + size > _SMALL_RESULT_JSON_CHARS:
            if "json_char_limit" not in reasons:
                reasons.append("json_char_limit")
            break
        selected.append(row)
        chars += size
    result = {"rows": selected, "preview_only": row_count > len(selected)}
    if result["preview_only"]:
        result["preview_truncation"] = {"reasons": reasons, "returned_rows": len(selected),
            "total_rows": row_count, "row_limit": limit, "json_char_limit": _SMALL_RESULT_JSON_CHARS}
    return result


@dataclass(frozen=True)
class ComputationTarget:
    """Parent output identity; never a leased or business-complete fetch task."""

    task_id: str
    source_id: str
    row_limit: int = 500


def model_record(record: dict) -> dict:
    """Keep decision data in model context; full code and file audits stay durable."""
    fields = ("evidence_id", "artifact", "kind", "columns", "row_count", "quality", "authoritative", "sql", "note",
              "limitations", "data_scope", "preview_rows", "input_evidence_refs", "selected_metrics")
    result = {key: record[key] for key in fields if key in record}
    if "preview_rows" in result:
        preview = _preview(result["preview_rows"], record.get("row_count", 0))
        result["preview_rows"] = preview.pop("rows")
        result.update(preview)
    algorithm = record.get("computation", {}).get("analysis_result")
    if algorithm:
        result["algorithm_review"] = {key: algorithm[key] for key in ("self_check", "guidance", "disclaimer")
                                      if key in algorithm}
    return result


def catalog(state: dict, source_id: str | None = None) -> list[dict]:
    """Expose result metadata in the current analysis, without copying row data.

    多源开放探索（2026-11-28）：任务结果目录不再按任务声明源过滤——
    证据本身逐条带 source_bindings 溯源；source_id 参数保留给旧调用方（忽略）。
    """
    return [{"evidence_id": eid, "task_id": owner["spec"]["task_id"],
             "question": owner["spec"]["query_text"], "constraints": owner["spec"].get("constraints", []),
             "assumptions": [{"issue": decision["issue"], "selected": decision["selected"]}
                             for decision in state.get("assumptions", {}).values()
                             if owner["spec"]["task_id"] in decision["affected_tasks"]],
             "completion": (owner.get("completion") or {}).get("status", "pending"),
             "source_ids": sorted({binding.get("source_id") for binding in
                                   (owner["result"].get("source_bindings") or [])
                                   if binding.get("source_id")}),
             **{key: owner["result"].get(key) for key in (
                 "artifact", "columns", "row_count", "quality", "limitations", "data_scope", "kind")}}
            for eid, owner in evidence.available(state).items()]


def load_inputs(state: dict, source_id: str | None, refs: list[str]) -> list[dict]:
    """Resolve owned evidence and verify its publication, lineage and complete file."""
    available = evidence.available(state)
    loaded = []
    for ref in dict.fromkeys(refs):
        owner = available.get(ref)
        if not owner or source_id is not None and owner["spec"]["source_id"] != source_id:
            raise ValueError("input evidence must be available in this analysis and data source: " + ref)
        record = owner["result"]
        issues = evidence.version_issues(record, state["workspace_id"])
        issues.extend(evidence.lineage_issues(record, available))
        if issues:
            raise ValueError("; ".join(issues))
        path = Path(record["artifact"])
        if hashlib.sha256(path.read_bytes()).hexdigest() != record["artifact_hash"]:
            raise ValueError("input artifact hash mismatch: " + ref)
        with path.open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
            if reader.fieldnames != record["columns"] or len(rows) != record["row_count"]:
                raise ValueError("input artifact structure mismatch: " + ref)
        loaded.append({"record": record, "rows": rows, "source_id": owner["spec"]["source_id"]})
    return loaded


def execute(body: dict, spec: TaskSpec | ComputationTarget, action: FetchAction, *, source_id: str = "") -> dict:
    """Inspect, reuse or compute with existing evidence, without business SQL.

    ``source_id`` is the data source the worker declared on its action. A task spec no
    longer carries one, and registering a result needs it to bind the result to its source.
    When the worker did not declare one, the source shared by every input result is used.
    """
    from . import fetch_service as fetch

    state = task_store.get(body["analysis_id"])
    if action.action == "inspect_result":
        from .contracts import ResultRead
        from .result_reader import read

        requests = action.read_requests or [ResultRead(evidence_id=ref) for ref in action.evidence_refs]
        return read(state, requests, source_id=None)
    input_source = None
    inputs = load_inputs(state, input_source, action.evidence_refs)
    if not body.get("parent_computation") and not source_id:
        sources = {str(binding.get("source_id") or "") for item in inputs
                   for binding in item["record"].get("source_bindings") or []}
        if len(sources) != 1 or "" in sources:
            raise fetch._undeclared_source_error()
        source_id = next(iter(sources))
    if action.action == "reuse_result":
        tables = {str(index): {"columns": item["record"]["columns"], "rows": item["rows"]}
                  for index, item in enumerate(inputs)}
        computation = {"method": "reuse"}
    elif action.algorithm:
        from .algorithm_tools import calculate

        tables, computation = calculate(action.algorithm, action.params, inputs)
    else:
        tables, computation = _compute(body, spec, action, inputs, state)
    # Validate every output before registering any evidence.
    for table in tables.values():
        _validate_table(table, spec.row_limit)
    if not body.get("parent_computation"):
        with task_store.mutate(body["analysis_id"]) as current:
            current["tasks"][spec.task_id].pop("pending_computation", None)
    # Publication changes while a script runs must not bless a stale result.
    load_inputs(task_store.get(body["analysis_id"]), input_source, action.evidence_refs)
    saved = []
    for name, table in tables.items():
        selected = [inputs[int(name)]] if action.action == "reuse_result" else inputs
        records = [item["record"] for item in selected]
        quality = "qualified" if any(r["quality"] == "qualified" for r in records) else (
            "valid_empty" if not table["rows"] else "usable")
        limitations = list(dict.fromkeys(value for r in records for value in r.get("limitations", [])))
        snapshots = {v["source_id"]: v for r in records for v in r.get("semantic_versions", {}).get("snapshots", [])}
        provenance = {"kind": "reuse" if action.action == "reuse_result" else "computation",
                      "input_evidence_refs": [r["evidence_id"] for r in records],
                      "input_sources": [{"evidence_id": item["record"]["evidence_id"],
                                         "source_id": item["source_id"]} for item in selected],
                      "computation": {**computation, "output_name": name,
                          "input_hashes": {r["evidence_id"]: r["artifact_hash"] for r in records}},
                      "limitations": limitations,
                      "data_scope": {"population": "derived", "complete": (
                          False if any(r.get("data_scope", {}).get("complete") is False for r in records) else
                          None if any(r.get("data_scope", {}).get("complete") is not True for r in records) else True),
                          "inputs": [r.get("data_scope", {}) for r in records]},
                      "semantic_versions": {"snapshots": list(snapshots.values())},
                      "metric_versions": {k: v for r in records for k, v in r.get("metric_versions", {}).items()},
                      "selected_metrics": list(dict.fromkeys(k for r in records for k in r.get("selected_metrics", [])))}
        output_body = {**body, "attempt_id": body["attempt_id"] + "-" + hashlib.sha256(name.encode()).hexdigest()[:12]}
        output = {**table, "row_count": len(table["rows"])}
        note = action.reason or "Reused existing evidence"
        if body.get("parent_computation"):
            saved.append(fetch.result_record(output_body, spec.task_id, "", output, quality, note,
                                             provenance=provenance))
        else:
            if not isinstance(spec, TaskSpec):
                raise ValueError("task result registration requires a task specification")
            response = fetch._complete(output_body, spec, "", output, quality, note, provenance=provenance,
                                       source_id=source_id)
            saved.append(response["result"])
    return {"ok": True, "status": "results_reused" if action.action == "reuse_result" else "computation_succeeded",
            "results": saved}


def _validate_table(table: dict, row_limit: int) -> None:
    if not isinstance(table, dict):
        raise ValueError("each computation output must contain columns and rows")
    columns, rows = table.get("columns"), table.get("rows")
    if (not isinstance(columns, list) or not columns or any(not isinstance(c, str) or not c for c in columns)
            or len(set(columns)) != len(columns) or not isinstance(rows, list)):
        raise ValueError("computation output requires unique named columns and a rows list")
    if len(rows) > row_limit:
        raise ValueError("computation output exceeds row_limit; aggregate or explicitly increase row_limit")
    for index, row in enumerate(rows):
        if not (isinstance(row, dict) and set(row) == set(columns)
                or isinstance(row, list) and len(row) == len(columns)):
            actual = sorted(row) if isinstance(row, dict) else len(row) if isinstance(row, list) else type(row).__name__
            raise ValueError(f"output.rows[{index}]: computation row does not match output columns；"
                             f"expected_columns={columns}，actual={actual}；仅修计算输出结构，复用输入证据")
        values = row.values() if isinstance(row, dict) else row
        if any(isinstance(value, (dict, list)) for value in values):
            raise ValueError(f"output.rows[{index}]: computation cells must be scalar values；"
                             "将嵌套对象或数组展开为独立列/表，不重查原始数据")
    json.dumps(table, allow_nan=False)


def _compute(body: dict, spec: TaskSpec | ComputationTarget, action: FetchAction, inputs: list[dict], state: dict) -> tuple[dict, dict]:
    from . import fetch_service as fetch
    from . import compute_runner

    folder = fetch._artifact_dir(body["analysis_id"], spec.task_id) / hashlib.sha256(
        body["attempt_id"].encode()).hexdigest()[:16]
    folder.mkdir(parents=True, exist_ok=True)
    helper_path = Path(__file__).with_name("compute_helpers.py")
    saved_helpers = folder / "helpers.py"
    saved_helpers.write_bytes(helper_path.read_bytes())
    from .budget_service import delivery_reserve

    reserve = min(30, delivery_reserve(state) / 2) if state.get("phase") == "closing" else delivery_reserve(state)
    timeout = 60 if state.get("phase") == "closing" else min(60, int(state["deadline"] - time.time() - reserve))
    if timeout < 1:
        raise ValueError("insufficient time remaining for computation")
    compute_runner.run(folder, action.code or "",
        {item["record"]["evidence_id"]: item["rows"] for item in inputs}, action.params, timeout)
    output_path = folder / "output.json"
    if not output_path.is_file() or output_path.stat().st_size > 20_000_000:
        raise ValueError("computation must produce a bounded output.json")
    output = json.loads(output_path.read_text(encoding="utf-8"))
    if not isinstance(output, dict) or not output:
        raise ValueError("output must be a table or a nonempty mapping of table names to tables")
    tables = {"result": output} if "columns" in output else output
    if any(not isinstance(key, str) or not key for key in tables):
        raise ValueError("computation table names must be nonempty strings")
    return tables, {"code": action.code, "params": action.params, "script": str(folder / "calculation.py"),
                    "helpers_hash": hashlib.sha256(saved_helpers.read_bytes()).hexdigest(),
                    "script_hash": hashlib.sha256((folder / "calculation.py").read_bytes()).hexdigest()}
