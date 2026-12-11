# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_onboard_rejects_non_json_without_deleting_it(tmp_path):
    script = ROOT / "dataswarm/skills/dw-datasource-onboarding/scripts/onboard.py"
    victim = tmp_path / "important.txt"
    victim.write_text("keep me", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script), "--action", "register", "--spec-file", str(victim)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 1
    assert victim.read_text(encoding="utf-8") == "keep me"


def test_onboard_does_not_delete_json_without_explicit_opt_in(tmp_path):
    script = ROOT / "dataswarm/skills/dw-datasource-onboarding/scripts/onboard.py"
    spec_file = tmp_path / "important.json"
    spec_file.write_text(json.dumps({}), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script), "--action", "register", "--spec-file", str(spec_file)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 1
    assert spec_file.is_file()


def test_runtime_schema_destination_honors_instance_data_dir(monkeypatch, tmp_path):
    script = ROOT / "scripts/dw-ops/ensure_workspace_meta.py"
    module = _load("_ensure_workspace_meta_safety", script)
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path / "instance-b"))
    assert module._runtime_schema_dst() == tmp_path / "instance-b" / "deploy-schema"


@pytest.mark.parametrize("dialect", ["sqlite", "mysql"])
def test_metadata_upgrade_reads_profile_columns_for_both_dialects(dialect):
    module = _load("_ensure_workspace_meta_columns", ROOT / "scripts/dw-ops/ensure_workspace_meta.py")
    ddl = (ROOT / f"deploy/schema/ddl/dw_semantic_profile.ddl.{dialect}.sql").read_text("utf-8")
    columns = module._ddl_columns(ddl)
    typed = dict(module._ddl_columns_typed(ddl))
    assert set(columns) == set(typed)
    assert {"profile_id", "column_id", "snapshot_id", "numeric_json", "collection_status"} <= set(columns)
    assert len(columns) == 19


def test_report_chart_json_cannot_close_script_tag(monkeypatch):
    import importlib

    scripts = ROOT / "dataswarm/skills/dw-report/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    page = importlib.import_module("render.page")
    script = page.chart_script(
        [
            {
                "id": "chart-1",
                "option": {"series": [{"data": ['</script><script id="owned">alert(1)</script>']}]},
            }
        ]
    )
    assert '<script id="owned">' not in script
    assert "<\\/script>" in script
