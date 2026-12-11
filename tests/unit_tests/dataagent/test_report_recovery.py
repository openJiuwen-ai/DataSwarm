"""Report repair is bounded and unresolved content cannot impersonate verified evidence."""

from contextlib import contextmanager
from copy import deepcopy

import pytest

from dataswarm.knowledge.engine.analysis import report_recovery, task_store
from dataswarm.knowledge.engine.analysis.report_validation import report_gate


@pytest.fixture()
def state(monkeypatch):
    value = {
        "analysis_id": "a",
        "intent": {"goals": ["total"]},
        "events": [],
        "tasks": {
            "t": {
                "status": "succeeded",
                "spec": {"task_id": "t", "goal_ids": ["g1"]},
                "result": {"evidence_id": "e", "quality": "usable", "columns": ["region", "amount"]},
            }
        },
    }
    monkeypatch.setattr(task_store, "get", lambda _: deepcopy(value))

    @contextmanager
    def mutate(_):
        yield value

    monkeypatch.setattr(task_store, "mutate", mutate)
    return value


def test_two_revisions_then_partial_report_keeps_verified_parts(state):
    spec = {
        "title": "report",
        "sections": [
            {
                "title": "verified",
                "conclusion": "42",
                "evidence_refs": ["e"],
                "chart": {"type": "bar", "x": "region", "y": "amount"},
            },
            {"title": "unknown", "conclusion": "unconfirmed figure", "evidence_refs": ["missing"]},
        ],
    }
    before = deepcopy(spec)
    for number in (1, 2):
        result = report_recovery.prepare("a", spec)
        assert not result["ok"] and result["revision"] == number
    result = report_recovery.prepare("a", spec)
    assert result["ok"] and result["gate"]["status"] == "partial"
    assert spec == before
    assert result["spec"]["sections"][0]["evidence_refs"] == ["e"]
    unknown = result["spec"]["sections"][1]
    assert unknown["evidence_refs"] == [] and unknown["evidence_status"] == "unverified"
    assert "待核验" in unknown["conclusion"] and "unconfirmed figure" in str(unknown["narrative"])
    assert report_gate(result["spec"], state)["ok"]
    tampered = deepcopy(result["spec"])
    tampered["sections"][1]["conclusion"] = "definitely 999"
    assert not report_gate(tampered, state)["ok"]


def test_model_flag_alone_cannot_skip_gate(state):
    spec = {
        "analysis_id": "a",
        "sections": [{"evidence_status": "unverified", "evidence_refs": [], "title": "draft", "conclusion": "999"}],
    }
    assert not report_gate(spec, state)["ok"]


def test_explicit_unique_primary_is_completed_without_model_revision(state):
    spec = {
        "sections": [
            {
                "title": "total",
                "conclusion": "42",
                "data_evidence_ref": "e",
                "chart": {"type": "bar", "x": "region", "y": "amount"},
            }
        ]
    }
    result = report_recovery.prepare("a", spec)
    assert result["ok"] and result["spec"]["sections"][0]["evidence_refs"] == ["e"]
    assert "report_recovery" not in state


def test_wrong_analysis_is_never_downgraded(state):
    with pytest.raises(PermissionError):
        report_recovery.prepare("a", {"analysis_id": "other", "sections": []})


@pytest.mark.parametrize("status", ["completed", "partial"])
def test_missing_chart_requests_presentation_without_quarantining_valid_facts(state, status):
    spec = {"status": status, "sections": [{"title": "total", "conclusion": "42", "evidence_refs": ["e"]}]}
    before = deepcopy(spec)
    for _ in range(4):
        result = report_recovery.prepare("a", spec)
        assert not result["ok"] and result["reason"] == "report_chart_required"
        assert "不重新取数" in result["next_action"]
    assert spec == before and "report_recovery" not in state
    spec["sections"][0]["chart"] = {"type": "bar", "x": "region", "y": "amount"}
    assert report_recovery.prepare("a", spec)["ok"]


def test_causal_claim_is_not_reclassified_as_missing_reference(state):
    spec = {
        "sections": [
            {"title": "causal", "conclusion": "proved cause", "causal_language": "causal", "evidence_refs": ["e"]}
        ]
    }
    for _ in range(4):
        result = report_recovery.prepare("a", spec)
        assert not result["ok"]
    assert "report_recovery" not in state


def test_unresolved_chart_and_kpi_become_marked_prose_not_verified_visuals(state):
    spec = {
        "sections": [
            {
                "title": "missing chart",
                "conclusion": "value unknown",
                "evidence_refs": ["bad"],
                "chart": {"x": "region", "y": "amount"},
            }
        ],
        "kpis": [{"label": "unverified", "value": 99, "evidence_refs": ["bad"]}],
    }
    for _ in range(3):
        result = report_recovery.prepare("a", spec)
    assert result["ok"] and result["spec"]["kpis"] == []
    assert len(result["spec"]["sections"]) == 2
    assert all("chart" not in s and s["evidence_refs"] == [] for s in result["spec"]["sections"])
