"""Native task evidence identity, alias and quality boundaries."""
from copy import deepcopy

import pytest

from dataswarm.knowledge.engine.analysis.report_contract import normalize_evidence_refs
from dataswarm.knowledge.engine.analysis.report_validation import report_gate


def snapshot():
    result = {"evidence_id": "ev-task_total-1", "quality": "usable", "checks": []}
    return {"analysis_id": "a", "intent": {"goals": ["total"]},
            "tasks": {"total": {"spec": {"task_id": "total", "required": True, "goal_ids": ["g1"]},
                                "status": "succeeded", "result": result}}, "evidence": [deepcopy(result)]}


def test_nested_chart_reference_is_migrated_and_conflicts_are_rejected():
    spec = {"sections": [{"evidence_refs": ["ev-task_total-1"],
                         "chart": {"type": "bar", "data_evidence_ref": "ev-task_total-1"}}]}
    fixed, changes, errors = normalize_evidence_refs(spec, snapshot())
    assert not errors and changes
    assert fixed["sections"][0]["data_evidence_ref"] == "ev-task_total-1"
    assert "data_evidence_ref" not in fixed["sections"][0]["chart"]
    spec["sections"][0]["data_evidence_ref"] = "other"
    assert normalize_evidence_refs(spec, snapshot())[2]


def test_currency_check_does_not_reject_non_currency_yuan_words():
    state = snapshot()
    state["context"] = {"packs": {"metrics_selected": [{"metric_key": "sales", "unit": "USD"}]}}
    state["tasks"]["total"]["spec"]["selected_metrics"] = ["sales"]
    spec = {"analysis_id": "a", "sections": [{"title": "单元差异",
            "conclusion": "多元结构，金额为10 USD", "evidence_refs": ["ev-task_total-1"]}]}
    assert report_gate(spec, state)["ok"]
    spec["sections"][0]["conclusion"] = "销售额为10元"
    assert not report_gate(spec, state)["ok"]


def test_alias_ambiguity_cannot_hide_behind_task_usability():
    state = snapshot()
    state["evidence"].append({**state["evidence"][0], "evidence_id": "ev_task-total-1"})
    spec = {"analysis_id": "a", "sections": [{"evidence_refs": ["ev_task_total_1"]}]}
    assert not report_gate(spec, state)["ok"]
    spec["sections"][0]["evidence_refs"] = ["ev-task_total-1"]
    assert report_gate(spec, state)["ok"]


def test_every_reference_field_normalizes_without_mutating_input():
    state = snapshot()
    spec = {"analysis_id": "a", **{field: [{"text": "evidence", "evidence_refs": ["ev-task-total-1"],
              "data_evidence_ref": "ev-task-total-1"}] for field in ("sections", "kpis", "summary", "insights", "actions")}}
    before = deepcopy(spec)
    normalized, changes, errors = normalize_evidence_refs(spec, state)
    assert spec == before and not errors and len(changes) == 10
    assert normalize_evidence_refs(normalized, state)[1] == []
    assert report_gate(spec, state)["coverage"]["covered"] == 1


@pytest.mark.parametrize("failure", ["quality", "checks", "state", "truncated", "old_reference"])
def test_unusable_or_stale_task_evidence_is_rejected(failure):
    state = snapshot()
    task = state["tasks"]["total"]
    if failure == "quality":
        task["result"]["quality"] = "failed"
    elif failure == "checks":
        task["result"]["checks"] = [{"status": "fail"}]
    elif failure == "state":
        task["status"] = "planned"
    elif failure == "truncated":
        task["result"]["truncated"] = True
    else:
        task["result"]["evidence_id"] = "ev-new"
    gate = report_gate({"analysis_id": "a", "sections": [{"evidence_refs": ["ev-task-total-1"]}]}, state)
    assert not gate["ok"]
    if failure == "old_reference":
        assert gate["available_evidence"] == ["ev-new"]
    else:
        assert gate["available_evidence"] == []


def test_data_ready_is_not_an_answer_to_all_perspectives():
    state = snapshot()
    state["perspectives"] = {pid: {"perspective_id": pid, "question": question,
        "required": True, "goal_ids": ["g1"]} for pid, question in
        [("rank", "谁最高"), ("concentration", "是否集中") ]}
    state["tasks"]["total"]["spec"]["perspective_ids"] = ["rank", "concentration"]
    spec = {"analysis_id": "a", "sections": [{"conclusion": "甲排名第一", "perspective_ids": ["rank"],
                                               "evidence_refs": ["ev-task_total-1"]}]}
    gate = report_gate(spec, state)
    assert gate["ok"] and gate["status"] == "completed"
    assert gate["warnings"] and gate["perspectives"]["missing_required"] == ["concentration"]
    spec["sections"].append({"conclusion": "前三家占比80%", "perspective_ids": ["concentration"],
                             "evidence_refs": ["ev-task_total-1"]})
    assert report_gate(spec, state)["ok"]  # Reusing the same valid data is allowed.


def test_unique_perspective_is_inferred_from_cited_task_without_mutating_report():
    from dataswarm.knowledge.engine.analysis.perspectives import coverage

    state = snapshot()
    state["perspectives"] = {"total_view": {"perspective_id": "total_view", "question": "总额多少",
        "required": True, "goal_ids": ["g1"]}}
    state["tasks"]["total"]["spec"]["perspective_ids"] = ["total_view"]
    spec = {"analysis_id": "a", "sections": [{"title": "总额", "conclusion": "金额30",
                                             "evidence_refs": ["ev-task_total-1"]}]}
    before = deepcopy(spec)
    normalized, changes, errors = normalize_evidence_refs(spec, state)
    assert not errors and changes and spec == before
    assert normalized["sections"][0]["perspective_ids"] == ["total_view"]
    assert report_gate(spec, state)["ok"]
    assert coverage(state, spec["sections"])["answered"] == 1
    assert normalize_evidence_refs(normalized, state)[1] == []


def test_shared_evidence_does_not_auto_answer_multiple_views_and_feedback_only_requests_binding():
    state = snapshot()
    state["perspectives"] = {pid: {"perspective_id": pid, "question": pid, "required": True,
                                  "goal_ids": ["g1"]} for pid in ["ranking", "concentration"]}
    state["tasks"]["total"]["spec"]["perspective_ids"] = ["ranking", "concentration"]
    spec = {"analysis_id": "a", "sections": [{"conclusion": "甲第一", "evidence_refs": ["ev-task_total-1"]}]}
    normalized, _, _ = normalize_evidence_refs(spec, state)
    assert "perspective_ids" not in normalized["sections"][0]
    gate = report_gate(spec, state)
    assert gate["ok"] and gate["status"] == "completed" and gate["perspectives"]["answered"] == 0
    assert any("不代表存在新的数据缺口" in warning for warning in gate["warnings"])


def test_unique_chart_binding_is_persistable_but_invalid_columns_still_fail():
    state = snapshot()
    state["tasks"]["total"]["result"]["columns"] = ["month", "amount"]
    spec = {"analysis_id": "a", "sections": [{"conclusion": "增长", "evidence_refs": ["ev-task_total-1"],
        "chart": {"type": "line", "x": "month", "y": "amount"}}]}
    normalized, _, _ = normalize_evidence_refs(spec, state)
    assert normalized["sections"][0]["data_evidence_ref"] == "ev-task_total-1"
    spec["sections"][0]["chart"]["y"] = "missing"
    gate = report_gate(spec, state)
    assert not gate["ok"] and "available_columns" in str(gate["errors"])


def test_source_limitations_are_added_from_every_cited_result_without_manual_copy():
    state = snapshot()
    state["tasks"]["total"]["result"]["limitations"] = ["仅覆盖部分期间"]
    spec = {"analysis_id": "a", "sections": [{"conclusion": "当前金额30", "evidence_refs": ["ev-task_total-1"]}]}
    normalized, _, _ = normalize_evidence_refs(spec, state)
    assert normalized["limitations"] == ["仅覆盖部分期间"]
    assert report_gate(spec, state)["ok"]


def test_perspective_cannot_use_unrelated_task_evidence():
    from copy import deepcopy

    state = snapshot()
    state["perspectives"] = {"trend": {"perspective_id": "trend", "question": "如何变化", "required": True}}
    state["tasks"]["total"]["spec"]["perspective_ids"] = ["total"]
    other = deepcopy(state["tasks"]["total"])
    other["spec"].update(task_id="trend_task", perspective_ids=["trend"], required=False)
    other["result"]["evidence_id"] = "ev-trend"
    state["tasks"]["trend_task"] = other
    spec = {"analysis_id": "a", "sections": [{"conclusion": "增长", "perspective_ids": ["trend"],
                                               "evidence_refs": ["ev-task_total-1"]}]}
    gate = report_gate(spec, state)
    assert gate["ok"] and gate["perspectives"]["answered"] == 0
    spec["status"] = "partial"
    assert report_gate(spec, state)["ok"]


def test_synthesis_reuses_existing_evidence_without_artificial_fetch():
    state = snapshot()
    state["intent"]["goals"].append("综合建议")
    state["perspectives"] = {"synthesis": {"perspective_id": "synthesis", "question": "综合建议是什么",
        "required": True, "goal_ids": ["g2"]}}
    spec = {"analysis_id": "a", "sections": [{"conclusion": "据现有销售数据优先核查头部集中风险",
        "perspective_ids": ["synthesis"], "evidence_refs": ["ev-task_total-1"]}]}
    assert report_gate(spec, state)["ok"]
    spec["sections"][0]["evidence_refs"] = ["unknown"]
    assert not report_gate(spec, state)["ok"]


def test_report_advice_can_answer_goal_with_existing_evidence():
    state = snapshot()
    state["intent"]["goals"].append("给出管理建议")
    spec = {"analysis_id": "a", "sections": [{"conclusion": "头部集中",
            "evidence_refs": ["ev-task_total-1"]}], "actions": [{"text": "先核查头部客户",
            "goal_ids": ["g2"], "evidence_refs": ["ev-task_total-1"]}]}
    assert report_gate(spec, state)["status"] == "completed"
    state["tasks"]["total"]["completion"] = {"status": "partial", "evidence_refs": ["ev-task_total-1"]}
    assert report_gate(spec, state)["status"] == "partial"
    spec["actions"][0]["evidence_refs"] = ["unknown"]
    assert not report_gate(spec, state)["ok"]
    spec["actions"][0].update(evidence_refs=["ev-task_total-1"], goal_ids=["g999"])
    assert not report_gate(spec, state)["ok"]


def test_missing_goal_tracking_does_not_declare_business_gap():
    state = snapshot()
    state["intent"]["goals"].append("综合建议")
    spec = {"analysis_id": "a", "sections": [{"conclusion": "优先核查头部风险",
                                              "evidence_refs": ["ev-task_total-1"]}]}
    gate = report_gate(spec, state)
    assert gate["ok"] and gate["status"] == "completed"
    assert gate["unconfirmed_goals"] == ["g2"] and gate["missing_goals"] == []
    spec["status"] = "partial"
    assert report_gate(spec, state)["status"] == "partial"
    spec.pop("status")
    state["tasks"]["total"]["completion"] = {"status": "partial"}
    assert report_gate(spec, state)["status"] == "partial"


def test_driver_hypothesis_is_allowed_with_unchecked_alternative_warning():
    state = snapshot()
    item = {"text": "可能与渠道变化有关", "evidence_refs": ["ev-task_total-1"],
            "causal_language": "driver_hypothesis"}
    spec = {"analysis_id": "a", "insights": [item],
            "sections": [{"title": "结果", "evidence_refs": ["ev-task_total-1"]}]}
    gate = report_gate(spec, state)
    assert gate["ok"] and gate["warnings"]
    item["alternative_checked"] = ["已比较头部与其他组，差异仍存在"]
    assert report_gate(spec, state)["ok"] and not report_gate(spec, state)["warnings"]


def test_partial_status_is_computed_without_model_resubmission():
    state = snapshot()
    state["tasks"]["total"]["completion"] = {"status": "partial", "evidence_refs": ["ev-task_total-1"]}
    spec = {"analysis_id": "a", "sections": [{"conclusion": "已有金额，比较期缺失",
                                             "evidence_refs": ["ev-task_total-1"]}]}
    gate = report_gate(spec, state)
    assert gate["ok"] and gate["status"] == "partial" and gate["missing_required"] == ["total"]
    assert gate["warnings"] and "status" not in spec


def test_single_objects_and_reference_strings_normalize_without_inventing_evidence():
    state = snapshot()
    spec = {"analysis_id": "a", "summary": {"text": "金额30", "evidence_refs": "ev-task_total-1"},
            "sections": {"conclusion": "金额30", "evidence_refs": "ev-task_total-1"}}
    original = deepcopy(spec)
    fixed, changes, errors = normalize_evidence_refs(spec, state)
    assert changes and not errors and spec == original
    assert report_gate(fixed, state)["ok"]
    fixed["sections"][0]["evidence_refs"] = ["invented"]
    gate = report_gate(fixed, state)
    assert not gate["ok"] and "sections[0].evidence_refs" in str(gate["errors"])
    assert "ev-task_total-1" in str(gate["errors"])


@pytest.mark.parametrize("extras,expected", [
    ({"chart": {"type": "line", "x": ["month"], "y": "amount"}}, "chart.x"),
    ({"evidence_refs": [["ev-task_total-1"]]}, "evidence_refs"),
    ({"evidence_refs": None}, "evidence_refs"),
    ({"data_evidence_ref": ["ev-task_total-1"]}, "data_evidence_ref"),
])
def test_malformed_report_fields_return_local_feedback_instead_of_type_errors(extras, expected):
    state = snapshot()
    spec = {"analysis_id": "a", "sections": [{"conclusion": "金额30", "evidence_refs": ["ev-task_total-1"], **extras}]}
    gate = report_gate(spec, state)
    assert not gate["ok"] and expected in str(gate["errors"])


def test_malformed_chart_fields_report_all_independent_errors_together():
    state = snapshot()
    spec = {"analysis_id": "a", "sections": [{"conclusion": "金额30", "evidence_refs": ["ev-task_total-1"],
            "chart": {"type": "line", "x": ["month"], "y": 3, "color": ["c"],
                      "data_view": {"filters": "bad", "sort": {"field": 1}}}}]}
    errors = report_gate(spec, state)["errors"]
    joined = "\n".join(errors)
    for expected in ("chart.x", "chart.y", "chart.color", "data_view.filters", "data_view.sort.field"):
        assert expected in joined


def test_malformed_optional_perspective_labels_do_not_block_valid_evidence():
    state = snapshot()
    spec = {"analysis_id": "a", "sections": [{"conclusion": "金额30", "evidence_refs": ["ev-task_total-1"],
                                             "perspective_ids": {"p": True}}]}
    normalized, changes, errors = normalize_evidence_refs(spec, state)
    assert not errors and changes and "perspective_ids" not in normalized["sections"][0]
    assert report_gate(spec, state)["ok"]


def test_unused_revoked_evidence_does_not_block_report_but_citing_it_does(monkeypatch):
    from dataswarm.knowledge.engine.metrics import store

    state = snapshot()
    state["workspace_id"] = "ws"
    task = deepcopy(state["tasks"]["total"])
    task["spec"].update(task_id="extra", required=False)
    task["result"].update(evidence_id="old-extra", metric_versions={"retired": "r1"})
    state["tasks"]["extra"] = task
    monkeypatch.setattr(store, "published_revision_of", lambda *_: None)
    spec = {"analysis_id": "a", "sections": [{"conclusion": "金额30", "evidence_refs": ["ev-task_total-1"]}]}
    assert report_gate(spec, state, verify_versions=True)["ok"]
    spec["sections"][0]["evidence_refs"].append("old-extra")
    gate = report_gate(spec, state, verify_versions=True)
    assert not gate["ok"] and "old-extra" in str(gate["errors"])


def test_kpi_cannot_claim_synthesis_goal_coverage():
    state = snapshot()
    spec = {"kpis": [{"label": "Amount", "value": 30, "goal_ids": ["g1"],
                       "evidence_refs": ["ev-task_total-1"]}]}
    _, _, errors = normalize_evidence_refs(spec, state)
    assert any("kpis[0].goal_ids" in error for error in errors)
