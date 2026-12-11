# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

import sys
import pytest
from jiuwenswarm.common import updater
from jiuwenswarm.common.upgrade_executor import PipExecutor


def test_pip_mode_uses_canonical_package_identity(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delenv("JIUWENSWARM_DESKTOP", raising=False)
    monkeypatch.setattr(
        updater,
        "get_config_raw",
        lambda: {"updater": {"repo_name": "jiuwenswarm", "pypi_mirror": "https://mirrors.aliyun.com/pypi"}},
    )
    config = updater.UpdaterService._load_config()
    source = updater.UpdaterService._create_version_source(config)
    executor = PipExecutor(config, lambda updates: None)
    monkeypatch.setattr(executor, "_resolve_uv_command", lambda: None)
    expected_package = updater.PACKAGE_NAME
    assert config["package_name"] == expected_package
    assert config["repo_name"] == "jiuwenswarm"
    assert config["release_api_url"].endswith(f"/simple/{expected_package}/")
    assert source._name == expected_package
    assert expected_package in executor._build_install_args(config["package_name"], config["timeout_seconds"])


@pytest.mark.parametrize(
    ("platform", "legacy_name", "preferred_upper"),
    [("win32", "JiuwenSwarm-legacy.exe", False), ("darwin", "JiuwenSwarm-legacy.dmg", True)],
)
def test_desktop_check_prefers_canonical_installer_for_multiple_candidates(
    monkeypatch, platform, legacy_name, preferred_upper
):
    from jiuwenswarm.common.version_source import ReleaseAsset, ReleaseInfo

    monkeypatch.setattr(sys, "platform", platform)
    base = updater.PACKAGE_NAME.upper() if preferred_upper else updater.PACKAGE_NAME
    suffix = ".exe" if platform == "win32" else ".dmg"
    preferred_name = f"{base}-current{suffix}"
    release = ReleaseInfo(
        version="0.2.5.beta1",
        assets=[
            ReleaseAsset(name=legacy_name, download_url="https://example.test/legacy"),
            ReleaseAsset(name=preferred_name, download_url="https://example.test/preferred"),
        ],
    )
    service = updater.UpdaterService()
    service._resolve_desktop_asset({}, release)
    status = service.get_status()
    assert status["matched_asset"] == preferred_name
    assert status["download_url"] == "https://example.test/preferred"


@pytest.mark.parametrize(
    ("platform", "legacy_name"), [("win32", "WorkSwarm-setup-0.2.5.beta1.exe"), ("darwin", "WorkSwarm-0.2.5.beta1.dmg")]
)
def test_desktop_check_prefers_platform_filename_over_legacy_asset(monkeypatch, platform, legacy_name):
    from jiuwenswarm.common.version_source import ReleaseAsset, ReleaseInfo

    monkeypatch.setattr(sys, "platform", platform)
    platform_key = "windows" if platform == "win32" else "macos"
    suffix = ".exe" if platform == "win32" else ".dmg"
    preferred_name = f"{updater.PACKAGE_NAME}-0.2.5.beta1-{platform_key}{suffix}"
    release = ReleaseInfo(
        version="0.2.5.beta1",
        assets=[
            ReleaseAsset(name=legacy_name, download_url="https://example.test/legacy"),
            ReleaseAsset(name=preferred_name, download_url="https://example.test/preferred"),
        ],
    )
    service = updater.UpdaterService()
    service._resolve_desktop_asset({}, release)
    status = service.get_status()
    assert status["matched_asset"] == preferred_name
    assert status["download_url"] == "https://example.test/preferred"
