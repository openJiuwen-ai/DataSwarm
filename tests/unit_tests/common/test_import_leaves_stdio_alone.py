# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm 代码不自己重设 stdio 编码。

UTF-8 由两层环境变量保证：``dataswarm.boot`` 给整棵服务进程树注入 ``PYTHONUTF8`` /
``PYTHONIOENCODING``；Agent 的 shell 工具（openjiuwen ``ShellOperation``）给它起的每个子进程
再注入一遍。技能脚本只由 Agent 调起，都在这两层之内，所以库模块和技能脚本不 reconfigure；库模块在
import 时 reconfigure 还会悄悄改掉调用方自己选的编码。

保留的两处（``ALLOWED``）：``dataswarm.boot`` 补的是入口进程自己（启动后改环境变量对本进程
无效）；``dwcli`` 是给人手工用的命令行入口，不经 ``dataswarm.boot``，可能在没有这两项环境变量
的终端里被管道调用（``tests/unit_tests/cli/test_dwcli.py::test_stdout_is_utf8_in_pipe_mode``）。
"""

from __future__ import annotations

import ast
import codecs
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
_SKILLS = REPO / "dataswarm" / "skills"
_DW_COMMON = _SKILLS / "_dw_common" / "scripts"

#: DataSwarm 自己的代码范围（基座文件、基座自带技能、手工运维脚本不在内）
_DATASWARM_ROOTS = [
    REPO / "dataswarm",
    REPO / "packages" / "dwcli" / "src" / "dwcli",
    *sorted(path for path in _SKILLS.iterdir() if path.is_dir() and (
        path.name.startswith(("dw-", "_dw_")) or path.name == "nl2sql")),
]


def _caller_encodings_after(code: str, extra_path: Path | None = None) -> list[str]:
    paths = [str(extra_path)] if extra_path else []
    env = {**os.environ, "PYTHONIOENCODING": "latin-1", "PYTHONUTF8": "0",
           "PYTHONPATH": os.pathsep.join(filter(None, [*paths, os.environ.get("PYTHONPATH", "")]))}
    completed = subprocess.run([sys.executable, "-c", f"{code}; import sys; print(sys.stdout.encoding); "
                                "print(sys.stderr.encoding)"], cwd=REPO, env=env,
                               capture_output=True, timeout=120, check=False)
    assert completed.returncode == 0, completed.stderr.decode("latin-1")
    return [codecs.lookup(name).name for name in completed.stdout.decode("latin-1").split()]


@pytest.mark.parametrize(("code", "extra_path"), [
    ("import capability", _DW_COMMON),
    ("import dataswarm.knowledge.engine.access.db_connector", None),
])
def test_importing_library_keeps_caller_stdio_encoding(code, extra_path):
    assert _caller_encodings_after(code, extra_path) == ["iso8859-1", "iso8859-1"]


def _reconfigure_calls(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "reconfigure":
            lines.append(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
              and any(isinstance(arg, ast.Constant) and arg.value == "reconfigure" for arg in node.args)):
            lines.append(node.lineno)
    return lines


#: 允许 reconfigure 的入口（理由见模块 docstring）
ALLOWED = {"dataswarm/boot.py", "packages/dwcli/src/dwcli/main.py",
           "dataswarm/skills/data-insight/scripts/analyzer.py"}  # 独立算法 CLI 的原有显式调用入口


def _reconfiguring_files() -> set[str]:
    found = set()
    for root in _DATASWARM_ROOTS:
        for path in ([root] if root.is_file() else root.rglob("*.py")):
            if _reconfigure_calls(path):
                found.add(path.relative_to(REPO).as_posix())
    return found


def test_dataswarm_code_does_not_reconfigure_stdio():
    assert _reconfiguring_files() - ALLOWED == set()


def test_allowed_list_has_no_stale_entries():
    assert ALLOWED - _reconfiguring_files() == set()
