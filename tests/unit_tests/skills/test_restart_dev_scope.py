# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "dev" / "restart-dev.sh"


def test_restart_preserves_installed_optional_connector_drivers():
    script = SCRIPT.read_text(encoding="utf-8")
    assert "sync_args=(--locked --inexact)" in script
    assert 'uv sync "${sync_args[@]}"' in script
    assert "DATASWARM_UV_EXTRAS" in script
    assert 'sync_args+=(--extra "$extra")' in script


def test_restart_dev_checks_checkout_ownership_before_every_kill():
    script = SCRIPT.read_text(encoding="utf-8")
    stop_body = script.split("stop_services() {", 1)[1].split("start_services() {", 1)[0]
    assert "kill_owned_pid" in stop_body
    assert "kill_pid \"$pid\"" not in stop_body
    assert "pid_belongs_to_checkout" in script


def test_restart_dev_passes_windows_ownership_inputs_via_environment():
    script = SCRIPT.read_text(encoding="utf-8")
    assert 'DATASWARM_PROCESS_ID="$pid"' in script
    assert 'DATASWARM_CHECKOUT_ROOT="$win_root"' in script
    assert "$env:DATASWARM_PROCESS_ID" in script
    assert "$env:DATASWARM_CHECKOUT_ROOT" in script
    assert "${1//$'\\r'/}" in script
