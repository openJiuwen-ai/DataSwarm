"""Regression tests for safe AST formula evaluation in data-insight analyzer."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import pytest

_ANALYZER_PATH = Path(__file__).resolve().parent / "analyzer.py"
_SPEC = importlib.util.spec_from_file_location("dataswarm_analyzer", _ANALYZER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def test_make_evaluator_supports_valid_arithmetic_formulas():
    fn = _MOD._make_evaluator("visitors * conv_rate * aov", ["visitors", "conv_rate", "aov"])
    assert fn({"visitors": 1000, "conv_rate": 0.05, "aov": 200}) == pytest.approx(10000.0)

    fn2 = _MOD._make_evaluator("-(a + b) / c + d ** 2", ["a", "b", "c", "d"])
    assert fn2({"a": 2, "b": 4, "c": 3, "d": 5}) == pytest.approx(23.0)


def test_formula_breakdown_rejects_dunder_sandbox_escape_even_when_in_factor_keys():
    # Even if an attacker supplies dunder attribute names as baseline/current keys to bypass
    # co_names checks, AST evaluation rejects attribute access, calls, and subscripts.
    evil_keys = ["__class__", "__base__", "__subclasses__", "__init__", "__globals__"]
    baseline = {k: 1.0 for k in evil_keys}
    current = {k: 2.0 for k in evil_keys}
    payload = "().__class__.__base__.__subclasses__()"

    res = _MOD.op_formula_breakdown(
        {"baseline": baseline, "current": current, "expression": payload}
    )
    assert res["status"] == "invalid_request"


@pytest.mark.parametrize(
    "expr",
    [
        "().__class__.__base__.__subclasses__()",
        "[x for x in (1, 2)]",
        "__import__('os').system('id')",
        "a.__class__",
        "(lambda x: x)(a)",
        "a[0]",
        "True + a",
        "'abc'",
    ],
)
def test_make_evaluator_blocks_non_arithmetic_ast_nodes(expr):
    with pytest.raises(ValueError):
        _MOD._make_evaluator(expr, ["a", "__class__", "__base__", "__subclasses__", "__import__"])


def test_make_evaluator_bounds_exponent_dos():
    fn = _MOD._make_evaluator("a ** b", ["a", "b"])
    with pytest.raises(ValueError):
        fn({"a": 2, "b": 1000000})
