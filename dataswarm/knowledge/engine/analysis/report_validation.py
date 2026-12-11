# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evidence checks for the task service's native report snapshot."""
from __future__ import annotations

from pathlib import Path

from .report_contract import (EVIDENCE_FIELDS, evidence_structure_errors, normalize_evidence_refs, chart_evidence,
                              answered_goal_ids, goal_coverage)
from .evidence import available, lineage_refs, results, usable as evidence_usable, version_issues, replaced
from . import effort


def minimum_charts(spec: dict, state: dict) -> int:
    """Require a visual except when recovery left only server-approved drafts."""
    from .report_recovery import authorized_item

    sections = spec.get("sections")
    if not isinstance(sections, list):
        return 0  # 结构错误由结构校验先报，缺图检查不叠加噪音
    return 0 if sections and all(isinstance(item, dict) and authorized_item(item, state)
                                 for item in sections) else 1


def chart_requirement_errors(spec: dict, state: dict) -> list[str]:
    """Check report presentation independently of individual evidence checks."""
    sections = spec.get("sections")
    if not isinstance(sections, list):
        return []
    if minimum_charts(spec, state) and not any(isinstance(item, dict) and item.get("chart") for item in sections):
        return ["分析报告至少需要1张支撑核心判断的图表；加载dw-report，使用已有有效证据补充图表，不重新取数。"]
    return []


def report_gate(spec: dict, state: dict, *, verify_versions: bool = False,
                evidence_root: Path | None = None) -> dict:
    spec, normalized_refs, errors = normalize_evidence_refs(spec, state)
    warnings = []
    # 类型归一与引用一致性互不依赖：一次返回全部结构错误，避免逐层暴露耗尽修订配额。
    errors.extend(error for error in evidence_structure_errors(spec, state=state) if error not in errors)
    # 身份检查只比较字符串，与结构校验互不依赖，一并返回。
    if spec.get("analysis_id") != state.get("analysis_id"):
        errors.append(f"analysis_id: 报告与分析身份不一致；expected={state.get('analysis_id')}，"
                      f"actual={spec.get('analysis_id')}；使用当前分析身份，不改证据")
    if errors:
        return {"ok": False, "errors": errors, "warnings": [], "status": "partial", "missing_required": [],
                "evidence_count": 0, "normalized_refs": normalized_refs,
                "available_evidence": sorted(available(state)), "coverage": {"required": 0, "covered": 0},
                "perspectives": {"items": [], "required": 0, "answered": 0, "missing_required": []}}
    usable = available(state)
    cited = {ref for field in EVIDENCE_FIELDS for item in spec.get(field, [])
             for ref in item.get("evidence_refs", [])}
    if verify_versions and state.get("workspace_id"):
        for eid, task in list(usable.items()):
            issues = version_issues(task["result"], state["workspace_id"])
            if issues:
                usable.pop(eid, None)
                if eid in cited:
                    errors.extend(issues)
    for index, section in enumerate(spec.get("sections") or []):
        if not isinstance(section, dict) or not section.get("chart"):
            continue
        _, issues = chart_evidence(section, {eid: task["result"] for eid, task in usable.items()})
        errors.extend(f"sections[{index}]: {issue}" for issue in issues)
    from .report_numbers import check_numbers

    numeric_check = check_numbers(spec, state, evidence_root)
    errors.extend(numeric_check["errors"])
    valid_state = {**state, "tasks": {key: {**task, "results": [entry["result"] for entry in usable.values()
        if entry["spec"]["task_id"] == key], "result": {}} for key, task in state["tasks"].items()}}
    refs = set()
    for field in EVIDENCE_FIELDS:
        for index, item in enumerate(spec.get(field, []) if isinstance(spec.get(field, []), list) else []):
            if not isinstance(item, dict):
                continue
            for ref in item.get("evidence_refs", []):
                if isinstance(ref, str):
                    refs.add(ref)
                    if ref not in usable:
                        owners = [key for key, t in state["tasks"].items()
                                  if any(r.get("evidence_id") == ref for r in results(t))]
                        states = [state["tasks"][key]["status"] for key in owners]
                        errors.append(f"{field}[{index}].evidence_refs: 证据不可用：{ref}；任务状态：{states}；"
                                      f"available={sorted(usable)}；仅替换为实际支撑此结论的有效引用，不能猜造ID")
            if item.get("causal_language") == "causal":
                errors.append(f"{field}[{index}].causal_language: 当前取数证据不能证明因果关系；"
                              "若为驱动假设改为driver_hypothesis并相应修正文案，不要求为措辞新增取数")
            if item.get("causal_language") == "driver_hypothesis" and not item.get("alternative_checked"):
                warnings.append("驱动解释尚未排除替代解释，应作为待验证假设披露")
    coverage_refs = lineage_refs(refs, usable)
    covered = {usable[r]["spec"]["task_id"] for r in coverage_refs if r in usable
               and usable[r]["spec"]["task_id"] in state["tasks"]}
    from .planning_stage import gap_resolved

    cited_state = {**state, "tasks": {key: task if key in covered else {**task, "status": "planned"}
                                     for key, task in state["tasks"].items()}}
    required = {key for key, task in state["tasks"].items() if effort.required(state, task["spec"])
                and not replaced(state, key) and not gap_resolved(cited_state, key)}
    missing = sorted(required - {key for key in covered if evidence_usable(valid_state["tasks"][key])})
    goals = effort.required_goals(state)
    covered_goals = {g for r in coverage_refs if r in usable for g in usable[r]["spec"]["goal_ids"]}
    # Synthesis/advice can be answered directly in the report using existing
    # evidence. An explicit goal link never substitutes for a failed fetch.
    covered_goals.update(answered_goal_ids(spec, goals, set(usable)))
    if missing:
        warnings.append("部分必要任务尚未完整完成，本报告仅交付已取得的有效证据。")
    from .report_recovery import authorized_item

    unverified = [item for item in spec.get("sections", []) if authorized_item(item, state)]
    if (not refs and not unverified) or not spec.get("sections"):
        errors.append("报告需要实际证据与章节")
    from .perspectives import coverage

    breadth = coverage(valid_state, spec.get("sections") if isinstance(spec.get("sections"), list) else [])
    covered_goals.update(g for view in breadth["items"] if view["status"] == "answered" for g in view["goal_ids"])
    goal_state = goal_coverage(state, spec, covered_goals, missing)
    if goal_state["unconfirmed_goals"]:
        warnings.append("部分目标的报告关联未确认；此追踪信息不表示存在新的取数缺口。")
    for index, section in enumerate(spec.get("sections", []) if isinstance(spec.get("sections"), list) else []):
        if isinstance(section, dict) and set(section.get("perspective_ids") or []) - set(state.get("perspectives") or {}):
            warnings.append("部分章节的问题关联无法确认，未计入已确认的覆盖范围。")
    if breadth["missing_required"]:
        for view in breadth["items"]:
            if view["perspective_id"] not in breadth["missing_required"]:
                continue
            indexes = [i for i, section in enumerate(spec.get("sections", []))
                       if isinstance(section, dict) and set(section.get("evidence_refs") or []) & set(view["evidence_refs"])
                       and not section.get("perspective_ids")]
            if indexes:
                warnings.append(f"章节与分析问题的关联未确认：{view['question']}。此提示不代表存在新的数据缺口。")
            else:
                warnings.append(f"尚未确认报告是否覆盖分析问题：{view['question']}。")
    packs = (state.get("context") or {}).get("packs", {})
    metric_keys = {key for ref in refs & usable.keys() for field in ("selected_metrics", "reference_metrics")
                   for key in usable[ref]["spec"].get(field, [])}
    metric_keys.update(key for ref in refs & usable.keys() for key in usable[ref]["result"].get("selected_metrics", []))
    units = {str(m.get("unit") or (m.get("definition") or {}).get("unit") or "")
             for m in packs.get("metrics_selected", []) + packs.get("metrics_candidates", [])
             if m.get("metric_key") in metric_keys}
    import json
    import re

    prose = json.dumps({key: spec.get(key) for key in ("title", "summary", "sections", "kpis")}, ensure_ascii=False)
    if "USD" in units and not units & {"CNY", "RMB", "人民币", "元"} and (any(marker in prose for marker in ("人民币", "CNY", "RMB")) or
                           re.search(r"\d[\d,.]*\s*(?:亿|万|千|百)?\s*元", prose)):
        errors.append("已发布金额单位为USD，报告不可改写为元或人民币；请按定义标注USD")
    if units & {"CNY", "RMB", "人民币", "元"} and "USD" not in units and any(
            marker in prose for marker in ("美元", "USD", "US$")):
        errors.append("已发布金额单位为人民币，报告不可改写为美元")
    # Source limitations are inserted by normalization. Requiring the author
    # to repeat service-owned facts only creates another model round.
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "numeric_check": numeric_check,
            "status": "partial" if spec.get("status") == "partial" or goal_state["has_gap"] or unverified else "completed",
            "missing_goals": goal_state["missing_goals"], "unconfirmed_goals": goal_state["unconfirmed_goals"],
            "missing_required": missing, "evidence_count": len(refs), "normalized_refs": normalized_refs,
            "available_evidence": sorted(usable) if errors else [],
            "coverage": {"required": len(required), "covered": len(required) - len(missing)}, "perspectives": breadth}
