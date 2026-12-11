# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluate declared output properties on verified evidence, never generated code."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from .contracts import FetchAction, TaskSpec


def evaluate(state: dict, task: dict, action: FetchAction) -> dict:
    """Return deterministic checks; semantic field meanings still need parent review."""
    from .result_tools import load_inputs

    spec = TaskSpec.model_validate(task["spec"])
    if not spec.required_outputs:
        return {"status": "not_configured", "checks": [], "semantic_review_required": True}
    expected = {item.output_id: item for item in spec.required_outputs}
    bindings = {}
    checks = []
    for binding in action.deliverable_bindings:
        if binding.output_id not in expected or binding.output_id in bindings:
            checks.append({"output_id": binding.output_id, "status": "fail", "category": "binding",
                           "detail": f"deliverable_bindings.output_id={binding.output_id}: unknown or duplicate output binding；"
                                     f"expected_unique_outputs={sorted(expected)}；每个产物仅绑定一次"})
        bindings[binding.output_id] = binding
    inputs = {}
    for output_id, binding in bindings.items():
        try:
            if binding.evidence_id not in action.evidence_refs:
                raise ValueError(f"deliverable_bindings[{output_id}].evidence_id={binding.evidence_id}: "
                                 "output evidence must be cited by completion；仅在complete_task.evidence_refs补引用")
            item = load_inputs(state, None, [binding.evidence_id])[0]
            if not set(binding.fields.values()) <= set(item["record"]["columns"]):
                checks.append({"output_id": output_id, "status": "fail", "category": "binding",
                               "detail": "bound columns are absent from evidence; available="
                                         + str(item["record"]["columns"])})
                continue
            inputs[output_id] = item
        except (ValueError, OSError) as exc:
            checks.append({"output_id": output_id, "status": "fail", "category": "evidence", "detail": str(exc)})

    def values(output_id: str, field: str) -> list:
        column = bindings[output_id].fields[field]
        return [row[column] for row in inputs[output_id]["rows"]]

    for output_id, required in expected.items():
        if output_id not in inputs:
            checks.append({"output_id": output_id, "status": "fail", "category": "binding" if output_id not in bindings else "evidence",
                               "detail": f"deliverable_bindings[{output_id}]: required output missing or unavailable；"
                                         f"已提交output_id={sorted(bindings)}；已有产物只补绑定，不重新取数"})
            continue
        for check in required.checks:
            roles = check.fields if check.kind == "unique" and check.fields else ([check.field] if check.field else [])
            missing = set(roles) - bindings[output_id].fields.keys()
            if missing:
                checks.append({"output_id": output_id, "kind": check.kind, "status": "fail", "category": "binding",
                               "detail": "missing logical roles: " + ", ".join(sorted(missing)),
                               "evidence_id": bindings[output_id].evidence_id})
                continue
            observed = {}
            try:
                data = values(output_id, check.field) if check.field and not check.fields else []
                if check.kind == "nonempty":
                    passed = bool(inputs[output_id]["rows"])
                    observed = {"expected_min_rows": 1, "actual_rows": len(inputs[output_id]["rows"])}
                elif check.kind == "coverage":
                    actual_values = {str(v) for v in data}
                    missing_values = sorted(set(check.values) - actual_values)
                    passed = not missing_values
                    observed = {"expected_values": check.values, "missing_values": missing_values,
                                "actual_values_sample": sorted(actual_values)[:20]}
                elif check.kind == "unique":
                    if check.fields:
                        data = list(zip(*(values(output_id, role) for role in check.fields)))
                    passed = len(data) == len(set(data))
                    observed = {"expected": "unique", "actual_rows": len(data), "unique_values": len(set(data)),
                                "logical_fields": check.fields or [check.field]}
                elif check.kind == "ordered":
                    try:
                        numbers = [Decimal(str(v)) for v in data]
                        passed = all(v.is_finite() for v in numbers) and numbers == sorted(numbers, reverse=check.descending)
                    except InvalidOperation:
                        labels = [str(v) for v in data]
                        passed = labels == sorted(labels, reverse=check.descending)
                    observed = {"expected_order": "descending" if check.descending else "ascending",
                                "actual_sample": data[:10]}
                else:
                    numbers = [Decimal(str(v)) for v in data]
                    target = [Decimal(str(v)) for v in values(check.target_output, check.target_field)]
                    passed = bool(target) and all(v.is_finite() for v in numbers + target) and abs(
                        sum(numbers, Decimal(0)) - sum(target, Decimal(0))) <= Decimal(str(check.tolerance))
                    observed = {"actual_sum": str(sum(numbers, Decimal(0))), "target_output": check.target_output,
                                "target_field": check.target_field, "target_sum": str(sum(target, Decimal(0))),
                                "difference": str(sum(numbers, Decimal(0)) - sum(target, Decimal(0))),
                                "tolerance": check.tolerance}
                detail = "property satisfied" if passed else f"required property not satisfied: {observed}"
            except (KeyError, ValueError, TypeError, InvalidOperation) as exc:
                passed = False
                detail = (f"required_outputs[{output_id}].checks.{check.kind}: "
                          f"missing binding, nonnumeric value or unavailable comparison output ({type(exc).__name__})；"
                          f"field={check.field}, target_output={check.target_output}, target_field={check.target_field}；"
                          f"available_bindings={ {key: value.fields for key, value in bindings.items()} }")
            # Row order is presentation quality, not missing business evidence.
            status = "pass" if passed else "warning" if check.kind == "ordered" else "fail"
            checks.append({"output_id": output_id, "kind": check.kind, "status": status,
                           "category": "property", "detail": detail,
                           "observed": observed,
                           "evidence_id": bindings[output_id].evidence_id})
    return {"status": "failed" if any(c["status"] == "fail" for c in checks) else "passed",
            "checks": checks, "semantic_review_required": True}
