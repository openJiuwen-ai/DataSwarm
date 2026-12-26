# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deploy bundled V2 extensions before JiuwenSwarm discovers the instance's packages."""
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from pathlib import Path

import yaml
from filelock import FileLock

from dataswarm.knowledge.engine.common.config import resolve_env_vars

SOURCE = Path(__file__).parent / "extension"
ADAPTERS_SOURCE = Path(__file__).parent / "adapters" / "jiuwenswarm"
WORKER = "dataswarm.analysis.worker"
logger = logging.getLogger(__name__)


def _product_manifests() -> list[Path]:
    """Return bundled plugin manifests from core and jiuwenswarm adaptation modules."""
    return sorted(
        [*SOURCE.glob("*/manifest.json"), *ADAPTERS_SOURCE.glob("*/plugin/manifest.json")],
        key=lambda path: path.parent.parent.name if path.parent.name == "plugin" else path.parent.name,
    )


def ensure_product_extensions(data_dir: Path, *, refresh: bool = False) -> None:
    """Seed missing packages once per instance; ``refresh`` rewrites bundled copies for dev."""
    root = Path(data_dir).expanduser()
    path = root / "config" / "config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
    config = config or {}
    configured = resolve_env_vars((config.get("extensions") or {}).get("install_dir"))
    store = root / Path(configured or os.environ.get("EXTENSION_INSTALL_DIR") or "extension_pkgs").expanduser()
    enabled = ((config.get("react") or {}).get("subagent_runtime") or {}).get("enabled", True)
    root.mkdir(parents=True, exist_ok=True)
    ignores = shutil.ignore_patterns("__pycache__", "*.pyc", "AGENTS.md")
    with FileLock(str(root / ".dataswarm-extensions.lock"), timeout=60):
        for manifest in _product_manifests():
            package = json.loads(manifest.read_text(encoding="utf-8"))["package"]
            name, version = package["id"], package["version"]
            if name == WORKER and not enabled:
                continue
            marker = root / f".{name.replace('.', '-')}-installed"
            target = store / name
            if not refresh and marker.exists():
                continue
            if not target.exists() or refresh:
                store.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=store) as staging:
                    copy = Path(staging) / "package"
                    shutil.copytree(manifest.parent, copy / version, ignore=ignores)
                    if target.exists():
                        shutil.rmtree(target)
                    copy.rename(target)
                logger.info("%s DataSwarm extension %s %s",
                            "Refreshed" if refresh else "Installed", name, version)
            marker.touch()
