"""Shared report reference normalization and evidence structure checks (no I/O)."""

from __future__ import annotations

import copy
from typing import Any

EVIDENCE_FIELDS = ("sections", "kpis", "summary", "insights", "actions")
TEXT_FIELDS = ("summary", "insights", "actions")


def answered_goal_ids(spec: dict, goals: set[str], evidence_ids: set[str]) -> set[str]:
    """Count explicit synthesis/advice links only with actual text and valid evidence."""
    answered = set()
    for field in ("sections", "summary", "insights", "actions"):
        for item in spec.get(field, []) if isinstance(spec.get(field, []), list) else []:
            if not isinstance(item, dict):
                continue
            text = item.get("conclusion") if field == "sections" else item.get("text")
            refs, linked = item.get("evidence_refs", []), item.get("goal_ids", [])
            if (isinstance(text, str) and text.strip() and isinstance(refs, list)
                    and all(isinstance(ref, str) for ref in refs) and refs and set(refs) <= evidence_ids
                    and isinstance(linked, list) and all(isinstance(goal, str) for goal in linked)):
                answered.update(set(linked) & goals)
    return answered


def goal_coverage(state: dict, spec: dict, covered: set[str], unfinished: list[str]) -> dict:
    """Keep missing task evidence separate from optional report tracking links."""
    from .effort import required_goals

    unlinked = required_goals(state) - covered
    missing = {g for tid in unfinished for g in state["tasks"][tid]["spec"].get("goal_ids", [])}
    has_report = bool(spec.get("sections"))
    remaining = any((state.get(key) or {}).get("remaining_questions") for key in ("current_answer",))
    remaining = remaining or bool((state.get("core_review") or {}).get("answer", {}).get("remaining_questions"))
    return {"missing_goals": sorted(missing if has_report else unlinked),
            "unconfirmed_goals": sorted(unlinked - missing) if has_report else [],
            "has_gap": bool(unfinished or remaining or (unlinked and not has_report))}


def chart_evidence(section: dict, evidence: dict) -> tuple[str, list[str]]:
    """Shared binding rule used before rendering and while loading chart data."""
    chart = section.get("chart")
    if not isinstance(chart, dict) or "series" in chart or "baseOption" in chart:
        return "", []
    # 图表各字段的类型检查互不依赖：一次报全，避免逐字段返修。
    issues = []
    for field in ("x", "color", "split_by"):
        if chart.get(field) is not None and not isinstance(chart[field], str):
            issues.append(f"chart.{field}: expected=CSV列名字符串，actual_type={type(chart[field]).__name__}；不传数据数组")
    if chart.get("y") is not None and not (isinstance(chart["y"], str) or isinstance(chart["y"], list)
                                         and all(isinstance(column, str) for column in chart["y"])):
        issues.append("chart.y: expected=CSV列名或列名数组；不传数值或嵌套数组")
    view = chart.get("data_view") or {}
    if isinstance(view, dict):
        filters = view.get("filters", [])
        if not isinstance(filters, list) or any(not isinstance(f, dict) or not isinstance(f.get("field"), str)
                                               for f in filters):
            issues.append("chart.data_view.filters: expected=含field列名字符串的对象数组；仅修展示筛选，不重查数据")
        if isinstance(view.get("sort"), dict) and not isinstance(view["sort"].get("field"), str):
            issues.append("chart.data_view.sort.field: expected=CSV列名字符串；仅修展示排序")
    if issues:
        return "", issues
    needed = {chart.get("x"), *(chart.get("y") if isinstance(chart.get("y"), list) else [chart.get("y")])}
    needed.update([chart.get("color") or chart.get("split_by")])
    if isinstance(view, dict):
        needed.update(f["field"] for f in view.get("filters", []))
        if isinstance(view.get("sort"), dict):
            needed.add(view["sort"].get("field"))
    needed.discard(None)
    needed.discard("")
    refs = section.get("evidence_refs") or []
    primary = section.get("data_evidence_ref")
    if primary:
        if primary not in refs or primary not in evidence:
            return "", ["data_evidence_ref必须引用本章节有效证据"]
        columns = evidence[primary].get("columns")
        if columns is not None and not needed <= set(columns):
            return "", [f"chart: 图表列不在指定证据中：{sorted(needed - set(columns))}；"
                        f"data_evidence_ref={primary}，available_columns={columns}；仅修正图表列或数据绑定"]
        return primary, []
    candidates = [r for r in refs if r in evidence and needed <= set(evidence[r].get("columns") or [])]
    if len(candidates) == 1:
        return candidates[0], []
    return "", [f"chart: 图表证据无法唯一确定：required_columns={sorted(needed)}，matching_evidence={candidates}；"
                f"available_columns={ {r: evidence[r].get('columns', []) for r in refs if r in evidence} }；"
                "填写章节顶层data_evidence_ref并使用该证据实际列，不重新取数"]


def normalize_evidence_refs(spec: dict, manifest: dict) -> tuple[dict, list[dict], list[str]]:
    """Normalize only unique hyphen/underscore aliases; never upgrade stale evidence."""
    normalized = copy.deepcopy(spec)
    from .evidence import available

    usable = available(manifest)
    ids = {e["evidence_id"] for e in manifest.get("evidence") or []} | set(usable)
    aliases: dict[str, list[str]] = {}
    for eid in sorted(ids):
        aliases.setdefault(eid.replace("-", "_"), []).append(eid)
    changes, errors = [], []
    if not isinstance(normalized, dict):
        return {}, [], ["report_spec: expected=JSON对象；只修报告输入类型，不重新取数"]

    def canonical(ref: Any, path: str) -> Any:
        if not isinstance(ref, str) or ref in ids:
            return ref
        candidates = aliases.get(ref.replace("-", "_"), [])
        if len(candidates) == 1:
            changes.append({"path": path, "original": ref, "canonical": candidates[0]})
            return candidates[0]
        if len(candidates) > 1:
            errors.append(f"{path} 证据引用有歧义: {ref}，候选: {', '.join(candidates)}")
        return ref

    for field in EVIDENCE_FIELDS:
        items = normalized.get(field)
        if isinstance(items, dict):
            normalized[field] = items = [items]
            changes.append({"path": field, "original_type": "object", "canonical_type": "array"})
        if not isinstance(items, list):
            if items is not None:
                errors.append(f"{field}: expected=对象数组；保留文案并为每项填写evidence_refs")
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            prefix = f"{field}[{index}]"
            if "goal_ids" in item:
                if field == "kpis":
                    errors.append(f"{prefix}.goal_ids: KPI不声明综合目标覆盖；在实际回答的section/summary/insights/actions关联")
                    continue
                if isinstance(item["goal_ids"], str):
                    item["goal_ids"] = [item["goal_ids"]]
                    changes.append({"path": f"{prefix}.goal_ids", "original_type": "string", "canonical_type": "array"})
                goal_ids = item["goal_ids"]
                known_goals = {f"g{i+1}" for i in range(len((manifest.get("intent") or {}).get("goals", [])))}
                if not isinstance(goal_ids, list) or any(not isinstance(g, str) for g in goal_ids):
                    errors.append(f"{prefix}.goal_ids: expected=当前业务目标ID字符串数组")
                elif set(goal_ids) - known_goals:
                    errors.append(f"{prefix}.goal_ids: unknown={sorted(set(goal_ids) - known_goals)}")
            for key in ("evidence_refs", "perspective_ids"):
                if isinstance(item.get(key), str):
                    item[key] = [item[key]]
                    changes.append({"path": f"{prefix}.{key}", "original_type": "string", "canonical_type": "array"})
            if "perspective_ids" in item and (not isinstance(item["perspective_ids"], list)
                    or any(not isinstance(value, str) for value in item["perspective_ids"])):
                item.pop("perspective_ids")
                changes.append({"path": f"{prefix}.perspective_ids", "ignored": "invalid optional tracking labels"})
            if "evidence_refs" in item and (not isinstance(item["evidence_refs"], list)
                    or any(not isinstance(value, str) for value in item["evidence_refs"])):
                errors.append(f"{prefix}.evidence_refs: 必须为ID字符串数组；不能传对象或嵌套数组")
                continue
            chart = item.get("chart")
            if field == "sections" and isinstance(chart, dict) and "data_evidence_ref" in chart:
                nested = canonical(chart["data_evidence_ref"], f"{prefix}.chart.data_evidence_ref")
                primary = canonical(item.get("data_evidence_ref"), f"{prefix}.data_evidence_ref")
                if primary is not None and primary != nested:
                    errors.append(f"{prefix}.data_evidence_ref 与 chart.data_evidence_ref 冲突")
                else:
                    item["data_evidence_ref"] = nested
                    chart.pop("data_evidence_ref")
                    changes.append({"path": f"{prefix}.chart.data_evidence_ref",
                                    "original": nested, "canonical": nested,
                                    "target_path": f"{prefix}.data_evidence_ref"})
            refs = item.get("evidence_refs")
            if isinstance(refs, list):
                item["evidence_refs"] = [canonical(ref, f"{prefix}.evidence_refs[{i}]") for i, ref in enumerate(refs)]
            if "data_evidence_ref" in item:
                item["data_evidence_ref"] = canonical(item["data_evidence_ref"], f"{prefix}.data_evidence_ref")
                if not isinstance(item["data_evidence_ref"], str):
                    errors.append(f"{prefix}.data_evidence_ref: expected=单个证据ID字符串；从本项evidence_refs选择")
                    continue
            facts = item.get("numeric_facts")
            if isinstance(facts, dict):
                for name, fact in facts.items():
                    inputs = fact.get("inputs") if isinstance(fact, dict) else None
                    for key, binding in inputs.items() if isinstance(inputs, dict) else []:
                        if isinstance(binding, dict) and "evidence_ref" in binding:
                            binding["evidence_ref"] = canonical(binding["evidence_ref"],
                                f"{prefix}.numeric_facts.{name}.inputs.{key}.evidence_ref")
            if field == "sections":
                # Only a unique task-owned perspective is structurally inferable.
                # Use direct refs only — lineage expansion brings in ancestor
                # evidence from other perspectives, making candidates ambiguous.
                if not item.get("perspective_ids"):
                    candidates = {pid for ref in set(item.get("evidence_refs", [])) if ref in usable
                                  for pid in usable[ref]["spec"].get("perspective_ids", [])
                                  if pid in (manifest.get("perspectives") or {})}
                    if len(candidates) == 1:
                        item["perspective_ids"] = sorted(candidates)
                        changes.append({"path": f"{prefix}.perspective_ids", "original": [],
                                        "canonical": sorted(candidates)})
                if item.get("chart") and not item.get("data_evidence_ref"):
                    primary, issues = chart_evidence(item, {eid: owner["result"] for eid, owner in usable.items()})
                    if primary and not issues:
                        item["data_evidence_ref"] = primary
                        changes.append({"path": f"{prefix}.data_evidence_ref", "original": None, "canonical": primary})
    # Source limitations are service facts, not prose the author must recopy.
    limitations = normalized.get("limitations") or []
    if not isinstance(limitations, (str, list)):
        errors.append("limitations: expected=字符串或字符串数组；仅修此字段，不重新取数")
        limitations = []
    limitations = [limitations] if isinstance(limitations, str) else list(limitations)
    if any(not isinstance(item, str) for item in limitations):
        errors.append("limitations: 每项必须为字符串；不要传对象或嵌套数组")
        limitations = [item for item in limitations if isinstance(item, str)]
    for field in EVIDENCE_FIELDS:
        for item in normalized.get(field, []) if isinstance(normalized.get(field, []), list) else []:
            if isinstance(item, dict):
                refs = item.get("evidence_refs", [])
                for ref in refs if isinstance(refs, list) else []:
                    if isinstance(ref, str) and ref in usable:
                        limitations.extend(usable[ref]["result"].get("limitations", []))
    if limitations:
        normalized["limitations"] = list(dict.fromkeys(limitations))
    if changes:
        prior = normalized.get("reference_normalizations")
        normalized["reference_normalizations"] = (prior if isinstance(prior, list) else []) + changes
    return normalized, changes, errors


def evidence_structure_errors(spec: dict, example_id: str = "实际可用ID", *, state: dict | None = None) -> list[str]:
    """Validate evidence structure before any normalization that could discard items."""
    errors = []
    for field in EVIDENCE_FIELDS:
        items = spec.get(field, [])
        if not isinstance(items, list):
            errors.append(f"{field} 必须是数组")
            continue
        example = (
            '{"text": "...", '
            if field in TEXT_FIELDS
            else '{"title": "...", "conclusion": "...", '
            if field == "sections"
            else '{"label": "...", '
        )
        example += f'"evidence_refs": ["{example_id}"]}}'
        for index, item in enumerate(items):
            prefix = f"{field}[{index}]"
            if isinstance(item, dict) and state is not None:
                from .report_recovery import authorized_item

                if field == "sections" and authorized_item(item, state):
                    continue
            if not isinstance(item, dict):
                errors.append(f"{prefix} 必须是含 evidence_refs 的对象；正确形状: {example}")
                continue
            refs = item.get("evidence_refs")
            if (
                not isinstance(refs, list)
                or not refs
                or any(not isinstance(ref, str) or not ref.strip() for ref in refs)
            ):
                errors.append(f"{prefix} 缺少合法 evidence_refs；正确形状: {example}")
            if field in TEXT_FIELDS and (not isinstance(item.get("text"), str) or not item["text"].strip()):
                errors.append(f"{prefix} 缺少 text（必须是非空字符串）；正确形状: {example}")
            if "data_evidence_ref" in item and (
                not isinstance(item["data_evidence_ref"], str)
                or not isinstance(refs, list)
                or item["data_evidence_ref"] not in refs
            ):
                errors.append(f"{prefix}.data_evidence_ref 必须是 evidence_refs 之一")
    return errors
