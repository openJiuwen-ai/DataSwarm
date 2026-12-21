# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deploy packaged product skills before their consumers start, independently of the base SDK."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

from filelock import FileLock

SOURCE = Path(__file__).resolve().parent / "skills"
STATE_FILE = ".dataswarm-skills.json"


def _read_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValueError(f"Invalid skill state: {path}")
    return result


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".skills-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _relative_file(root: Path, relative: str) -> Path:
    target = root / relative
    if target.is_symlink() or not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Skill path leaves runtime directory: {relative}")
    return target


def _register(runtime: Path, names: list[str], retired: set[str]) -> None:
    path = runtime / "skills_state.json"
    state = _read_json(path, {"marketplaces": [], "installed_plugins": [], "local_skills": []})
    installed = state.setdefault("installed_plugins", [])
    if not isinstance(installed, list):
        raise ValueError(f"Invalid installed_plugins: {path}")
    installed[:] = [
        item
        for item in installed
        if not (isinstance(item, dict) and item.get("source") == "dataswarm" and item.get("name") in retired)
    ]
    existing = {item.get("name") for item in installed if isinstance(item, dict)}
    for name in names:
        if name not in existing:
            installed.append({"name": name, "source": "dataswarm", "marketplace": "builtin", "version": ""})
    # Preserve all visibility/disabled/evolution fields; a registered skill is not necessarily enabled.
    if state != _read_json(path, {}):
        _write_json(path, state)


def ensure_product_skills(data_dir: str | Path | None = None, *, source: Path | None = None) -> dict:
    """Synchronize product-owned static files, backing up edits and preserving user-owned files.

    Args:
        data_dir: Final instance data directory, after named-instance resolution.
        source: Alternate resource root for isolated tests and explicit development sync.
    Returns:
        Counts of deployed skills and updated, removed, or backed up files.
    Raises:
        OSError, ValueError, filelock.Timeout: Invalid assets/state or an unsuccessful deployment.
    """
    source = source or SOURCE
    catalog = _read_json(source / "catalog.json", {})
    hidden = set(catalog.get("hidden", []))
    shared = set(catalog.get("shared", ["_dw_common"]))
    names = sorted(
        item.name
        for item in source.iterdir()
        if item.is_dir() and (item / "SKILL.md").is_file() and item.name not in hidden
    )
    for name in shared:
        if not (source / name).is_dir():
            raise FileNotFoundError(f"Missing shared skill resource: {source / name}")
    root = Path(data_dir or os.environ.get("JIUWENSWARM_DATA_DIR") or Path.home() / ".dataswarm").expanduser()
    # Same agent workspace the base platform reads: <data root>/profile/agent/workspace/skills.
    runtime = root / "profile" / "agent" / "workspace" / "skills"
    runtime.mkdir(parents=True, exist_ok=True)
    report = {"skills": len(names), "updated": 0, "removed": 0, "backed_up": 0}
    with FileLock(str(runtime / ".dataswarm-skills.lock"), timeout=60):
        state = _read_json(runtime / STATE_FILE, {"files": {}, "skills": []})
        previous = state.get("files", {})
        desired: dict[str, str] = {}
        backups = root / "backups" / "skills" / str(time.time_ns())
        for name in [*names, *sorted(shared)]:
            for src in sorted((source / name).rglob("*")):
                if not src.is_file() or any(p in {"__pycache__", ".pytest_cache", ".git"} for p in src.parts):
                    continue
                if src.suffix in {".pyc", ".pyo"}:
                    continue
                relative = src.relative_to(source).as_posix()
                dst = _relative_file(runtime, relative)
                digest = _digest(src)
                desired[relative] = digest
                if dst.is_file() and _digest(dst) == digest:
                    continue
                if dst.exists():
                    if not dst.is_file():
                        raise ValueError(f"Expected a skill file: {dst}")
                    if previous.get(relative) != _digest(dst):
                        backup = backups / relative
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(dst, backup)
                        report["backed_up"] += 1
                dst.parent.mkdir(parents=True, exist_ok=True)
                # Each update is atomic and occurs before skill consumers are created.
                fd, temporary = tempfile.mkstemp(prefix=".dataswarm-", dir=dst.parent)
                os.close(fd)
                try:
                    shutil.copy2(src, temporary)
                    os.replace(temporary, dst)
                finally:
                    Path(temporary).unlink(missing_ok=True)
                report["updated"] += 1
        for relative, digest in previous.items():
            if relative in desired:
                continue
            dst = _relative_file(runtime, relative)
            if dst.is_file() and _digest(dst) == digest:
                dst.unlink()
                report["removed"] += 1
        _register(runtime, names, set(state.get("skills", [])) - set(names))
        new_state = {"files": desired, "skills": names}
        if state != new_state:
            _write_json(runtime / STATE_FILE, new_state)
    return report


def main() -> None:
    """Explicit sync entry; normal service startup calls the same implementation."""
    print(json.dumps(ensure_product_skills(), ensure_ascii=False))


if __name__ == "__main__":
    main()
