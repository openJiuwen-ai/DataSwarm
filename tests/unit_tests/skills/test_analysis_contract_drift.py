"""Native runtime action/documentation contracts, independent of retired CLI registry."""
from pathlib import Path
import ast

ROOT = Path(__file__).resolve().parents[3]
SKILL = ROOT / "dataswarm/skills/dw-analysis"


def test_native_actions_and_required_fields_are_documented():
    source = (ROOT / "dataswarm/knowledge/engine/analysis/runtime_api.py").read_text("utf-8")
    tree = ast.parse(source)
    allowed = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "allowed" for t in n.targets))
    docs = (SKILL / "references/runtime.md").read_text("utf-8")
    for key, fields in zip(allowed.keys, allowed.values):
        assert key.value in docs
        if key.value in {"start", "submit-plan", "fetch-step"}:
            for field in fields.elts:
                if field.value not in {"limits", "session_id", "compile"}:
                    assert field.value in docs, field.value


def test_cli_is_documented_as_raw_runtime_transport():
    docs = (SKILL / "references/runtime.md").read_text("utf-8")
    assert "CLI" in docs and "context" in docs


def test_retrieval_routes_are_documented():
    docs = (SKILL / "references/runtime.md").read_text("utf-8")
    for route in ("term_shortcut", "full_recall", "full_context", "no_metric_candidate"):
        assert route in docs
