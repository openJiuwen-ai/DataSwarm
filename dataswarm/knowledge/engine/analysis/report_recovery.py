"""Bound report reference repair and preserve explicitly unverified parts for delivery."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re

from . import budget_service, task_store
from .evidence import available
from .report_contract import EVIDENCE_FIELDS

MAX_REVISIONS = 2


def item_hash(item: dict) -> str:
    """Bind an unverified display item to a server-approved recovery record."""
    return hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def authorized_item(item: dict, state: dict) -> bool:
    """A model-supplied confidence flag alone can never bypass evidence validation."""
    recovery = state.get("report_recovery") or (state.get("report") or {}).get("recovery") or {}
    return (
        item.get("evidence_status") == "unverified"
        and recovery.get("exhausted") is True
        and item_hash(item) in recovery.get("unverified_item_hashes", [])
    )


def _unverified(item: dict, path: str, errors: list[str]) -> dict:
    note = "证据关联或数字核验经两轮修订仍未完成；本节置信依据不足，以下仅为待核验草稿，不作为已证实结论。"
    prose = [str(item[key]) for key in ("text", "conclusion", "value") if item.get(key) is not None]
    paragraphs = item.get("narrative") or []
    prose.extend([paragraphs] if isinstance(paragraphs, str) else [str(p) for p in paragraphs])

    # Unresolved numeric placeholders are draft content, never HTML template slots.
    def draft(text: str) -> str:
        return re.sub(r"\{\{([A-Za-z][A-Za-z0-9_]*)\}\}", r"待核验数值（\1）", text)

    prose = [draft(text) for text in prose]
    return {
        "title": "待核验：" + draft(str(item.get("title") or item.get("label") or path)),
        "conclusion": note,
        "narrative": ["未核验草稿：" + "；".join(prose), "核验缺口：" + draft("；".join(errors))],
        "evidence_refs": [],
        "evidence_status": "unverified",
    }


def prepare(analysis_id: str, spec: dict) -> dict:
    """Allow two model revisions, then quarantine unresolved items instead of blocking the report."""
    from .report_validation import chart_requirement_errors, report_gate
    from .report_contract import normalize_evidence_refs

    state = task_store.get(analysis_id)
    if not isinstance(spec, dict):
        raise ValueError("report_spec必须为JSON对象")
    value = deepcopy(spec)
    if value.get("analysis_id", analysis_id) != analysis_id:
        raise PermissionError("报告不属于当前分析")
    value["analysis_id"] = analysis_id
    value, _, errors = normalize_evidence_refs(value, state)
    records = available(state)
    # An existing, explicit primary reference is sufficient to restore its
    # missing list. Never infer prose support merely because one CSV exists.
    for field in EVIDENCE_FIELDS:
        for item in value.get(field, []) if isinstance(value.get(field, []), list) else []:
            if not isinstance(item, dict) or item.get("evidence_refs"):
                continue
            primary = item.get("data_evidence_ref")
            if isinstance(primary, str) and primary in records:
                item["evidence_refs"] = [primary]
            elif isinstance(item.get("chart"), dict):
                from .report_contract import chart_evidence

                candidate, issues = chart_evidence(
                    {**item, "evidence_refs": list(records)}, {key: owner["result"] for key, owner in records.items()}
                )
                if candidate and not issues:
                    item.update(evidence_refs=[candidate], data_evidence_ref=candidate)
    gate = report_gate(value, state, verify_versions=True)
    presentation_errors = chart_requirement_errors(value, state)
    errors = list(dict.fromkeys(errors + gate["errors"]))
    if not errors:
        if presentation_errors:
            return {
                "ok": False,
                "reason": "report_chart_required",
                "errors": presentation_errors,
                "next_action": presentation_errors[0],
            }
        return {"ok": True, "spec": value, "gate": gate}
    # 缺图属于独立的呈现检查：与证据/关联错误一次返回，避免多耗一轮修订。
    errors = list(dict.fromkeys(errors + presentation_errors))
    if any(
        any(marker in error for marker in ("已撤销", "版本", "因果关系", "单位", "不可改写", "身份不一致"))
        for error in errors
    ):
        return {
            "ok": False,
            "reason": "report_validation",
            "errors": errors,
            "next_action": "先处理证据有效性、口径或权限问题；不能将其作为普通漏填ID自动降级。",
        }

    with task_store.mutate(analysis_id) as current:
        recovery = current.setdefault("report_recovery", {"failed_submissions": 0})
        recovery["failed_submissions"] += 1
        recovery.update(max_revisions=MAX_REVISIONS, last_errors=errors)
        count = recovery["failed_submissions"]
        budget_service.event(current, "delivery", "report_revision_requested", failures=count, errors=errors)
    if count <= MAX_REVISIONS:
        from .handoff import question_anchor

        return {
            "ok": False,
            "reason": "report_validation",
            "errors": errors,
            "available_evidence": sorted(records),
            "question_anchor": question_anchor(state),
            "revision": count,
            "max_revisions": MAX_REVISIONS,
            "next_action": f"对照 question_anchor 与各任务验收修订报告；仅修正报告关联、数字绑定/公式或补充呈现缺口，"
                           f"不重新取数；最多两轮修订，当前第{count}轮。到限后生成报告并标明待核验部分。",
        }

    # Validate each item's evidence/shape with the same policy as normal
    # rendering. Quarantine complete items so unsupported KPIs or chart data
    # are never presented as verified facts.
    unverified = []
    for field in EVIDENCE_FIELDS:
        kept = []
        items = value.get(field, [])
        for index, item in enumerate(items if isinstance(items, list) else [items]):
            item = item if isinstance(item, dict) else {"text": str(item)}
            probe = {"analysis_id": analysis_id, "sections": [item] if field == "sections" else [], field: [item]}
            checked = report_gate(probe, state, verify_versions=True)
            relevant = [e for e in checked["errors"] if e != "报告需要实际证据与章节"]
            if not relevant and item.get("evidence_refs"):
                kept.append(item)
            else:
                unverified.append(_unverified(item, f"{field}[{index}]", relevant or errors))
        value[field] = kept
    value["sections"] = value.get("sections", []) + unverified
    if not value["sections"]:
        unverified = [_unverified({}, "报告", errors)]
        value["sections"] = unverified
    # Remove optional malformed tracking fields; they cannot answer goals.
    for section in unverified:
        section.pop("goal_ids", None)
    value.update(status="partial", shape="analysis")
    value.setdefault("title", "分析报告（含待核验内容）")
    limits = value.get("limitations") or []
    value["limitations"] = ([limits] if isinstance(limits, str) else list(limits)) + [
        "报告部分内容经两轮关联或数字修订仍待核验，已逐节标记；未核验内容不代表数据事实。"
    ]
    recovery = {
        "failed_submissions": count,
        "max_revisions": MAX_REVISIONS,
        "exhausted": True,
        "last_errors": errors,
        "unverified_item_hashes": [item_hash(i) for i in unverified],
    }
    with task_store.mutate(analysis_id) as current:
        current["report_recovery"] = recovery
        budget_service.event(current, "delivery", "report_partial_recovery", **recovery)
    gate = report_gate(value, task_store.get(analysis_id), verify_versions=True)
    if not gate["ok"]:
        # Errors outside reference/shape recovery, e.g. wrong currency or
        # ownership, retain their normal enforcement.
        return {
            "ok": False,
            "reason": "report_validation",
            "errors": gate["errors"],
            "next_action": "修正剩余数据或权限问题；待核验章节已保留。",
        }
    presentation_errors = chart_requirement_errors(value, task_store.get(analysis_id))
    if presentation_errors:
        return {
            "ok": False,
            "reason": "report_chart_required",
            "errors": presentation_errors,
            "next_action": presentation_errors[0],
        }
    return {"ok": True, "spec": value, "gate": gate, "recovery": recovery}
