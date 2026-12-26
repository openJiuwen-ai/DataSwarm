# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate the bundled WebUI appearance package that carries DataSwarm branding."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "dataswarm/extension/branding"
PACKAGE = "dataswarm.branding"


def test_manifest_declares_valid_webui_appearance():
    from jiuwenswarm.extensions_v2.management.webui_package_manager import prepare_webui_package, read_webui_package

    package = read_webui_package(SOURCE)
    assert package.manifest.package_id == PACKAGE
    assert package.manifest.version == "1.0.0"
    assert package.manifest.domain == "webui"
    assert package.manifest.extensions == ()
    assert package.views == ()
    appearance = package.frontend["appearance"]
    assert appearance["identity"] == {"name": "DataSwarm"}
    assert appearance["mascot"] == {"src": "assets/welcome.svg"}
    assert appearance["welcome"] == {
        "modes": {"work": {"zh": "你的智能数据工作伙伴", "en": "your intelligent data work partner"}},
    }
    assert appearance["teamMemberAvatars"] == [{"role": "leader", "default": "assets/assistant-avatar.png"}]
    assert appearance["replyAvatar"] == {"default": "assets/assistant-avatar.png"}

    prepared = prepare_webui_package(SOURCE)
    assert set(prepared.hashes) == {"assets/assistant-avatar.png", "assets/welcome.svg"}


def test_product_deployment_installs_branding_package(tmp_path, monkeypatch):
    from dataswarm.extension_runtime import ensure_product_extensions
    from jiuwenswarm.extensions_v2.management.webui_package_manager import read_webui_package

    monkeypatch.delenv("EXTENSION_INSTALL_DIR", raising=False)
    config = tmp_path / "config" / "config.yaml"
    config.parent.mkdir()
    template = ROOT / "jiuwenswarm/resources/config.yaml"
    config.write_bytes(template.read_bytes())

    ensure_product_extensions(tmp_path)

    installed = tmp_path / "extension_pkgs" / PACKAGE / "1.0.0"
    assert json.loads((installed / "manifest.json").read_text(encoding="utf-8"))["package"]["domain"] == "webui"
    assert (tmp_path / ".dataswarm-branding-installed").is_file()
    package = read_webui_package(installed)
    assert package.manifest.package_id == PACKAGE
    assert package.frontend["appearance"]["mascot"] == {"src": "assets/welcome.svg"}
