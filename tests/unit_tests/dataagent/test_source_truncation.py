# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Partial source inputs require disclosure even when aggregate output is complete."""
import pytest

from dataswarm.knowledge.engine.analysis.report_validation import report_gate
from dataswarm.knowledge.engine.analysis.result_check import run_result_checks


@pytest.mark.parametrize("kind", ["sample", "materialize"])
def test_partial_source_requires_report_disclosure(kind):
    attempt = {"row_count": 1, "truncated": False, f"{kind}_truncated": ["orders"],
               "sample_truncated_keys": {"orders": 5000}, "sample_limit": 5000, "materialize_limit": 1000}
    checks = run_result_checks(attempt)["checks"]
    assert next(c for c in checks if c["name"] == "truncated")["status"] == "pass"
    assert next(c for c in checks if c["name"] == f"source_{kind}_truncated")["status"] == "unknown"
    limitation = f"{kind}_truncated"
    result = {"evidence_id": "ev1", "quality": "qualified", "checks": checks, "limitations": [limitation]}
    state = {"analysis_id": "a", "intent": {"goals": ["total"]}, "evidence": [result],
             "tasks": {"one": {"status": "qualified", "result": result,
                       "spec": {"task_id": "one", "goal_ids": ["g1"], "required": True}}}}
    spec = {"analysis_id": "a", "sections": [{"evidence_refs": ["ev1"]}]}
    from dataswarm.knowledge.engine.analysis.report_contract import normalize_evidence_refs

    normalized, _, errors = normalize_evidence_refs(spec, state)
    assert not errors and normalized["limitations"] == [limitation]
    assert report_gate(spec, state)["ok"]
    spec["limitations"] = [limitation]
    assert report_gate(spec, state)["ok"]
