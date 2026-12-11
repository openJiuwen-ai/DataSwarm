"""Execution capability boundaries must preserve ordinary numerical analysis."""
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.analysis import compute_runner


def prepare(folder: Path) -> Path:
    folder.mkdir()
    (folder / "helpers.py").write_text("", encoding="utf-8")
    return folder


def test_compute_keeps_numerical_libraries_and_scratch_without_inheriting_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ANALYSIS_TEST_SECRET", "must-not-be-inherited")
    folder = prepare(tmp_path / "run")
    compute_runner.run(folder, """
import os
import pandas as pd
from scipy.stats import spearmanr
assert 'ANALYSIS_TEST_SECRET' not in os.environ
with open('scratch.txt', 'w', encoding='utf-8') as stream:
    stream.write('local scratch')
output = {'columns': ['mean', 'corr'], 'rows': [[float(pd.Series([2, 4]).mean()), float(spearmanr([1,2,3], [3,2,1]).statistic)]]}
""", {}, {}, 15)
    assert '3.0' in (folder / "output.json").read_text(encoding="utf-8")
    assert (folder / "scratch.txt").is_file()


@pytest.mark.parametrize("action", ["read", "write", "delete", "network", "process", "native", "overwrite"])
def test_compute_blocks_external_io_without_disabling_custom_code(tmp_path, action):
    outside = tmp_path / "private.txt"
    outside.write_text("private", encoding="utf-8")
    folder = prepare(tmp_path / "run")
    snippets = {
        "read": f"open({str(outside)!r}, encoding='utf-8').read()",
        "write": f"open({str(outside)!r}, 'w', encoding='utf-8').write('changed')",
        "delete": f"import os; os.remove({str(outside)!r})",
        "network": "import socket; socket.socket()",
        "process": "import subprocess; subprocess.run(['echo', 'test'])",
        "native": "import ctypes; ctypes.CDLL('analysis-test-library')",
        "overwrite": "open('inputs.json', 'w', encoding='utf-8').write('{}')",
    }
    with pytest.raises(ValueError, match="PermissionError"):
        compute_runner.run(folder, snippets[action], {}, {}, 15)
    assert outside.read_text(encoding="utf-8") == "private"


def test_compute_timeout_terminates_the_child(tmp_path):
    folder = prepare(tmp_path / "run")
    with pytest.raises(ValueError, match="timed out"):
        compute_runner.run(folder, "while True: pass", {}, {}, .1)


def test_custom_function_return_is_a_supported_output_contract(tmp_path):
    folder = prepare(tmp_path / "run")
    compute_runner.run(folder, "def run(inputs, params, helpers):\n    return {'columns': ['n'], 'rows': [[params['n']]]}",
                       {}, {"n": 3}, 15)
    assert '[[3]]' in (folder / "output.json").read_text(encoding="utf-8")


def test_custom_code_can_use_both_builtin_helpers_on_declared_csv_rows(tmp_path):
    import json
    import shutil
    from dataswarm.knowledge.engine.analysis import compute_helpers

    folder = prepare(tmp_path / "run")
    shutil.copy2(Path(compute_helpers.__file__), folder / "helpers.py")
    code = """
def run(inputs, params, helpers):
    rows = inputs[params['input_id']]
    grouped = helpers['aggregate'](rows, ['group'], {'total': ('amount', 'sum'), 'present': ('amount', 'count')})
    stats = helpers['distribution']([float(row['amount']) for row in rows if row['amount']], top_n=1)
    return {'groups': grouped, 'concentration': {'columns': ['top_share', 'hhi'],
                                               'rows': [[stats['top_share'], stats['hhi']]]}}
"""
    compute_runner.run(folder, code, {'owned': [{'group': 'a', 'amount': '6'}, {'group': 'a', 'amount': '2'},
                                               {'group': 'b', 'amount': '2'}, {'group': 'b', 'amount': ''}]},
                       {'input_id': 'owned'}, 15)
    tables = json.loads((folder / "output.json").read_text("utf-8"))
    assert tables['groups']['rows'] == [['a', 8.0, 2], ['b', 2.0, 1]]
    assert tables['concentration']['rows'][0] == pytest.approx([0.6, 0.44])
