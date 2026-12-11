"""Report arithmetic is checked against real evidence, without another model call."""

from contextlib import contextmanager
from copy import deepcopy
import hashlib

import pytest

from dataswarm.knowledge.engine.analysis import report_recovery, task_store
from dataswarm.knowledge.engine.analysis.report_numbers import check_numbers, fill_numbers
from dataswarm.knowledge.engine.analysis.report_validation import report_gate


@pytest.fixture()
def numeric_state(tmp_path, monkeypatch):
    monkeypatch.setattr("dataswarm.knowledge.engine.common.paths.get_user_workspace_dir", lambda: str(tmp_path))
    folder = tmp_path / "artifact" / "analysis" / "a"
    folder.mkdir(parents=True)
    csv = folder / "result.csv"
    csv.write_text("scope,orders,excess,total\neffective,4274,202640.94,340509.68\nall,4333,0,0\n", encoding="utf-8")
    result = {
        "evidence_id": "ev-total",
        "quality": "usable",
        "artifact": str(csv),
        "artifact_hash": hashlib.sha256(csv.read_bytes()).hexdigest(),
        "data_scope": {"complete": True},
    }
    return {
        "analysis_id": "a",
        "intent": {"goals": ["total"]},
        "events": [],
        "tasks": {"t": {"status": "succeeded", "spec": {"task_id": "t", "goal_ids": ["g1"]}, "result": result}},
    }


def bound_spec():
    return {
        "analysis_id": "a",
        "title": "Report",
        "sections": [
            {
                "title": "Contribution",
                "conclusion": "占比为{{share}}，有效订单{{orders}}笔。",
                "evidence_refs": ["ev-total"],
                "numeric_facts": {
                    "share": {
                        "inputs": {
                            "part": {"column": "excess", "row": {"scope": "effective"}},
                            "whole": {"column": "total", "row": {"scope": "effective"}},
                        },
                        "expression": "part / whole",
                        "format": "percent",
                        "digits": 1,
                    },
                    "orders": {
                        "inputs": {"n": {"column": "orders", "row": {"scope": "effective"}}},
                        "expression": "n",
                        "digits": 0,
                    },
                },
            }
        ],
    }


def test_report_numbers_are_computed_and_inserted_from_matching_scope(numeric_state):
    spec = bound_spec()
    before = deepcopy(spec)
    gate = report_gate(spec, numeric_state)
    assert gate["ok"], gate["errors"]
    filled = fill_numbers(spec, gate["numeric_check"])
    assert filled["sections"][0]["conclusion"] == "占比为59.5%，有效订单4274笔。"
    assert spec == before
    # Rechecking a saved, filled report is stable.
    assert report_gate(filled, numeric_state)["ok"]


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("part / (whole - whole)", "分母为零"),
        ("__import__('os').getcwd()", "只允许"),
        ("part ** 2", "只允许"),
        ("missing / whole", "只允许"),
        ("(", "语法"),
    ],
)
def test_invalid_calculations_return_actionable_errors(numeric_state, expression, message):
    spec = bound_spec()
    spec["sections"][0]["numeric_facts"]["share"]["expression"] = expression
    gate = report_gate(spec, numeric_state)
    assert not gate["ok"] and any(message in error for error in gate["errors"])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"row": None}, "多行"),
        ({"row": {"scope": "missing"}}, "没有匹配"),
        ({"row": -1}, "行号"),
        ({"row": {"unknown": "x"}}, "筛选列"),
        ({"column": "unknown"}, "列不存在"),
        ({"evidence_ref": "other"}, "有效证据"),
    ],
)
def test_ambiguous_or_wrong_cell_selection_is_not_guessed(numeric_state, change, message):
    spec = bound_spec()
    spec["sections"][0]["numeric_facts"]["orders"]["inputs"]["n"].update(change)
    errors = check_numbers(spec, numeric_state)["errors"]
    assert any(message in error for error in errors)


def test_explicit_sum_and_rounded_value_verification(numeric_state):
    spec = bound_spec()
    orders = spec["sections"][0]["numeric_facts"]["orders"]
    orders["inputs"]["n"] = {"column": "orders", "aggregate": "sum"}
    orders["value"] = 8607
    assert check_numbers(spec, numeric_state)["values"]["sections[0]"]["orders"] == "8607"
    orders["value"] = 4333
    assert any("计算不符" in error for error in check_numbers(spec, numeric_state)["errors"])


def test_false_percentage_is_rejected_and_unbound_template_is_not_delivered(numeric_state):
    spec = bound_spec()
    spec["sections"][0]["numeric_facts"]["share"]["value"] = 86.1
    spec["sections"][0]["conclusion"] += "{{unknown}}"
    errors = check_numbers(spec, numeric_state)["errors"]
    assert any("计算不符" in error for error in errors)
    assert any("占位符缺少绑定" in error for error in errors)


def test_unknown_or_sample_scope_cannot_supply_complete_denominator(numeric_state):
    spec = bound_spec()
    spec["sections"][0]["numeric_facts"]["share"]["inputs"]["whole"] = {"column": "excess", "aggregate": "sum"}
    numeric_state["tasks"]["t"]["result"]["data_scope"] = {"complete": False}
    assert any("完整性" in error for error in check_numbers(spec, numeric_state)["errors"])


@pytest.mark.parametrize("value", ["", "NaN", "Infinity", "missing"])
def test_null_or_nonfinite_input_is_not_a_fact(numeric_state, value):
    record = numeric_state["tasks"]["t"]["result"]
    from pathlib import Path

    csv = Path(record["artifact"])
    csv.write_text(f"scope,orders,excess,total\neffective,{value},1,2\n", encoding="utf-8")
    record["artifact_hash"] = hashlib.sha256(csv.read_bytes()).hexdigest()
    assert check_numbers(bound_spec(), numeric_state)["errors"]


def test_hash_or_ownership_violation_cannot_be_downgraded(numeric_state, tmp_path):
    record = numeric_state["tasks"]["t"]["result"]
    record["artifact_hash"] = "wrong"
    with pytest.raises(PermissionError, match="哈希"):
        check_numbers(bound_spec(), numeric_state)
    record["artifact"] = str(tmp_path / "another-analysis.csv")
    with pytest.raises(PermissionError, match="不属于"):
        check_numbers(bound_spec(), numeric_state)


def test_numeric_failure_uses_same_two_revision_limit_then_partial(numeric_state, monkeypatch):
    monkeypatch.setattr(task_store, "get", lambda _: deepcopy(numeric_state))

    @contextmanager
    def mutate(_):
        yield numeric_state

    monkeypatch.setattr(task_store, "mutate", mutate)
    spec = bound_spec()
    spec["sections"][0]["numeric_facts"]["share"]["value"] = 86.1
    spec["sections"].append(
        {
            "title": "Kept",
            "conclusion": "已有证据",
            "evidence_refs": ["ev-total"],
            "data_evidence_ref": "ev-total",
            "chart": {"type": "bar", "x": "scope", "y": "orders"},
        }
    )
    for number in (1, 2):
        result = report_recovery.prepare("a", spec)
        assert not result["ok"] and result["revision"] == number
    result = report_recovery.prepare("a", spec)
    assert result["ok"] and result["gate"]["status"] == "partial"
    assert result["spec"]["sections"][0]["title"] == "Kept"
    assert result["spec"]["sections"][1]["evidence_status"] == "unverified"
    assert "数字核验" in result["spec"]["sections"][1]["conclusion"]


def test_kpi_must_select_one_row_from_explicit_evidence(numeric_state):
    spec = bound_spec()
    spec["kpis"] = [{"label": "Orders", "value_column": "orders", "evidence_refs": ["ev-total"]}]
    assert any("多行" in error for error in check_numbers(spec, numeric_state)["errors"])
    spec["kpis"][0]["row"] = {"scope": "effective"}
    assert check_numbers(spec, numeric_state)["errors"] == []
    assert fill_numbers(spec, check_numbers(spec, numeric_state))["kpis"][0]["value"] == "4274"
