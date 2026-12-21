# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""入库文件的换行符守护：入库内容和基线快照（jiuwenswarm develop）逐行可比。

规则：入库内容一律 LF；基线快照里本身就是 CRLF（或 LF/CRLF 混用）的文件和基线保持一致。
换行符和基线不一致时，``git diff`` 会把整个文件算成改动。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

_CAPABILITIES = "jiuwenswarm/resources/agent/workspace/skills/workswarm-builtin/references/capabilities"
# 基线快照里就是 CRLF 的文件：与基线保持一致。
BASELINE_CRLF = frozenset({
    "jiuwenswarm/enterprise/config/facade.py",
    "jiuwenswarm/enterprise/tenant/multi_tenant_strategy.py",
    "tests/unit_tests/agentserver/test_external_harness_helpers.py",
    f"{_CAPABILITIES}/agent-creator/SKILL.md",
    f"{_CAPABILITIES}/agent-creator/references/fill-package.md",
    f"{_CAPABILITIES}/agent-creator/references/manifest-spec.md",
    f"{_CAPABILITIES}/agent-creator/references/persona-spec.md",
    f"{_CAPABILITIES}/agent-creator/scripts/init_template.py",
    f"{_CAPABILITIES}/agent-creator/scripts/register_template.py",
    f"{_CAPABILITIES}/agent-creator/scripts/validate_template.py",
    f"{_CAPABILITIES}/agent-creator/scripts/workspace_paths.py",
    f"{_CAPABILITIES}/plugin-creator/SKILL.md",
    f"{_CAPABILITIES}/plugin-creator/references/manifest-spec.md",
})
# 基线快照里 LF 和 CRLF 混用的文件：原样保持。
BASELINE_MIXED = frozenset({
    "jiuwenswarm/server/runtime/agent_adapter/external_harness_helpers.py",
})


def _index_line_endings() -> dict[str, str]:
    """``git ls-files --eol`` 的暂存区一栏：路径 → ``lf`` / ``crlf`` / ``mixed`` / ``none`` / ``-text``。"""
    if shutil.which("git") is None or not (REPO / ".git").exists():
        pytest.skip("不在 git 工作区里（如源码包安装），没有入库内容可查")
    completed = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "--eol", "-z"],
        capture_output=True, check=False,
    )
    if completed.returncode != 0:
        pytest.skip(f"git ls-files 不可用: {completed.stderr.decode(errors='replace').strip()}")
    endings: dict[str, str] = {}
    for record in completed.stdout.decode("utf-8", errors="replace").split("\0"):
        if not record:
            continue
        info, _, path = record.partition("\t")
        index_eol = info.split()[0]  # 形如 i/lf、i/crlf、i/mixed
        endings[path] = index_eol.removeprefix("i/")
    return endings


def test_committed_text_uses_lf():
    endings = _index_line_endings()
    offenders = sorted(
        f"{eol:5} {path}" for path, eol in endings.items()
        if eol in {"crlf", "mixed"} and path not in BASELINE_CRLF | BASELINE_MIXED
    )
    assert offenders == [], (
        "以下文件入库内容含 CRLF，会和基线产生整文件的假 diff；转成 LF 后重新 git add：\n"
        + "\n".join(offenders)
    )


def test_files_that_are_crlf_in_the_baseline_stay_crlf():
    endings = _index_line_endings()
    drifted = sorted(f"{endings[path]:5} {path}" for path in BASELINE_CRLF
                     if path in endings and endings[path] != "crlf")
    assert drifted == [], "这些文件在基线里是 CRLF，改换行会产生假 diff：\n" + "\n".join(drifted)


def test_files_with_mixed_endings_in_the_baseline_keep_them():
    endings = _index_line_endings()
    drifted = sorted(f"{endings[path]:5} {path}" for path in BASELINE_MIXED
                     if path in endings and endings[path] != "mixed")
    assert drifted == [], "这些文件在基线里 LF/CRLF 混用，改换行会产生假 diff：\n" + "\n".join(drifted)
