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
WORKER = "dataswarm.analysis.worker"
logger = logging.getLogger(__name__)


def ensure_product_extensions(data_dir: Path) -> None:
    """Seed missing packages once per instance, leaving existing installations under host control."""
    root = Path(data_dir).expanduser()
    path = root / "config" / "config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
    config = config or {}
    configured = resolve_env_vars((config.get("extensions") or {}).get("install_dir"))
    store = root / Path(configured or os.environ.get("EXTENSION_INSTALL_DIR") or "extension_pkgs").expanduser()
    enabled = ((config.get("react") or {}).get("subagent_runtime") or {}).get("enabled", True)
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(str(root / ".dataswarm-extensions.lock"), timeout=60):
        for manifest in sorted(SOURCE.glob("*/manifest.json")):
            package = json.loads(manifest.read_text(encoding="utf-8"))["package"]
            name, version = package["id"], package["version"]
            if name == WORKER and not enabled:
                continue
            marker = root / f".{name.replace('.', '-')}-installed"
            if marker.exists():
                continue
            target = store / name
            if not target.exists():
                store.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=store) as staging:
                    copy = Path(staging) / "package"
                    shutil.copytree(manifest.parent, copy / version,
                                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "AGENTS.md"))
                    copy.rename(target)
                logger.info("Installed DataSwarm extension %s %s", name, version)
            marker.touch()
