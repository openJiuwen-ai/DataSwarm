"""Read-only analysis coverage; a query result does not itself answer a question."""
from __future__ import annotations

from .evidence import available, lineage_refs
from .effort import required


def coverage(state: dict, sections: list[dict] | None = None) -> dict:
    from .report_contract import normalize_evidence_refs

    sections = normalize_evidence_refs({"sections": sections or []}, state)[0]["sections"]
    views = state.get("perspectives") or {}
    usable = available(state)
    items = []
    for pid, view in views.items():
        assigned = any(pid in task["spec"].get("perspective_ids", []) for task in state["tasks"].values())
        # A synthesis has no separate fetch. Its explicit report citations bind
        # existing evidence; assigned fetch perspectives retain their own scope.
        evidence = [eid for eid, task in usable.items()
                    if not assigned or pid in task["spec"].get("perspective_ids", [])]
        answered = [i for i, section in enumerate(sections or [])
                    if isinstance(section, dict) and pid in section.get("perspective_ids", [])
                    and isinstance(section.get("conclusion"), str) and section["conclusion"].strip()
                    and lineage_refs(set(section.get("evidence_refs") or []), usable) & set(evidence)]
        items.append({**view, "required": required(state, view), "evidence_refs": evidence, "section_indexes": answered,
                      "status": "answered" if answered else "evidence_ready" if evidence else "missing_evidence"})
    return {"items": items, "required": sum(v["required"] for v in items),
            "answered": sum(v["required"] and v["status"] == "answered" for v in items),
            "missing_required": [v["perspective_id"] for v in items if v["required"] and v["status"] != "answered"]}
