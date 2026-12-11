"""Standalone calculations keep reusable table exports and input provenance."""
import hashlib
import importlib.util
from pathlib import Path

import pytest


def test_exported_calculation_keeps_input_and_output_hashes(tmp_path):
    path = Path(__file__).resolve().parents[3] / "dataswarm/skills/data-insight/scripts/analyzer.py"
    spec = importlib.util.spec_from_file_location("insight_export", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = tmp_path / "input.csv"
    source.write_text("amount\n42\n", encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    params = {"steps": [{"op": "select", "columns": ["amount"]}]}
    body = module.run("table_ops", str(source), params)
    result = module.export_tables(body, str(source), str(tmp_path / "out"), "table_ops", params, digest)
    audit = result["computation"]
    assert audit["input_sha256"] == digest and audit["params"] == params
    output = Path(audit["outputs"][0]["file"])
    assert output.read_text("utf-8").splitlines() == ["amount", "42"]
    assert audit["outputs"][0]["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    source.write_text("amount\n999\n", encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        module.export_tables(body, str(source), str(tmp_path / "out"), "table_ops", params, digest)
