# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dataswarm_boot 单测：默认注入语义（setdefault，显式设置优先）与端口基准组。

不调用各 ``*_main`` wrapper（会真启动服务），只测 ``_apply_defaults`` /
``_default_data_dir`` 的契约——这是 DataSwarm 与基座同机共存的隔离基础。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from dataswarm import boot as dataswarm_boot

_ENV_KEYS = (
    "JIUWENSWARM_DATA_DIR",
    "DATASWARM_ENGINE_URL",
    "DATASWARM_ENGINE_PORT",
    "DWAGENT_BASE",
    "JIUWENSWARM_HOME",
    "JIUWENSWARM_SHELL_PREFERENCE",
    "JIUWENSWARM_DATA_LAYOUT",
    *dataswarm_boot._DEFAULT_PORT_BASES,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """每个用例前清掉注入相关变量，避免宿主环境污染断言。

    teardown 再 pop 一次：``_apply_defaults`` 的 setdefault 发生在测试体内，
    monkeypatch 追踪不到；不清理会泄漏给同进程后续测试（CI xdist 同 worker
    上 test_instance_manager / test_desktop_port_resolve 等的端口断言曾被
    污染成 DataSwarm 新端口组而批量失败）。monkeypatch 的恢复晚于本 teardown，
    宿主环境原有值不受影响。
    """
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    yield
    for key in _ENV_KEYS:
        os.environ.pop(key, None)


def test_apply_defaults_injects_data_dir():
    """未设置时注入 ~/.dataswarm。"""
    dataswarm_boot._apply_defaults()
    assert os.environ["JIUWENSWARM_DATA_DIR"] == str(Path.home() / ".dataswarm")


@pytest.mark.parametrize("value", [None, "", "auto", "bash"])
def test_shell_preference_default_preserves_explicit_values(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("JIUWENSWARM_SHELL_PREFERENCE", value)
    dataswarm_boot._apply_defaults()
    assert os.environ["JIUWENSWARM_SHELL_PREFERENCE"] == ("bash" if value is None else value)


@pytest.mark.parametrize("value", [None, "legacy", "profile"])
def test_data_layout_defaults_to_flat_and_keeps_explicit_values(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("JIUWENSWARM_DATA_LAYOUT", value)
    dataswarm_boot._apply_defaults()
    assert os.environ["JIUWENSWARM_DATA_LAYOUT"] == (value or "legacy")


def test_apply_defaults_injects_port_group():
    """端口基准组整组 +11000（与基座 19000 组及回退扫描段不重叠）。"""
    dataswarm_boot._apply_defaults()
    assert os.environ["JIUWENSWARM_AGENT_SERVER_PORT"] == "29092"
    assert os.environ["JIUWENSWARM_WEB_PORT"] == "30000"
    assert os.environ["JIUWENSWARM_GATEWAY_PORT"] == "30001"
    assert os.environ["JIUWENSWARM_FRONTEND_PORT"] == "16173"


def test_apply_defaults_never_overrides_explicit(monkeypatch):
    """setdefault 语义：用户显式设置（含多实例注入）永远优先。"""
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", "/tmp/custom-ws")
    monkeypatch.setenv("JIUWENSWARM_GATEWAY_PORT", "12345")
    dataswarm_boot._apply_defaults()
    assert os.environ["JIUWENSWARM_DATA_DIR"] == "/tmp/custom-ws"
    assert os.environ["JIUWENSWARM_GATEWAY_PORT"] == "12345"
    # 未显式设置的键仍被注入
    assert os.environ["JIUWENSWARM_WEB_PORT"] == "30000"


def test_default_data_dir_respects_jiuwenswarm_home(monkeypatch):
    """JIUWENSWARM_HOME 设定时以它为基准（与基座解析 ~/.jiuwenswarm 的基准一致）。"""
    monkeypatch.setenv("JIUWENSWARM_HOME", "/tmp/fake-home")
    assert dataswarm_boot._default_data_dir() == Path("/tmp/fake-home/.dataswarm")


def test_port_group_clears_baseline_scan_range():
    """端口组避开基座 index 0..9 扫描段且低于 Linux 临时端口段下沿 32768。"""
    base_ports = {"agent_server": 18092, "web": 19000, "gateway": 19001, "frontend": 5173}
    for port_type, base in base_ports.items():
        ours = int(dataswarm_boot._DEFAULT_PORT_BASES[f"JIUWENSWARM_{port_type.upper()}_PORT"])
        # 基线扫描段为 base..base+9000（index 0..9），我们的基准必须在其上
        assert ours > base + 9000, port_type
        assert ours < 32768, port_type


def test_all_entry_wrappers_exist():
    """dataswarm* 入口 wrapper 齐备且可调用（入口注册契约）。"""
    expected = {
        "main", "process_main", "app_main", "agentserver_main", "gateway_main", "web_main",
        "start_main", "stop_main", "init_main", "desktop_main",
        "acp_main", "acp_chat_main",
    }
    for name in expected:
        assert callable(getattr(dataswarm_boot, name)), name
