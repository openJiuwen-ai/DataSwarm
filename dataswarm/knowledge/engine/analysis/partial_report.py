# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Organize partial delivery by business topic without dropping charts or explanations."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

from .evidence import available


def _title(spec: dict) -> str:
    title = str(spec.get("query_text") or spec.get("purpose") or "分析结果").strip()
    title = re.split(r"[：:？?；;]", title, maxsplit=1)[0]
    return re.sub(r"^(?:回答|分析|核实|核对|解释)\s*", "", title).strip(" ：:。") or "分析结果"


def _visual(record: dict, fields: dict | None = None) -> dict:
    """Use actual columns and values; identifiers and ambiguous data remain tables."""
    rows, columns = record.get("preview_rows", []), record.get("columns", [])
    if not rows or not columns:
        return {}
    # Use explicit delivery roles when available, never a numeric column guess.
    fields = fields or {}
    period = fields.get("period") or fields.get("month")
    measure = next((fields[role] for role in ("revenue", "amount", "sales") if role in fields), None)
    if period in columns and measure in columns and len(rows) > 1:
        dates = [str(row.get(period, "")) for row in rows]
        if len(set(dates)) == len(dates) and all(re.fullmatch(r"\d{4}[-/]\d{2}(?:[-/]\d{2})?", d) for d in dates):
            return {"data_evidence_ref": record["evidence_id"],
                    "chart": {"type": "line", "x": period, "y": measure}}
    category = columns[0]
    measures = []
    for column in columns[1:]:
        values = [row.get(column) for row in rows if row.get(column) is not None]
        try:
            if values and all(Decimal(str(value)).is_finite() for value in values):
                measures.append(column)
        except (InvalidOperation, ValueError):
            continue
    # Never invent an analytical measure from the first numeric column, e.g.
    # order counts, identifiers or coverage diagnostics in a wide result.
    if len(columns) == 2 and len(rows) > 1 and len(measures) == 1:
        is_time = all(re.fullmatch(r"\d{4}[-/]\d{2}(?:[-/]\d{2})?", str(row.get(category, ""))) for row in rows)
        return {"data_evidence_ref": record["evidence_id"],
                "chart": {"type": "line" if is_time else "bar", "x": category, "y": measures[0]}}
    return {"table": {"columns": columns, "rows": rows, "max_rows": len(rows)}}


def sections(state: dict) -> list[dict]:
    """Group findings once per topic and retain each distinct evidence visualization."""
    evidence = available(state)
    valid_ids = set(evidence)
    output = []
    answer = state.get("current_answer")
    if answer and set(answer["evidence_refs"]) <= valid_ids:
        output.append({"title": "主要结论", "conclusion": answer["summary"],
                       "evidence_refs": answer["evidence_refs"]})
    for task_id, task in state["tasks"].items():
        records = [owner["result"] for owner in evidence.values() if owner["spec"]["task_id"] == task_id]
        if not records:
            continue
        completion = task.get("completion") or {}
        summary = (completion.get("summary") if not completion.get("unverified_evidence_refs")
                   and set(completion.get("evidence_refs", [])) <= valid_ids else "")
        facts = [part.strip() for part in re.split(r"(?<=[。！？；])\s*|\n+|(?=\d+\))", summary or "") if part.strip()]
        # Final business answers supersede interim observations and repair notes.
        for finding in ([] if facts else task.get("findings", [])):
            if not finding.get("evidence_refs") or not set(finding["evidence_refs"]) <= valid_ids:
                continue
            text = ("待验证解释：" if finding.get("kind") == "hypothesis" else "") + finding["text"]
            if text not in facts:
                facts.append(text)
        # Different periods/calibers can have identical columns or even values.
        # Preserve the evidence, grouping its presentation rather than merging it.
        chosen = [record for record in reversed(records) if record.get("columns")]
        if not chosen:
            continue
        # Prefer an interpretable chart as the main view. Wide tables do not
        # imply that their first numeric column is the requested metric.
        bindings = {b["evidence_id"]: b.get("fields", {}) for b in task.get("deliverable_bindings", [])}
        primary = next((record for record in chosen if _visual(record, bindings.get(record["evidence_id"])).get("chart")), chosen[0])
        refs = list(dict.fromkeys([record["evidence_id"] for record in records]
            + [ref for finding in task.get("findings", []) for ref in finding.get("evidence_refs", []) if ref in valid_ids]
            + [ref for ref in completion.get("evidence_refs", []) if ref in valid_ids]))
        supporting = [{"columns": record["columns"], "rows": record.get("preview_rows", []),
                       "max_rows": len(record.get("preview_rows", []))}
                      for record in chosen if record is not primary]
        preview_notes = [f"数据表仅展示前{len(record.get('preview_rows', []))}行，共{record.get('row_count')}行；完整结果见证据文件。"
                         for record in chosen if record.get("row_count", 0) > len(record.get("preview_rows", []))]
        output.append({"title": _title(task["spec"]),
            "conclusion": facts[0] if facts else "以下为已取得的有效数据；分析尚未全部完成。",
            "narrative": facts[1:] + list(dict.fromkeys(preview_notes))
                + ["尚未回答：" + q for q in completion.get("remaining_questions", [])],
            "evidence_refs": refs, "supporting_tables": supporting,
            "perspective_ids": task["spec"].get("perspective_ids", []),
            **_visual(primary, bindings.get(primary["evidence_id"]))})
    return output
