# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""启动引导为存量配置补上「读取分析结果」的卸载保护条目。"""
import os
from pathlib import Path

import pytest

from dataswarm import boot as dataswarm_boot
from tests.unit_tests.test_dataswarm_boot import _ENV_KEYS

_ENTRY = '"analysis_task:read-results"'
_SECTION = "react:\n  context_engine_config:\n    message_summary_offloader_config:\n      "


def _write_config(root: Path, body: str, newline: str = "\n") -> Path:
    path = root / "config" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(newline.join(body.split("\n")).encode("utf-8"))
    return path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """每个用例前后都清掉启动引导注入的环境变量。

    ``_apply_defaults`` 在测试体内用 setdefault 写入端口组等变量，monkeypatch
    追踪不到；不在 teardown 里清掉，会泄漏给同进程后续的端口断言测试。
    """
    keys = (*_ENV_KEYS, "DWAGENT_BASE")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    yield
    for key in keys:
        os.environ.pop(key, None)


def test_appends_entry_and_keeps_line_endings(tmp_path):
    body = (
        _SECTION
        + 'protected_tool_names: ["read_file", "read_pdf"]  # 这些工具的输出保持原文，不卸载\n'
        + "      ttl_seconds: 300\n"
    )
    path = _write_config(tmp_path, body, newline="\r\n")
    assert dataswarm_boot._protect_analysis_results(path) is True
    text = path.read_bytes().decode("utf-8")
    assert (
        'protected_tool_names: ["read_file", "read_pdf", "analysis_task:read-results"]  # 这些工具的输出保持原文，不卸载'
        in text
    )
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")
    assert dataswarm_boot._protect_analysis_results(path) is False


def test_handles_empty_list(tmp_path):
    path = _write_config(tmp_path, _SECTION + 'protected_tool_names: []\n')
    assert dataswarm_boot._protect_analysis_results(path) is True
    assert f'protected_tool_names: [{_ENTRY}]' in path.read_text("utf-8")


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("already_protected", _SECTION + f'protected_tool_names: ["read_file", {_ENTRY}]\n'),
        ("no_offloader_section", "react:\n  context_engine_config:\n    enabled: false\n"),
        ("block_style_list", _SECTION + "protected_tool_names:\n        - read_file\n"),
    ],
)
def test_leaves_other_states_untouched(tmp_path, name, body):
    path = _write_config(tmp_path / name, body)
    before = path.read_bytes()
    assert dataswarm_boot._protect_analysis_results(path) is False
    assert path.read_bytes() == before


def test_missing_file_is_ignored(tmp_path):
    missing = tmp_path / "missing" / "config" / "config.yaml"
    assert dataswarm_boot._protect_analysis_results(missing) is False


def test_apply_defaults_updates_config_in_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    path = _write_config(tmp_path, _SECTION + 'protected_tool_names: ["read_file"]\n')
    dataswarm_boot._apply_defaults()
    assert f'protected_tool_names: ["read_file", {_ENTRY}]' in path.read_text("utf-8")
