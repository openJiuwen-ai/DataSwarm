# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Development refresh of bundled extension copies without changing manifest versions."""

import json
from pathlib import Path


def _write_manifest(root: Path, name: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(json.dumps({"package": {"id": name, "version": "1.0.0"}}), encoding="utf-8")


def test_refresh_rewrites_bundled_plugin_copies(tmp_path, monkeypatch):
    from dataswarm import extension_runtime as runtime

    source = tmp_path / "source" / "demo"
    _write_manifest(source, "dataswarm.demo")
    (source / "code.txt").write_text("v1", encoding="utf-8")
    adapter = tmp_path / "adapters" / "demo" / "plugin"
    _write_manifest(adapter, "dataswarm.adapter")
    (adapter / "code.txt").write_text("a1", encoding="utf-8")
    monkeypatch.setattr(runtime, "SOURCE", tmp_path / "source")
    monkeypatch.setattr(runtime, "ADAPTERS_SOURCE", tmp_path / "adapters")
    data_dir = tmp_path / "data"

    runtime.ensure_product_extensions(data_dir)
    installed = data_dir / "extension_pkgs" / "dataswarm.demo" / "1.0.0"
    adapter_installed = data_dir / "extension_pkgs" / "dataswarm.adapter" / "1.0.0"
    assert (installed / "code.txt").read_text(encoding="utf-8") == "v1"
    assert (adapter_installed / "code.txt").read_text(encoding="utf-8") == "a1"
    assert (data_dir / ".dataswarm-demo-installed").exists()
    assert (data_dir / ".dataswarm-adapter-installed").exists()

    (source / "code.txt").write_text("v2", encoding="utf-8")
    (adapter / "code.txt").write_text("a2", encoding="utf-8")
    runtime.ensure_product_extensions(data_dir)
    assert (installed / "code.txt").read_text(encoding="utf-8") == "v1"
    assert (adapter_installed / "code.txt").read_text(encoding="utf-8") == "a1"

    runtime.ensure_product_extensions(data_dir, refresh=True)
    assert (installed / "code.txt").read_text(encoding="utf-8") == "v2"
    assert (adapter_installed / "code.txt").read_text(encoding="utf-8") == "a2"

    # 仓库版本前进时，刷新会替换整个插件目录，旧版本副本不再残留。
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    manifest["package"]["version"] = "1.1.0"
    (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (source / "code.txt").write_text("v3", encoding="utf-8")
    runtime.ensure_product_extensions(data_dir, refresh=True)
    assert not installed.exists()
    assert (data_dir / "extension_pkgs" / "dataswarm.demo" / "1.1.0" / "code.txt").read_text(encoding="utf-8") == "v3"
